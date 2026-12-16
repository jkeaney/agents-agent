"""Tests for quota pools/backoff, scoring log/tokens/usage, catalogue, and model table."""
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline import quota
from agent_pipeline.config import load_config
from agent_pipeline.quota import QuotaBook, parse_reset, window_from_text
from agent_pipeline.scoring import log as scoring_log, tokens as scoring_tokens, usage as scoring_usage
from agent_pipeline.selection import catalogue, table
from tests.helpers import HermeticTestCase, copy_repo


class QuotaBookTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def test_pooled_mark_hit_pauses_only_target_pool(self):
        book = QuotaBook(self.repo)
        now = 10_000.0
        win, until, known = book.mark_hit("agy", now=now, reset_at=now + 3600, window="5h", group="gemini")
        self.assertEqual((win, until, known), ("5h:gemini", 13_600.0, True))
        self.assertEqual(book.status("agy", now, groups=("gemini",)), "paused")
        self.assertEqual(book.paused_until("agy", now, groups=("gemini",)), 13_600.0)
        self.assertEqual(book.status("agy", now, groups=("3p",)), "open")
        self.assertIsNone(book.paused_until("agy", now, groups=("3p",)))

        # Unrelated account unaffected; reopen_due clears after reset.
        self.assertEqual(book.status("claude", now), "open")
        reopened = book.reopen_due(13_601.0)
        self.assertEqual(len(reopened), 1)
        self.assertEqual(book.status("agy", 13_601.0, groups=("gemini",)), "open")

    def test_grouped_pause_spares_models_with_no_group(self):
        book = QuotaBook(self.repo)
        now = 30_000.0
        book.mark_hit("agy", now=now, reset_at=now + 3600, window="5h", group="gemini")
        self.assertEqual(book.status("agy", now, groups=("gemini",)), "paused")
        self.assertEqual(book.status("agy", now, groups=None), "open")
        self.assertIsNone(book.paused_until("agy", now, groups=None))
        self.assertEqual(book.status("agy", now), "paused")  # account view: every window

        book.mark_hit("agy", now=now, reset_at=now + 3600, window="weekly")
        self.assertEqual(book.status("agy", now, groups=None), "paused")
        self.assertEqual(book.status("agy", now, groups=("gemini",)), "paused")

    def test_busy_mark_hit_sets_transient_backoff_without_pause(self):
        book = QuotaBook(self.repo)
        now = 20_000.0
        win, until, known = book.mark_hit("agy", now=now, reset_at=None, group="gemini", busy=True)
        self.assertEqual((win, until, known), ("backoff:gemini", 20_600.0, False))
        self.assertEqual(book.backoff_until("agy", now, groups=("gemini",)), 20_600.0)
        self.assertIsNone(book.paused_until("agy", now, groups=("gemini",)))
        self.assertEqual(book.status("agy", now, groups=("gemini",)), "backoff")
        self.assertEqual(book.status("agy", now, groups=("3p",)), "open")
        self.assertEqual(book.status("agy", 20_601.0, groups=("gemini",)), "open")

    def test_atomic_usage_probes_cache_and_reset_parsing(self):
        from agent_pipeline import usage
        calls = []
        usage.register("acme", lambda acct, *, context: calls.append(acct) or [])
        self.addCleanup(usage._readers.pop, "acme", None)
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\n[profiles.acme]\nbase_url = "https://ex.test"\n'
            'key_env = "ACME_KEY"\nkey_as = "ANTHROPIC_API_KEY"\nmodel = "m"\nreader = "acme"\n'
        )
        book = QuotaBook(self.repo)
        probes = book.path.with_name("usage-probes.json")
        with mock.patch.object(quota.os, "replace", wraps=os.replace) as rep:
            book.refresh_usage(1000.0, accounts={"claude-acme"})
            book.refresh_usage(1200.0, accounts={"claude-acme"})  # within 600s -> cached
        self.assertEqual(calls, ["claude-acme"])
        self.assertIn(str(probes), [str(c.args[1]) for c in rep.call_args_list])
        self.assertEqual(json.loads(probes.read_text())["claude-acme"], 1000.0)
        self.assertEqual(window_from_text("You've hit your weekly limit"), "weekly")
        self.assertEqual(parse_reset("in 2 hours", 1000.0), 8200.0)


class ScoringAndCatalogueTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def test_log_append_outcome_and_torn_lines(self):
        ev1 = scoring_log.append_run(self.repo, {"run_id": "r1", "executor": "claude", "model": "sonnet", "wall_s": 5.0})
        ev2 = scoring_log.append_run(self.repo, {"run_id": "r2", "executor": "qwen", "model": "qwen4-max", "wall_s": 8.0})
        self.assertEqual(ev1["event"], "attempt")
        scoring_log.record_outcome(self.repo, "r1", "rework", notes="fix lint")
        scoring_log.record_outcome(self.repo, "r1", "landed")
        scoring_log.record_outcome(self.repo, "r2", "abandoned")
        with scoring_log.log_path(self.repo).open("a") as fh:
            fh.write("{torn line\n")
        runs = scoring_log.read_runs(self.repo)
        self.assertTrue(runs["r1"]["landed"])
        self.assertTrue(runs["r1"]["rework"])
        self.assertTrue(runs["r2"]["abandoned"])
        self.assertGreaterEqual(len(scoring_log.read_runs(self.repo, since=ev2["ts"] - 1)), 2)

    def test_tokens_normalization_and_diagnostic_window_share(self):
        norm_q = scoring_tokens.normalise_usage("qwen", {"input_tokens": 500, "output_tokens": 50, "cache_read_tokens": 200}, requests=3)
        self.assertEqual(norm_q, {"input": 300, "output": 50, "cache_read": 200, "cache_write": None, "requests": 3, "total": 550})
        self.assertEqual(scoring_tokens.fresh_tokens(norm_q), 350)
        self.assertEqual(scoring_tokens.ceiling_tokens(norm_q), 370.0)

        share = scoring_usage.window_share({"windows": {"5h": 0.1, "weekly": 0.2}},
                                           {"windows": {"5h": 0.25, "weekly": 0.21}}, overlap=1)
        self.assertTrue(share["diagnostic"])
        self.assertEqual(share["overlap"], 1)
        self.assertAlmostEqual(share["5h"], 0.15)
        self.assertAlmostEqual(share["weekly"], 0.01)

    def test_catalogue_ignores_legacy_prose_keys_and_renders_table(self):
        (self.config_home / "models.toml").write_text(
            '[models.sonnet]\nintelligence = "high"\nspeed = "fast"\nuse_for = ["legacy"]\n'
            'best_when = "ignored"\navoid_when = "ignored"\n'
        )
        cat = catalogue.load_catalogue()
        self.assertIn("sonnet", cat)
        self.assertFalse(hasattr(cat["sonnet"], "use_for"))
        cfg = load_config(self.repo)
        rows = {r["key"]: r for r in table.model_table(cat, cfg)}
        self.assertEqual(rows["sonnet"]["market"]["provider"], "claude")
        self.assertEqual(rows["sonnet"]["market"]["plan"]["kind"], "plan")
        self.assertEqual(rows["fable"]["market"]["plan"]["kind"], "metered")
        self.assertTrue(rows["sonnet"]["use"]["roles"]["builder"]["offered"])
