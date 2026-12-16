import io
import json
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_pipeline.commands import build
from agent_pipeline.config import load_config
from agent_pipeline.selection import route
from agent_pipeline.selection.catalogue import load_catalogue
from tests.helpers import HermeticTestCase, copy_repo


class EffortCeilingTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self.cfg = load_config(self.repo)

    def resolve(self, model=None, effort=None):
        return build._resolve_model(self.repo, self.cfg, model, effort, "medium", 100)[3]

    def test_catalogue_default_and_explicit_efforts(self):
        self.assertEqual(load_catalogue()["opus-4.7"].default_effort, "xhigh")
        self.assertEqual(self.resolve("opus-4.7"), "high")
        for effort in ("xhigh", "max", "ultra"):
            with self.subTest(effort=effort):
                self.assertEqual(self.resolve("opus-4.7", effort), effort)

    def test_recommendation_and_executor_defaults_are_clamped(self):
        rec = route.Recommendation(model="opus-4.7", effort="max", reason="test", exploratory=False)
        with mock.patch.object(route, "recommend", return_value=rec):
            self.assertEqual(self.resolve(), "high")
        with mock.patch.object(build, "default_effort_for", return_value="ultra"):
            self.assertEqual(self.resolve("claude/custom-model"), "high")
            self.assertEqual(self.resolve("sonnet", "default"), "high")
        self.assertEqual(self.resolve("qwen/custom-model"), "none")

    def test_recommendation_candidates_never_show_higher_effort(self):
        rec = route.recommend(self.repo, self.cfg)
        candidate = next(c for c in rec.candidates if c["model"] == "opus-4.7")
        self.assertEqual(candidate["effort"], "high")
        self.assertNotIn(rec.effort, ("xhigh", "max", "ultra"))
        self.assertTrue(all(c["effort"] not in ("xhigh", "max", "ultra") for c in rec.candidates))

    def test_start_line_identifies_explicit_effort(self):
        args = SimpleNamespace(prompt=None, prompt_pos="test", item_id=None, notes=None,
                               task_class=None, model="opus-4.7", effort="xhigh", base=None)
        output = io.StringIO()
        with mock.patch.object(build, "_load", return_value=(self.repo, self.cfg)), \
             mock.patch.object(build.worktree, "create", return_value=(self.repo, "abc")), \
             mock.patch.object(build, "save_run"), mock.patch.object(build.supervisor, "spawn"), \
             redirect_stdout(output):
            self.assertEqual(build.run(args), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["effort"], "xhigh")
        self.assertEqual(payload["effort_source"], "explicit")
