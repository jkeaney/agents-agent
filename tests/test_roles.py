"""Tests for `[roles]` config, pools, the reviewer independence filter and `ap models recommend --role`."""
import contextlib
import io
import json
import tempfile
from pathlib import Path

from agent_pipeline import cli, state
from agent_pipeline.config import ConfigError, load_config
from agent_pipeline.selection import roles
from agent_pipeline.selection.catalogue import load_catalogue
from tests.helpers import HermeticTestCase, copy_repo


class RolesTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self.cat = load_catalogue()

    def _cfg(self, extra: str = ""):
        (self.repo / ".agent-pipeline.toml").write_text('[project]\ntrunk = "trunk"\ngate = "true"\n' + extra)
        return load_config(self.repo)

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _accounts(self, cfg, keys):
        return {self.cat[k].account for k in keys}

    def test_no_table_means_every_routable_model(self):
        cfg = self._cfg()
        self.assertEqual(cfg.roles.workers, None)
        self.assertEqual(roles.pool(cfg, self.cat, "worker"), roles.pool(cfg, self.cat, "reviewer"))
        self.assertIn("sonnet", roles.pool(cfg, self.cat, "worker"))

    def test_account_entry_covers_all_models_of_that_account(self):
        cfg = self._cfg('[roles]\nworkers = ["claude"]\n')
        got = roles.pool(cfg, self.cat, "worker")
        self.assertTrue(got)
        self.assertEqual(self._accounts(cfg, got), {"claude"})
        self.assertEqual(roles.pool(cfg, self.cat, "reviewer"), roles.pool(self._cfg(), self.cat, "reviewer"))

    def test_model_key_entry(self):
        cfg = self._cfg('[roles]\nreviewers = ["opus"]\n')
        self.assertEqual(roles.pool(cfg, self.cat, "reviewer"), {"opus"})

    def test_unknown_entry_and_key_and_empty_list_are_errors(self):
        with self.assertRaises(ConfigError) as cm:
            self._cfg('[roles]\nworkers = ["nope"]\n')
        self.assertIn("nope", str(cm.exception)); self.assertIn("workers", str(cm.exception))
        with self.assertRaises(ConfigError) as cm:
            self._cfg('[roles]\nreviewers = []\n')
        self.assertIn("reviewers", str(cm.exception))
        with self.assertRaises(ConfigError):
            self._cfg('[roles]\nreviewer = ["opus"]\n')
        with self.assertRaises(ConfigError):
            self._cfg('[roles]\norchestrator = "nope"\n')

    def test_reviewer_exclusions_skip_builder_account(self):
        cfg = self._cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["claude", "codex"]\n')
        ex = roles.reviewer_exclusions(cfg, self.cat, "codex", "openai")
        self.assertNotIn("opus", ex)
        self.assertTrue(all(k in ex for k in self.cat if self.cat[k].account == "codex"))
        # A claude-kimi builder does not exclude the claude account.
        ex = roles.reviewer_exclusions(cfg, self.cat, "claude-kimi", "moonshot")
        self.assertNotIn("opus", ex)
        self.assertNotIn("sonnet", ex)
        self.assertIn("k3.1-pro", ex)
        self.assertIn("opus", roles.reviewer_exclusions(cfg, self.cat, "claude", "anthropic"))

    def _builder_run(self, account, model):
        state.save_run(self.repo, state.RunRecord(run_id="r1", item_id="X-1", account=account, model=model))

    def test_cli_reviewer_pick_and_exit_codes(self):
        self._cfg('[roles]\nreviewers = ["opus"]\n')
        self._builder_run("claude-kimi", "k3.1-pro")
        code, out, err = self._cli("models", "recommend", "--role", "reviewer", "--of", "r1", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["model"], "opus")
        self.assertEqual(self._cli("models", "recommend", "--role", "reviewer")[0], 2)
        self.assertEqual(self._cli("models", "recommend", "--role", "reviewer", "--of", "zzz")[0], 2)

    def test_cli_no_reviewer_left(self):
        self._cfg('[roles]\nreviewers = ["claude"]\n')
        self._builder_run("claude", "sonnet")
        code, out, _ = self._cli("models", "recommend", "--role", "reviewer", "--of", "r1", "--json")
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertIsNone(doc["model"])
        self.assertEqual(doc["reason"], "no reviewer from a provider other than claude and a family other than anthropic")

    def test_orchestrator_reserve_default_and_explicit_false(self):
        self.assertTrue(self._cfg('[roles]\norchestrator = "claude"\n').quota["claude"].reserve_for_orchestrator)
        cfg = self._cfg('[roles]\norchestrator = "claude"\n[quota.claude]\nreserve_for_orchestrator = false\n')
        self.assertFalse(cfg.quota["claude"].reserve_for_orchestrator)
        self.assertEqual(self._cfg().quota, {})


class RoleSummaryTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self.cat = load_catalogue()

    def _cfg(self, extra: str = ""):
        (self.repo / ".agent-pipeline.toml").write_text('[project]\ntrunk = "trunk"\ngate = "true"\n' + extra)
        return load_config(self.repo)

    def _sum(self, extra="", down=()):
        from agent_pipeline import status
        return status.roles_section(self._cfg(extra), self.cat, down=set(down))

    def test_two_providers_no_gap(self):
        s = self._sum('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nworkers = ["claude"]\nreviewers = ["codex"]\n')
        self.assertEqual(s, {"orchestrator": None, "workers": ["claude"], "reviewers": ["codex"], "review_gaps": []})

    def test_one_provider_is_a_gap(self):
        s = self._sum('[roles]\nworkers = ["claude"]\nreviewers = ["claude"]\n')
        self.assertEqual(s["review_gaps"], ["claude"])

    def test_reviewer_pool_equal_to_one_worker_account(self):
        s = self._sum('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nworkers = ["claude", "codex"]\nreviewers = ["codex"]\n')
        self.assertEqual(s["review_gaps"], ["codex"])

    def test_logged_out_reviewer_is_a_gap(self):
        s = self._sum('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nworkers = ["claude"]\nreviewers = ["codex"]\n', down=["codex"])
        self.assertEqual(s["reviewers"], [])
        self.assertEqual(s["review_gaps"], ["claude"])

    def test_no_roles_table(self):
        s = self._sum()
        self.assertIsNone(s["orchestrator"])
        self.assertEqual(s["workers"], s["reviewers"])
        self.assertIn("claude", s["workers"])
        self.assertEqual(s["review_gaps"], [])
