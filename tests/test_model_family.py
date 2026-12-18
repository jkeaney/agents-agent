"""Model family (AP-1034): catalogue field, family-safe reviewer exclusion, `independent` and `review_gaps`."""
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state, status
from agent_pipeline.config import ConfigError, load_config
from agent_pipeline.selection import catalogue as catmod
from agent_pipeline.selection import roles
from agent_pipeline.selection.catalogue import load_catalogue
from tests.helpers import HermeticTestCase, copy_repo

FAKE = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"

# An agy row that serves a Claude model through agy's own pool (AP-1035 ships the real rows).
AGY_CLAUDE = ('[models."agy-claude"]\nexecutor = "agy"\nmodel_id = "claude-opus-5-5-thinking"\n'
              'account = "agy"\ncontext_k = 200\ncost = "plan"\nefforts = []\n')

# Expected vendor family of every shipped row, by executor.
SHIPPED_FAMILY = {"qwen": "alibaba", "agy": "google", "claude": "anthropic", "codex": "openai",
                  "claude-kimi": "moonshot"}


class _Base(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name), name="repo")

    def _user_models(self, text: str):
        self.config_home.mkdir(parents=True, exist_ok=True)
        (self.config_home / "models.toml").write_text(text, encoding="utf-8")

    def _cfg(self, extra: str = ""):
        (self.repo / ".agent-pipeline.toml").write_text('[project]\ntrunk = "trunk"\ngate = "true"\n' + extra)
        return load_config(self.repo)

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()


class FamilyFieldTests(_Base):
    """Acceptance 1."""

    def test_every_shipped_row_resolves_to_its_vendor_family(self):
        cat = load_catalogue()
        self.assertTrue(cat)
        for key, m in cat.items():
            with self.subTest(key=key):
                self.assertEqual(m.family, ("anthropic" if key in {"agy-claude-opus", "agy-claude-sonnet"} else SHIPPED_FAMILY[m.executor]))
        self.assertEqual(cat["kimi-for-coding"].family, "moonshot")
        self.assertEqual(cat["opus"].family, "anthropic")
        self.assertEqual(cat["qwen4-max"].family, "alibaba")

    def test_prefix_table(self):
        infer = catmod.infer_family
        self.assertEqual(infer("claude-opus-5-5", "agy", "agy"), "anthropic")
        self.assertEqual(infer("gpt-6.2-astra", "codex", "codex"), "openai")
        self.assertEqual(infer("o4-mini", "codex", "codex"), "openai")
        self.assertEqual(infer("gemini-4-neon-high", "agy", "agy"), "google")
        self.assertEqual(infer("qwen4-max", "qwen", "qwen"), "alibaba")
        self.assertEqual(infer("kimi-for-coding", "claude-kimi", "claude-kimi"), "moonshot")
        # Otherwise the executor name ...
        self.assertEqual(infer("opus", "claude", "claude"), "claude")
        self.assertEqual(infer("omni", "codex", "codex"), "codex")
        # ... except a claude profile executor, which falls back to the profile's account.
        self.assertEqual(infer("k3.1-pro", "claude-kimi", "kimi-team"), "kimi-team")

    def test_explicit_family_overrides_inference_and_is_validated(self):
        self._user_models(AGY_CLAUDE + 'family = "acme-labs"\n')
        self.assertEqual(load_catalogue()["agy-claude"].family, "acme-labs")
        self._user_models(AGY_CLAUDE)
        self.assertEqual(load_catalogue()["agy-claude"].family, "anthropic")
        for bad in ('"Anthropic"', '""', '"a b"', "3"):
            self._user_models(AGY_CLAUDE + f"family = {bad}\n")
            with self.subTest(bad=bad), self.assertRaises(ConfigError) as cm:
                load_catalogue()
            self.assertIn("family", str(cm.exception))


