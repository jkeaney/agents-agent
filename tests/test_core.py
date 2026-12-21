"""Tests for core modules: config, executors, worktree, state, and supervisor."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, executors, state, supervisor, worktree
from agent_pipeline.config import ConfigError, load_config
from agent_pipeline.selection.catalogue import load_catalogue
from agent_pipeline.selection.route import enabled_by_project
from tests.helpers import HermeticTestCase, copy_repo

FAKE_EXEC = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"


class CoreModulesTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def test_config_loads_minimal_and_rejects_removed_sections(self):
        path = self.repo / ".agent-pipeline.toml"
        minimal = (
            '[accounts]\nenabled = ["claude", "qwen"]\n'
            '[models]\nallow_metered = false\ndisabled = ["haiku"]\n'
            '[project]\ntrunk = "trunk"\ngate = "python3 -m unittest"\nnever_send = ["secrets/*"]\n'
        )
        path.write_text(minimal)
        cfg = load_config(self.repo)
        self.assertEqual(cfg.project.trunk, "trunk")
        self.assertEqual(cfg.project.gate, "python3 -m unittest")
        self.assertEqual(cfg.project.never_send, ["secrets/*"])
        self.assertEqual(cfg.enabled_executors, ["claude", "qwen"])
        self.assertEqual(cfg.disabled_models, ["haiku"])

        for section, setting in (
            ("backlog", 'native = "backlog/items"'),
            ("verify", 'cmd = "true"'),
            ("review", 'model = "sonnet"'),
            ("hooks", 'pre_land = "echo hi"'),
            ("routing", 'mode = "legacy"'),
        ):
            with self.subTest(section=section):
                path.write_text(f"{minimal}[{section}]\n{setting}\n")
                with self.assertRaisesRegex(ConfigError, rf"\[{section}\]"):
                    load_config(self.repo)

        path.write_text('[limits]\nmax_parallel = 0\n')
        with self.assertRaises(ConfigError):
            load_config(self.repo)

    def test_config_rejects_unknown_keys_with_suggestions(self):
        path = self.repo / ".agent-pipeline.toml"
        for source, bad, replacement in (
            ("[limts]\n", "limts", "limits"),
            ("[models]\nallow_metred = true\n", "allow_metred", "allow_metered"),
            ("[project]\ngate_writen = []\n", "gate_writen", "gate_written"),
            ("[quota.claude]\nreserve_att = 0.5\n", "reserve_att", "reserve_at"),
            ('[profiles.kimi]\nkey_enn = "KIMI_API_KEY"\n', "key_enn", "key_env"),
            ('[accounts.claude]\nplann = "max"\n', "plann", "plan"),
        ):
            with self.subTest(key=bad):
                path.write_text(source)
                with self.assertRaisesRegex(ConfigError, rf"{bad}.*{replacement}"):
                    load_config(self.repo)

        path.write_text("[limts]\n")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["--repo", str(self.repo), "models", "list"]), 2)
        self.assertRegex(err.getvalue(), r"limts.*limits")

    def test_config_rejects_legacy_spellings_with_migration_hints(self):
        path = self.repo / ".agent-pipeline.toml"
        for section, setting, hint in (
            ("executors", "enabled = []", r"\[accounts\] enabled"),
            ("git", 'trunk = "main"', r"\[project\] trunk"),
            ("gate", 'land = "true"', r"\[project\] gate"),
            ("policy", "wip = 2", r"\[limits\] max_parallel"),
            ("worktree", 'setup = "true"', r"\[project\] worktree_setup"),
            ("limits", "wip = 2", "max_parallel"),
            ("models", "enable = []", "enabled"),
            ("models", "disable = []", "disabled"),
            ("accounts.codex", "enabled = true", r"\[accounts\] enabled"),
        ):
            with self.subTest(section=section, setting=setting):
                path.write_text(f"[{section}]\n{setting}\n")
                with self.assertRaisesRegex(ConfigError, hint):
                    load_config(self.repo)

    def test_config_keeps_account_plans_and_lenient_user_file(self):
        (self.state_home / "accounts.toml").write_text(
            '[accounts.codex]\nenabled = true\nplan = "personal"\nextra = true\n'
            '[quota.codex]\nlimits = { "5h" = 10, weekly = 20 }\nextra = true\n'
            '[unrelated]\nignored = true\n'
        )
        (self.repo / ".agent-pipeline.toml").write_text(
            'schema = 2\n[accounts.codex]\nplan = "project"\n'
            '[quota.codex]\nlimits = { "5h" = 15 }\n'
        )
        cfg = load_config(self.repo)
        self.assertEqual(cfg.schema, 2)
        self.assertEqual(cfg.accounts["codex"].plan, "project")
        self.assertIn("codex", cfg.enabled_executors)
        self.assertEqual(cfg.quota["codex"].limits, {"5h": 15, "weekly": 20})

    def test_config_requires_integer_schema(self):
        for value in ("true", '"2"', "2.0"):
            with self.subTest(value=value):
                (self.repo / ".agent-pipeline.toml").write_text(f"schema = {value}\n")
                with self.assertRaisesRegex(ConfigError, "schema.*integer"):
                    load_config(self.repo)

    def test_config_loads_repository_file(self):
        cfg = load_config(Path(__file__).resolve().parents[1])
        self.assertIn("gemini-4-carbon", cfg.models.enabled)
        self.assertIn("claude-kimi", cfg.enabled_executors)

    def test_config_rejects_invalid_allow_metered_values(self):
        for value in ('"opus"', '1', '{ opus = true }', '["opus", 1]'):
            with self.subTest(value=value):
                (self.repo / ".agent-pipeline.toml").write_text(f'[models]\nallow_metered = {value}\n')
                with self.assertRaisesRegex(ConfigError, r'models\.allow_metered'):
                    load_config(self.repo)

    def test_models_list_uses_router_enabled_state(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[accounts]\nenabled = ["claude"]\n'
            '[models]\ndisabled = ["claude-opus-5"]\nenabled = ["fable-5.1"]\n'
        )
        (self.config_home / "models.toml").write_text(
            '[models."opus-5"]\nenabled = true\n[models.haiku]\noffered = false\n'
        )
        cfg = load_config(self.repo)
        expected = {key: enabled_by_project(model, cfg) for key, model in load_catalogue().items()}
        for flags in ((), ("--all",)):
            with self.subTest(flags=flags), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(["--repo", str(self.repo), "models", "list", "--json", *flags]), 0)
                rows = {row["key"]: row["enabled"] for row in json.loads(out.getvalue())["models"]}
                self.assertEqual(rows, expected if flags else {key: value for key, value in expected.items() if value})

    def test_executors_subprocess_timeout_argv_and_scrub(self):
        ok = executors.run_subprocess([sys.executable, "-c", "print('ok')"], timeout=5)
        self.assertEqual((ok.returncode, ok.stdout.strip()), (0, "ok"))

        with self.assertRaises(subprocess.TimeoutExpired):
            executors.run_subprocess([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1)

        cfg = load_config(self.repo)
        brief = self.repo / "brief.md"
        brief.write_text("hello")
        self.assertIn("stream-json", executors.EXECUTORS["claude"].argv("sonnet", brief, cfg, "high", cwd=self.repo))
        with mock.patch.object(executors, "CODEX_SANDBOX_FILE", self.config_home / "codex-sandbox"):
            self.assertIn("workspace-write", executors.EXECUTORS["codex"].argv("gpt-5", brief, cfg, "medium", cwd=self.repo))
        self.assertIn("accept-edits", executors.EXECUTORS["agy"].argv("gemini-4-neon", brief, cfg, "low", cwd=self.repo))
        self.assertIn("yolo", executors.EXECUTORS["qwen"].argv("qwen4-max", brief, cfg, None, cwd=self.repo))

        clean, removed = executors.scrub_env({"PATH": "/bin", "SECRET_API_KEY": "x", "KEEP_TOKEN": "y"}, keep=["KEEP_TOKEN"])
        self.assertNotIn("SECRET_API_KEY", clean)
        self.assertIn("KEEP_TOKEN", clean)
        self.assertEqual(removed, ["SECRET_API_KEY"])

    def test_scrub_env_preserves_git_config_key_vars(self):
        env = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "safe.directory", "git_config_key_1": "user.name",
               "GIT_CONFIG_VALUE_0": "/w", "TEST_API_KEY": "x", "SECRET_TOKEN": "y", "MY_GIT_CONFIG_KEY_0": "z"}
        clean, removed = executors.scrub_env(env)
        for k in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "git_config_key_1", "GIT_CONFIG_VALUE_0"):
            self.assertIn(k, clean); self.assertNotIn(k, removed)
        self.assertEqual(removed, ["MY_GIT_CONFIG_KEY_0", "SECRET_TOKEN", "TEST_API_KEY"])

    def test_worktree_create_diff_stat_cleanup_and_state_persistence(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\nnever_send = ["secret.txt"]\n'
        )
        (self.repo / "secret.txt").write_text("top-secret\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "add secret"], check=True)
        cfg = load_config(self.repo)

        wt, base_sha = worktree.create(self.repo, cfg, "run-wt-1", external=True)
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-wt-1"))
        self.assertTrue(wt.is_dir())
        self.assertFalse((wt / "secret.txt").exists())

        (wt / "changed.py").write_text("x = 1\ny = 2\n")
        snap = worktree.snapshot(wt, "snap test")
        self.assertIsNotNone(snap)
        ds = worktree.diff_stat(wt, base_sha)
        self.assertEqual((ds["files"], ds["insertions"], ds["paths"]), (1, 2, ["changed.py"]))

        worktree.remove(self.repo, wt, worktree.branch_for("run-wt-1"))
        self.assertFalse(wt.exists())

        rec = state.RunRecord(run_id="run-wt-1", item_id="item-1", executor="qwen", model="qwen4-max",
                              state="starting", started=1000.0)
        state.save_run(self.repo, rec)
        loaded = state.load_run(self.repo, "run-wt-1")
        self.assertEqual(loaded.model, "qwen4-max")
        self.assertEqual(state.resolve_run(self.repo, "item-1").run_id, "run-wt-1")
        self.assertEqual(len(state.list_runs(self.repo)), 1)

    def test_never_send_sparse_patterns_match_at_the_correct_depth(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\n'
            'never_send = [".env", "secrets/", "docs/REF/**", "/config/key.pem", "", "   "]\n'
        )
        paths = [".env", "sub/.env", "a/secrets/k", "sub/keep.txt",
                 "docs/REF/x", "other/docs/REF/x", "config/key.pem", "other/config/key.pem"]
        for path in paths:
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("content\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "-f", "--", *paths, ".agent-pipeline.toml"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "add sparse patterns"], check=True)

        wt, _ = worktree.create(self.repo, load_config(self.repo), "run-sparse-depth", external=True)
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-sparse-depth"))
        for path in [".env", "sub/.env", "a/secrets/k", "docs/REF/x", "config/key.pem"]:
            with self.subTest(path=path):
                self.assertFalse((wt / path).exists())
        for path in ["sub/keep.txt", "other/docs/REF/x", "other/config/key.pem"]:
            with self.subTest(path=path):
                self.assertTrue((wt / path).exists())

    def test_codex_line_buffer_detects_completed_turn_without_open_commands(self):
        lines = supervisor._LineBuffer("codex")
        self.assertFalse(lines.append('{"type":"thread.started","thread_id":"test"}\n'))
        self.assertTrue(lines.append('{"type":"turn.completed","usage":{"input_tokens":10}}\n'))
        self.assertTrue(lines.finish()[0].result_seen)

        lines = supervisor._LineBuffer("codex")
        self.assertFalse(lines.append('{"type":"item.started","item":{"id":"cmd","type":"command_execution"}}\n'))
        self.assertFalse(lines.append('{"type":"turn.completed"}\n'))
        self.assertTrue(lines.finish()[0].work_in_flight)
        self.assertTrue(lines.append('{"type":"item.completed","item":{"id":"cmd","type":"command_execution"}}\n'))

        failed = supervisor._LineBuffer("codex")
        self.assertFalse(failed.append('{"type":"turn.failed","error":{"message":"failed"}}\n'))
        self.assertTrue(failed.finish()[0].is_error)

    def test_supervisor_codex_lingering_after_result_gets_grace(self):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-codex-linger")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-codex-linger"))
        brief = state.state_dir(self.repo) / "briefs" / "run-codex-linger.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("implement feature")
        rec = state.RunRecord(run_id="run-codex-linger", item_id="run-codex-linger", executor="codex",
                              model="gpt-5", account="codex", cls="small", worktree=str(wt),
                              branch=worktree.branch_for("run-codex-linger"), base_sha=base_sha,
                              brief_path=str(brief), started=time.time(), deadline=time.time() + 3, effort="default")
        state.save_run(self.repo, rec)
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_CODEX": str(FAKE_EXEC), "FAKE_EXECUTOR": "codex",
                                          "FAKE_MODE": "linger", "AP_RESULT_GRACE_S": "0.2", "AP_POLL_S": "0.05"}):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, rec.run_id, poll_s=0.05)
        self.assertEqual((done.stop_reason, done.state, done.outcome, done.exit_code),
                         ("result_grace", "exited", "ok", 0))

    def test_supervisor_spawns_fake_executor_and_records_attempt(self):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-sup-1")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-sup-1"))
        brief = state.state_dir(self.repo) / "briefs" / "run-sup-1.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("implement feature")

        rec = state.RunRecord(
            run_id="run-sup-1", item_id="run-sup-1", executor="qwen", model="qwen4-max",
            account="qwen", cls="small", worktree=str(wt), branch=worktree.branch_for("run-sup-1"),
            base_sha=base_sha, brief_path=str(brief), started=time.time(), effort="default",
        )
        state.save_run(self.repo, rec)
        with mock.patch.dict(os.environ, {
            "AP_EXECUTOR_QWEN": str(FAKE_EXEC),
            "FAKE_EXECUTOR": "qwen",
            "FAKE_MODE": "noop",
        }):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-sup-1", poll_s=0.05)

        self.assertEqual((done.state, done.outcome, done.exit_code), ("exited", "ok", 0))
        self.assertEqual(done.usage_norm["input"], 100)
        self.assertEqual(done.usage_norm["output"], 5)
        self.assertGreater(done.events_seen, 0)
        self.assertGreater(done.last_event_ts, 0.0)
        events = [json.loads(ln) for ln in (state.state_dir(self.repo) / "runs.jsonl").read_text().splitlines()]
        self.assertTrue(any(e["event"] == "attempt" and e["run_id"] == "run-sup-1" for e in events))

    def test_never_send_sparse_default_and_resolve_failed_item(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\nnever_send = ["docs/REF/**"]\n'
        )
        (self.repo / "docs" / "REF" / "nested").mkdir(parents=True)
        (self.repo / "docs" / "REF" / "nested" / "secret.md").write_text("do not send\n")
        (self.repo / "docs" / "public.md").write_text("ok\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "add ref"], check=True)
        cfg = load_config(self.repo)

        # Default create() enforces never_send for all executors.
        wt, _ = worktree.create(self.repo, cfg, "run-ref-1")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-ref-1"))
        self.assertTrue((wt / "docs" / "public.md").exists())
        self.assertFalse((wt / "docs" / "REF" / "nested" / "secret.md").exists())

        # resolve_run falls back to latest failed run by item_id.
        failed = state.RunRecord(run_id="run-fail-1", item_id="F99", executor="qwen", model="qwen3.8-max",
                                 state="failed", outcome="ceiling_exceeded", started=500.0)
        state.save_run(self.repo, failed)
        self.assertEqual(state.resolve_run(self.repo, "F99").run_id, "run-fail-1")

    def test_profile_model_switching_unrestricted_and_explicit_allowlist(self):
        base_profile = (
            '[accounts]\nenabled = ["claude", "claude-kimi"]\n'
            '[profiles.kimi]\n'
            'base_url = "https://api.kimi.com/coding/"\n'
            'key_env = "KIMI_API_KEY"\n'
            'key_as = "ANTHROPIC_API_KEY"\n'
            'model = "kimi-for-coding"\n'
        )
        (self.repo / ".agent-pipeline.toml").write_text(base_profile)
        cfg = load_config(self.repo)
        p = cfg.profiles["kimi"]
        self.assertEqual(p.models, [])
        brief = self.repo / "brief.md"
        brief.write_text("hello")
        spec = executors.spec_for("claude-kimi", cfg)

        # Without explicit models list, requested model passes through; None defaults to p.model.
        argv_pro = spec.argv("k3.1-pro", brief, cfg, "high", cwd=self.repo)
        self.assertEqual(argv_pro[argv_pro.index("--model") + 1], "k3.1-pro")
        argv_def = spec.argv(None, brief, cfg, "high", cwd=self.repo)
        self.assertEqual(argv_def[argv_def.index("--model") + 1], "kimi-for-coding")

        env_pro = executors.profile_env(p, {"KIMI_API_KEY": "sk-test"}, self.repo / "cfg", model="k3.1-pro")
        for var in (*executors.PROFILE_MODEL_VARS, "ANTHROPIC_SMALL_FAST_MODEL"):
            self.assertEqual(env_pro[var], "k3.1-pro", var)
        env_def = executors.profile_env(p, {"KIMI_API_KEY": "sk-test"}, self.repo / "cfg")
        self.assertEqual(env_def["ANTHROPIC_MODEL"], "kimi-for-coding")

        # With explicit models allow-list, listed models pass through and unlisted clamp to p.model.
        (self.repo / ".agent-pipeline.toml").write_text(
            base_profile + 'models = ["kimi-for-coding", "k3.1-pro"]\n'
        )
        cfg_restricted = load_config(self.repo)
        p_res = cfg_restricted.profiles["kimi"]
        spec_res = executors.spec_for("claude-kimi", cfg_restricted)
        argv_ok = spec_res.argv("k3.1-pro", brief, cfg_restricted, cwd=self.repo)
        self.assertEqual(argv_ok[argv_ok.index("--model") + 1], "k3.1-pro")
        argv_clamped = spec_res.argv("k3", brief, cfg_restricted, cwd=self.repo)
        self.assertEqual(argv_clamped[argv_clamped.index("--model") + 1], "kimi-for-coding")
        env_clamped = executors.profile_env(p_res, {"KIMI_API_KEY": "sk-test"}, self.repo / "cfg", model="k3")
        self.assertEqual(env_clamped["ANTHROPIC_MODEL"], "kimi-for-coding")

        # Explicit models list must include the profile's default model (rejects empty list too).
        for bad in ('models = []\n', 'models = ["k3.1-pro"]\n'):
            (self.repo / ".agent-pipeline.toml").write_text(base_profile + bad)
            with self.assertRaises(ConfigError):
                load_config(self.repo)


class StatusDriverTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        p = mock.patch.dict(os.environ, {"HOME": str(Path(tmp.name) / "home")})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("AP_TRANSCRIPT", None)
        self.now = time.time()

    def _cfg(self, extra=""):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\n[quota.claude]\nreserve_for_orchestrator = true\nreserve_at = 0.7\n' + extra)
        return load_config(self.repo)

    def _transcript(self):
        p = self.transcript_dir / "s1.jsonl"
        p.write_text(json.dumps({"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 90, "output_tokens": 10}}}) + "\n")

    def _reading(self, account, frac, age=0.0):
        from agent_pipeline.quota import QuotaBook
        QuotaBook(self.repo).record_utilization(account, {"5h": frac}, self.now - age, resets={"5h": self.now + 3600})

    def _driver(self, cfg):
        from agent_pipeline import status
        return status.status(self.repo, cfg, self.now, driver=True)["driver"]

    def test_flag_absent_has_no_driver_and_reads_no_transcript(self):
        from agent_pipeline import status, telemetry
        self._transcript()
        self._reading("claude", 0.5)
        with mock.patch.object(telemetry, "_iter_jsonl", side_effect=AssertionError("transcript read")), \
             mock.patch.object(telemetry, "driver_session", side_effect=AssertionError("transcript read")), \
             mock.patch("builtins.open", wraps=open) as op:
            st = status.status(self.repo, self._cfg(), self.now)
        self.assertNotIn("driver", st)
        self.assertFalse([c for c in op.call_args_list if "s1.jsonl" in str(c.args[:1])])

    def test_no_driver_detected(self):
        d = self._driver(self._cfg())
        self.assertIsNone(d["account"])
        self.assertEqual(d["session"]["source"], "unavailable")
        self.assertIsNone(d["session"]["tokens"])
        self.assertEqual(d["windows"], [])

    def test_reading_missing(self):
        self._transcript()
        d = self._driver(self._cfg())
        self.assertEqual(d["account"], "claude")
        self.assertEqual(d["session"]["tokens"], 100)
        self.assertEqual(d["windows"], [])
        self.assertEqual(d["reserve"], {"enabled": True, "reserve_at": 0.7, "reached": False})

    def test_reading_stale(self):
        self._transcript()
        self._reading("claude", 0.75, age=1200)
        d = self._driver(self._cfg())
        w = d["windows"][0]
        self.assertTrue(w["stale"])
        self.assertEqual(w["name"], "5h")
        self.assertAlmostEqual(w["age_s"], 1200, delta=1)
        self.assertTrue(d["reserve"]["reached"])

    def test_fresh_reading_not_stale_and_plain_line(self):
        from agent_pipeline import status
        self._transcript()
        self._reading("claude", 0.5, age=10)
        d = self._driver(self._cfg())
        self.assertNotIn("stale", d["windows"][0])
        line = status.format_driver(d, self.now)
        self.assertTrue(line.startswith("driver: claude session=100 5h=50% resets "))
        self.assertTrue(line.endswith("reserve=on at 70%"))

    def test_two_accounts_only_driver_account_shown(self):
        self._transcript()
        self._reading("claude", 0.4)
        self._reading("codex", 0.9)
        d = self._driver(self._cfg())
        self.assertEqual(d["account"], "claude")
        self.assertEqual([w["used_fraction"] for w in d["windows"]], [0.4])
