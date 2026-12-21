"""Provider table and end-to-end registration tests."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest import mock

import contextlib
import io

from agent_pipeline import cli, executors, supervisor, usage
from agent_pipeline.scoring.log import read_log
from agent_pipeline.scoring.tokens import normalise_usage
from tests.helpers import HermeticTestCase, copy_repo

FAKE_EXEC = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"


class ProviderRecordTests(HermeticTestCase):
    def test_builtins_expose_provider_records(self):
        self.assertEqual(tuple(executors.PROVIDERS), ("qwen", "agy", "claude", "codex"))
        for name, provider in executors.PROVIDERS.items():
            with self.subTest(name=name):
                self.assertEqual(provider.program, name)
                self.assertEqual(provider.stream_format, name)
                self.assertEqual(provider.signals, executors.SIGNALS[name])

    def _codex_argv(self, *, system_policy=None, **env):
        brief = Path(self.state_home) / "brief.md"
        brief.write_text("x")
        clean = {k: v for k, v in os.environ.items() if k != "AP_CODEX_SANDBOX"}
        policy = self.config_home / "codex-sandbox"
        if system_policy is not None:
            policy.write_text(system_policy)
        with mock.patch.object(executors, "CODEX_SANDBOX_FILE", policy), \
                mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            return executors.PROVIDERS["codex"].argv("m", brief, mock.Mock(), None, cwd=Path(self.state_home))

    def test_codex_sandbox_defaults_to_workspace_write(self):
        expected = ["codex", "exec", "--json", "--sandbox", "workspace-write", "-C", ".", "-m", "m", "-"]
        self.assertEqual(self._codex_argv(), expected)
        self.assertEqual(self._codex_argv(AP_CODEX_SANDBOX=""), expected)

    def test_codex_sandbox_accepts_the_two_allowed_values(self):
        for value in ("workspace-write", "danger-full-access"):
            with self.subTest(value=value):
                argv = self._codex_argv(AP_CODEX_SANDBOX=value)
                self.assertEqual(argv[argv.index("--sandbox") + 1], value)

    def test_codex_sandbox_uses_system_policy_without_launcher_environment(self):
        argv = self._codex_argv(system_policy="danger-full-access\n")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "danger-full-access")
        argv = self._codex_argv(AP_CODEX_SANDBOX="workspace-write")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")

    def test_codex_sandbox_refusal_exits_2_before_a_worktree(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = copy_repo(Path(tmp.name), name="messy-repo")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"AP_CODEX_SANDBOX": "read-only"}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(repo), "run", "Add the fixture", "--model", "qwen4-max"])
        self.assertEqual(code, 2)
        for text in ("AP_CODEX_SANDBOX", "workspace-write", "danger-full-access"):
            self.assertIn(text, err.getvalue())
        self.assertEqual(list(Path(self.worktree_root).rglob("*")), [])

    def test_stream_signals_and_token_shape_belong_to_the_record(self):
        provider = replace(executors.PROVIDERS["codex"], token_shape="qwen", usage_reader="qwen",
                           signals={"quota": "provider-specific limit", "auth": "provider-specific login",
                                    "reset": r"(?P<reset>1h)"})
        with mock.patch.dict(executors.PROVIDERS, {"provider-test": provider}):
            lines = supervisor._LineBuffer("provider-test")
            lines.append('{"type":"error","message":"provider-specific limit"}')
            self.assertEqual(lines.abort_reason, "quota")
            norm = normalise_usage("provider-test", {"input_tokens": 10, "cache_read_input_tokens": 4})
            self.assertEqual((norm["input"], norm["total"]), (6, 10))
            usage.load_builtin()
            self.assertTrue(usage.has_reader("provider-test"))
            self.assertEqual(usage.windows_for("provider-test"), usage.windows_for("qwen"))

    def test_one_record_lands_a_run_and_appears_in_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = copy_repo(root)
            # A source-level entry is visible to the real supervisor subprocess too.
            package = root / "agent_pipeline"
            shutil.copytree(Path(executors.__file__).parent, package, ignore=shutil.ignore_patterns("__pycache__"))
            table = package / "executors.py"
            source = table.read_text()
            marker = "PROVIDERS: dict[str, Provider] = {\n"
            self.assertIn(marker, source)
            table.write_text(source.replace(marker, marker + '''    "provider-test": Provider(
        program="provider-test-cli", argv_template=("run", "-m", "{model}", "{effort}"),
        effort_flag=("--reason", "{effort}"), default_effort="low", stream_format="codex",
        signals={"quota": r"Test quota", "auth": r"Test login", "reset": r"(?P<reset>1h)"},
        auth_command=("whoami",), model_source="fixture listing",
        model_probe="json", model_probe_args=("list-models",),
    ),
''', 1))

            with (repo / ".agent-pipeline.toml").open("a") as cfg:
                cfg.write('\n[accounts]\nenabled = ["provider-test"]\n')
            (self.config_home / "models.toml").write_text(
                '[models.provider-fixture]\nexecutor = "provider-test"\nmodel_id = "fixture"\n'
                'account = "provider-test"\ncontext_k = 128\ncost = "plan"\nstrengths = []\n'
            )
            worker = root / "worker"
            worker.write_text(
                '#!/bin/sh\n'
                'case "$*" in\n'
                '  whoami) exit 0 ;;\n'
                '  list-models) printf \'%s\\n\' \'{"models":[{"visibility":"list","slug":"fixture"}]}\'; exit 0 ;;\n'
                '  "run -m fixture --reason low")\n'
                f'    FAKE_EXECUTOR=codex FAKE_MODE=write FAKE_FILE=fixture.txt exec {shlex.quote(str(FAKE_EXEC))} ;;\n'
                '  *) exit 9 ;;\nesac\n'
            )
            worker.chmod(0o755)
            env = {**os.environ, "PYTHONPATH": str(root), "AP_EXECUTOR_PROVIDER-TEST-CLI": str(worker),
                   "AP_POLL_S": "0.05", "AP_RESULT_GRACE_S": "0.2"}

            def ap(*args):
                run = subprocess.run([sys.executable, "-P", "-m", "agent_pipeline.cli", "--repo", str(repo), *args],
                                     cwd=repo, env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
                return run.stdout

            doctor = json.loads(ap("doctor", "--json"))
            rows = {p["executor"]: p for p in doctor["providers"]}
            self.assertEqual((rows["provider-test"]["status"], rows["provider-test"]["enabled"]), ("ok", True))
            self.assertEqual([e for e, p in rows.items() if p["enabled"]], ["provider-test"])
            self.assertTrue({"claude", "codex", "agy", "qwen"} <= set(rows))
            self.assertTrue(all(not rows[e]["enabled"] for e in ("claude", "codex", "agy", "qwen")))
            self.assertIn("in sync with the catalogue", ap("models", "check"))

            run_id = json.loads(ap("run", "Add the fixture", "--model", "provider-fixture"))["run_id"]
            result = json.loads(ap("wait", run_id, "--poll", "0.05"))
            self.assertEqual(result["status"], "ok")
            self.assertIn("fixture.txt", result["diff_stat"]["paths"])
            self.assertEqual(json.loads(ap("record", run_id, "--outcome", "landed", "--json"))["outcome"], "landed")

            models = json.loads(ap("models", "list", "--json"))["models"]
            fixture = next(m for m in models if m["key"] == "provider-fixture")
            self.assertEqual((fixture["provider"], fixture["enabled"], fixture["landed"]), ("provider-test", True, 1))
            attempt = next(e for e in read_log(repo) if e["run_id"] == run_id and e["event"] == "attempt")
            self.assertEqual((attempt["executor"], attempt["tokens"]["total"]), ("provider-test", 105))
