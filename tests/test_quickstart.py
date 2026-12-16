"""README quickstart walked on fresh non-Python repositories (Node and Go), with no npm or go."""
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline import cli
from agent_pipeline.config import load_config
from tests.helpers import HermeticTestCase, git

FAKE_EXEC = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"
FAKE_WORK = "fake work"  # the content the fake executor's FAKE_MODE=write writes

NODE_FILES = {
    "package.json": json.dumps({"name": "node-sample", "version": "1.0.0",
                                "scripts": {"test": "node --test"}}, indent=2) + "\n",
    "index.js": "module.exports = (a, b) => a + b;\n",
}
GO_FILES = {
    "go.mod": "module example.com/go-sample\n\ngo 1.21\n",
    "main.go": "package main\n\nfunc main() {}\n",
}


class QuickstartTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _fresh_repo(self, name: str, files: dict[str, str]) -> Path:
        repo = self.tmp / name
        repo.mkdir()
        git(repo, "init", "-q", "-b", "trunk")
        git(repo, "config", "user.email", "test@example.com")
        git(repo, "config", "user.name", "Test")
        git(repo, "config", "commit.gpgsign", "false")
        for rel, text in files.items():
            (repo / rel).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "initial commit")
        return repo

    def _run_cli(self, repo: Path, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _fake_executor_env(self) -> dict[str, str]:
        """Each executor name runs the fake (in its own output shape), so the router's pick needs no --model."""
        env = {}
        for name in ("qwen", "agy", "claude", "codex"):
            wrapper = Path(self.state_home) / f"fake-{name}"
            # FAKE_MODE=write sleeps after its result, so the worker writes the change itself and
            # the fake exits cleanly in noop mode.
            wrapper.write_text("#!/bin/sh\n"
                               f"printf '{FAKE_WORK}\\n' > feature.txt\n"
                               f"FAKE_EXECUTOR={name} FAKE_MODE=noop exec {FAKE_EXEC}\n")
            wrapper.chmod(0o755)
            env[f"AP_EXECUTOR_{name.upper()}"] = str(wrapper)
        return env

    def _walk_quickstart(self, repo: Path, gate: str) -> None:
        prompt = self.tmp / "task.md"
        prompt.write_text("Add the feature file.\n")
        with mock.patch.dict(os.environ, self._fake_executor_env()):
            # README line 23: `ap init`
            code, out, err = self._run_cli(repo, "init", "--json")
            self.assertEqual(code, 0, err)
            init_res = json.loads(out)
            self.assertTrue(init_res["created"])
            self.assertEqual(init_res["trunk"], "trunk")
            self.assertEqual(init_res["gate"], gate)
            self.assertEqual(load_config(repo).project.gate, gate)

            # README line 24 (`ap doctor --json`), quick form per README line 32
            code, out, err = self._run_cli(repo, "doctor", "--quick", "--json")
            self.assertEqual(code, 0, err)
            doc = json.loads(out)
            self.assertTrue(doc["has_config"])
            self.assertEqual(doc["detected_gate"], gate)
            self.assertFalse(doc["needs_onboarding"])

            # README line 25: `ap run --task-class medium --prompt /tmp/task.md`
            code, out, err = self._run_cli(repo, "run", "--task-class", "medium", "--prompt", str(prompt))
            self.assertEqual(code, 0, err)
            run_id = json.loads(out)["run_id"]

            # README line 26: `ap wait --next`
            code, out, err = self._run_cli(repo, "wait", "--next", "--poll", "0.05")
            self.assertEqual(code, 0, err)
            wait_res = json.loads(out)
            self.assertEqual(wait_res["run_id"], run_id)
            self.assertEqual(wait_res["status"], "ok")
            self.assertEqual(wait_res["diff_stat"]["paths"], ["feature.txt"])

        # README line 28: merge the worktree branch into trunk (squash, per the acceptance)
        git(repo, "merge", "--squash", f"task/{run_id}")
        git(repo, "commit", "-q", "-m", f"Land {run_id}")
        self.assertEqual(git(repo, "show", "trunk:feature.txt"), FAKE_WORK)

        # README line 29: `ap record <run_id> --outcome landed`
        code, out, err = self._run_cli(repo, "record", run_id, "--outcome", "landed", "--json")
        self.assertEqual(code, 0, err)
        rec = json.loads(out)
        self.assertEqual(rec["outcome"], "landed")
        self.assertTrue(rec["cleaned"])

        code, out, err = self._run_cli(repo, "stats", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["models"]["totals"]["landed"], 1)

    def test_node_sample_quickstart_lands_one_run(self):
        repo = self._fresh_repo("node-sample", NODE_FILES)
        self._walk_quickstart(repo, "npm test")

    def test_go_sample_quickstart_lands_one_run(self):
        repo = self._fresh_repo("go-sample", GO_FILES)
        self._walk_quickstart(repo, "go test ./...")
