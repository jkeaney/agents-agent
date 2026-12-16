"""`ap doctor` reports a configured `[project] trunk` that resolves to no commit."""
import contextlib
import io
import json
import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, init
from agent_pipeline.config import CONFIG_FILENAME
from agent_pipeline.commands import doctor
from tests.helpers import HermeticTestCase, copy_repo


class DoctorTrunkTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name), name="trunk-repo")

    def _set_trunk(self, value: str) -> None:
        (self.repo / CONFIG_FILENAME).write_text(init.render_config(value, "python3 -m pytest"))

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _trunk_lines(self, text: str) -> list[str]:
        return [line for line in text.splitlines() if "trunk" in line]

    def test_missing_trunk_quick_text_names_value_and_config(self):
        self._set_trunk("no-such-branch")
        code, out, err = self._run_cli("doctor", "--quick")
        self.assertEqual(code, 0, err)
        lines = self._trunk_lines(out)
        self.assertEqual(len(lines), 1, out)
        self.assertIn("no-such-branch", lines[0])
        self.assertIn(CONFIG_FILENAME, lines[0])

    def test_missing_trunk_quick_json_carries_problem(self):
        self._set_trunk("no-such-branch")
        code, out, err = self._run_cli("doctor", "--quick", "--json")
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        problems = [p for p in doc["problems"] if "trunk" in p]
        self.assertEqual(len(problems), 1, doc["problems"])
        self.assertIn("no-such-branch", problems[0])
        self.assertIn(CONFIG_FILENAME, problems[0])
        self.assertFalse(doc["ok"])

    def test_missing_trunk_full_json_carries_problem(self):
        self._set_trunk("no-such-branch")
        with mock.patch.object(doctor, "check_providers", return_value=[]):
            code, out, err = self._run_cli("doctor", "--json")
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertTrue(any("no-such-branch" in p and CONFIG_FILENAME in p for p in doc["problems"]), doc["problems"])

    def test_resolving_trunk_adds_no_output(self):
        self._set_trunk("HEAD")
        code, out, err = self._run_cli("doctor", "--quick", "--json")
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual([p for p in doc["problems"] if "trunk" in p], [])
        code_t, out_t, _ = self._run_cli("doctor", "--quick")
        self.assertEqual(self._trunk_lines(out_t), [], out_t)

    def test_trunk_check_runs_one_git_call_and_no_provider_probe(self):
        self._set_trunk("no-such-branch")
        with mock.patch.object(doctor, "check_providers") as providers, \
                mock.patch.object(doctor.worktree, "_git", wraps=doctor.worktree._git) as git:
            code, _, err = self._run_cli("doctor", "--quick")
        self.assertEqual(code, 0, err)
        providers.assert_not_called()
        rev_parses = [c for c in git.call_args_list if "rev-parse" in c.args]
        self.assertLessEqual(len(rev_parses), 1)