class ReviewerExclusionTests(_Base):
    """Acceptance 2."""

    def test_exclusion_skips_builder_family_on_other_accounts(self):
        self._user_models(AGY_CLAUDE)
        cat = load_catalogue()
        cfg = self._cfg('[roles]\nreviewers = ["claude", "qwen", "agy"]\n')
        ex = roles.reviewer_exclusions(cfg, cat, "agy", "anthropic")
        self.assertIn("opus", ex)           # other account, same family
        self.assertIn("sonnet", ex)
        self.assertIn("gemini-4-neon", ex)  # builder's account
        self.assertNotIn("qwen4-max", ex)   # other account, other family
        # A Google build on agy may still be reviewed by Claude.
        ex = roles.reviewer_exclusions(cfg, cat, "agy", "google")
        self.assertNotIn("opus", ex)
        self.assertIn("agy-claude", ex)

    def _agy_claude_builder(self):
        state.save_run(self.repo, state.RunRecord(run_id="r1", item_id="X-1", executor="agy",
                                                  account="agy", model="claude-opus-5-5-thinking"))

    def test_recommend_reviewer_passes_builder_family(self):
        self._user_models(AGY_CLAUDE)
        self._cfg('[roles]\nreviewers = ["claude", "qwen"]\n')
        self._agy_claude_builder()
        code, out, err = self._cli("models", "recommend", "--role", "reviewer", "--of", "r1", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(load_catalogue()[json.loads(out)["model"]].account, "qwen")

    def test_recommend_reviewer_none_left_names_account_and_family(self):
        self._user_models(AGY_CLAUDE)
        self._cfg('[roles]\nreviewers = ["claude"]\n')
        self._agy_claude_builder()
        code, out, err = self._cli("models", "recommend", "--role", "reviewer", "--of", "r1", "--json")
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertIsNone(doc["model"])
        self.assertEqual(doc["reason"], "no reviewer from a provider other than agy and a family other than anthropic")


class IndependentFlagTests(_Base):
    """Acceptances 2 and 3, end to end with the fake executor."""

    def setUp(self):
        super().setUp()
        self._user_models(AGY_CLAUDE)
        self.transcript = self.repo / "orch.jsonl"
        self.transcript.write_text(json.dumps({"type": "system", "sessionId": "t-family"}) + "\n", encoding="utf-8")
        env = {f"AP_EXECUTOR_{x}": str(FAKE) for x in ("QWEN", "CLAUDE", "CODEX", "AGY")}
        patch = mock.patch.dict(os.environ, {**env, "FAKE_MODE": "noop", "AP_TRANSCRIPT": str(self.transcript)})
        patch.start()
        self.addCleanup(patch.stop)

    def _dispatch(self, fake_exec, *argv):
        with mock.patch.dict(os.environ, {"FAKE_EXECUTOR": fake_exec}):
            code, out, err = self._cli("run", "Review or build the thing", *argv)
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            code, wout, err = self._cli("wait", payload["run_id"], "--poll", "0.05")
            self.assertEqual(code, 0, err)
        return payload, json.loads(wout)

    def _builder(self):
        run, _ = self._dispatch("agy", "--model", "agy-claude", "--item", "X-1")
        self.assertEqual(state.load_run(self.repo, run["run_id"]).account, "agy")
        return run["run_id"]

    def test_pinned_same_family_reviewer_on_other_account_is_not_independent(self):
        self._cfg('[roles]\nreviewers = ["claude", "qwen"]\n')
        builder = self._builder()
        r_run, r_done = self._dispatch("claude", "--role", "reviewer", "--of", builder, "--model", "opus")
        self.assertEqual(r_run["model"], "claude/opus")
        self.assertIs(r_run["independent"], False)
        self.assertIs(r_done["independent"], False)
        rec = state.load_run(self.repo, r_run["run_id"])
        self.assertEqual((rec.account, rec.independent), ("claude", False))

    def test_other_family_reviewer_is_independent(self):
        self._cfg('[roles]\nreviewers = ["claude", "qwen"]\n')
        builder = self._builder()
        r_run, r_done = self._dispatch("qwen", "--role", "reviewer", "--of", builder, "--model", "qwen4-max")
        self.assertEqual(r_run["model"], "qwen/qwen4-max")
        self.assertIs(r_run["independent"], True)
        self.assertIs(r_done["independent"], True)
        self.assertIs(state.load_run(self.repo, r_run["run_id"]).independent, True)

    def test_routed_reviewer_skips_same_family(self):
        self._cfg('[roles]\nreviewers = ["claude", "qwen"]\n')
        builder = self._builder()
        r_run, _ = self._dispatch("qwen", "--role", "reviewer", "--of", builder)
        self.assertTrue(r_run["model"].startswith("qwen/"), r_run)
        self.assertIs(r_run["independent"], True)

    def test_no_reviewer_of_another_family_exits_2(self):
        self._cfg('[roles]\nreviewers = ["claude"]\n')
        builder = self._builder()
        before = {r.run_id for r in state.list_runs(self.repo)}
        code, out, err = self._cli("run", "Review", "--role", "reviewer", "--of", builder)
        self.assertEqual(code, 2, err)
        self.assertEqual(out, "")
        self.assertIn("no reviewer from a provider other than agy and a family other than anthropic", err)
        self.assertEqual({r.run_id for r in state.list_runs(self.repo)}, before)


class ReviewGapTests(_Base):
    """Acceptance 4: workers {claude, agy-claude}."""

    def _gaps(self, reviewers):
        self._user_models(AGY_CLAUDE)
        cfg = self._cfg(f'[roles]\nworkers = ["claude", "agy-claude"]\nreviewers = {json.dumps(reviewers)}\n')
        return status.roles_section(cfg, load_catalogue())

    def test_same_family_reviewer_on_another_account_is_a_gap(self):
        s = self._gaps(["claude"])
        self.assertEqual(s["workers"], ["agy", "claude"])
        self.assertEqual(s["review_gaps"], ["agy", "claude"])

    def test_other_family_reviewer_closes_the_gap(self):
        s = self._gaps(["qwen"])
        self.assertEqual(s["review_gaps"], [])
