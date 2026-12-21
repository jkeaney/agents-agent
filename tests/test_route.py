"""Tests for empirical cheapest-capable routing (`agent_pipeline.selection.route`)."""
import contextlib
import hashlib
import io
import json
import os
import tempfile
import time
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state
from agent_pipeline.config import load_config
from agent_pipeline.quota import QuotaBook
from agent_pipeline.scoring.log import append_run, record_outcome
from agent_pipeline.selection import route
from agent_pipeline.selection.catalogue import load_catalogue
from tests.helpers import HermeticTestCase, copy_repo


class RouteTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def _write_cfg(self, extra: str) -> None:
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\n' + extra
        )

    def _log_attempt(self, rid: str, *, executor="claude", model="sonnet", effort="medium",
                     cls="medium", outcome="landed", wall_s=10.0, attempt=1,
                     tokens=None, diff_lines=5, reviewer_costs=None, no_diff=False, item=None):
        tok = tokens or {"input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 0}
        append_run(self.repo, {
            "run_id": rid, "item_id": item or rid, "executor": executor, "model": model,
            "effort": effort, "cls": cls, "task_class": cls, "outcome": outcome,
            "wall_s": wall_s, "attempt": attempt, "tokens": tok,
            "diff_lines": diff_lines, "no_diff": no_diff,
            **({"reviewer_costs": reviewer_costs} if reviewer_costs else {}),
        })

    def test_eligibility_filtering_and_frontier_allowed_on_fresh_items(self):
        self._write_cfg(
            '[accounts]\nenabled = ["claude", "qwen", "agy"]\n'
            '[models]\nallow_metered = false\ndisabled = ["haiku", "qwen3.8-flash", "qwen3.8-max"]\n'
        )
        cfg = load_config(self.repo)
        rec = route.recommend(self.repo, cfg, task_class="medium", prompt_tokens=1000)
        by_key = {c["model"]: c for c in rec.candidates}

        # Cost == "api" blocked when allow_metered is off; enabled when allow_metered = true.
        self.assertFalse(by_key["fable"]["eligible"])
        self.assertIn("allow_metered", by_key["fable"]["reason"])
        self.assertFalse(by_key["haiku"]["eligible"])
        self.assertEqual(by_key["haiku"]["reason"], "disabled")

        # Frontier flat/plan models are NOT blanket-blocked on fresh items.
        for frontier in ("qwen4-max", "gemini-4-neon", "opus"):
            self.assertTrue(by_key[frontier]["eligible"], frontier)
        self.assertTrue(rec.model)
        self.assertTrue(rec.exploratory)

        # allow_metered list enables matching model; context_k filter excludes smaller context.
        self._write_cfg(
            '[accounts]\nenabled = ["claude", "agy"]\n'
            '[models]\nallow_metered = ["fable"]\n'
        )
        cfg2 = load_config(self.repo)
        rec2 = route.recommend(self.repo, cfg2, prompt_tokens=600_000)
        by_key2 = {c["model"]: c for c in rec2.candidates}
        self.assertTrue(by_key2["fable"]["eligible"])
        self.assertFalse(by_key2["gemini-4-neon"]["eligible"])  # 512k < 600k
        self.assertIn("context", by_key2["gemini-4-neon"]["reason"])

    def test_profile_executor_must_be_enabled(self):
        profile = (
            '[profiles.kimi]\nbase_url = "https://api.kimi.com/coding/"\n'
            'key_env = "KIMI_API_KEY"\nkey_as = "ANTHROPIC_API_KEY"\nmodel = "k3.1-pro"\n'
        )
        for enabled, eligible in (('["claude", "qwen"]', False),
                                  ('["claude", "qwen", "claude-kimi"]', True),
                                  ('["claude-kimi"]', True), ('[]', False)):
            with self.subTest(enabled=enabled), mock.patch.dict(os.environ, {"KIMI_API_KEY": "sk-test"}):
                self._write_cfg(f'[accounts]\nenabled = {enabled}\n' + profile)
                rec = route.recommend(self.repo, load_config(self.repo), task_class="large")
                rows = [c for c in rec.candidates if c["executor"] == "claude-kimi"]
                self.assertTrue(rows)
                self.assertEqual(any(c["eligible"] for c in rows), eligible)
                if not eligible:
                    self.assertTrue(all(c["reason"] == "disabled" for c in rows))
                if enabled == '[]':
                    self.assertEqual(rec.model, "")

    def test_kimi_routes_routine_work_and_refuses_disallowed_profile_models(self):
        profile = (
            '[accounts]\nenabled = ["claude-kimi"]\n'
            '[profiles.kimi]\nbase_url = "https://api.kimi.ai/coding/"\n'
            'key_env = "KIMI_API_KEY"\nkey_as = "ANTHROPIC_API_KEY"\nmodel = "kimi-for-coding"\n'
            'models = ["kimi-for-coding"]\n'
        )
        self._write_cfg(profile)
        with mock.patch.dict(os.environ, {"KIMI_API_KEY": "test"}):
            rec = route.recommend(self.repo, load_config(self.repo), task_class="small")
        self.assertEqual((rec.model, rec.effort), ("kimi-for-coding", "low"))

        self._write_cfg(profile + '[models]\nenabled = ["k3.1-pro"]\n')
        with mock.patch.dict(os.environ, {"KIMI_API_KEY": "test"}):
            rec = route.recommend(self.repo, load_config(self.repo), task_class="large")
        by_key = {row["model"]: row for row in rec.candidates}
        self.assertEqual(by_key["k3.1-pro"]["reason"], "model not allowed by provider profile")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), "run", "--model", "k3.1-pro", "Write a fixture"])
        self.assertEqual(code, 2)
        self.assertIn("k3.1-pro is not allowed by [profiles.kimi].models", err.getvalue())
        self.assertEqual(state.list_runs(self.repo), [])

    def test_metered_models_require_boolean_opt_in_or_matching_allowlist(self):
        (self.config_home / "models.toml").write_text(
            '[models.opus]\ncost = "api"\n'
            '[models."fable-5.1"]\nenabled = true\n'
        )
        all_metered = {"opus", "fable", "fable-5.1"}
        for value, expected in (
            ('["opus"]', {"opus"}), ('["claude-fable-5-1"]', {"fable-5.1"}),
            ('["claude"]', all_metered), ('true', all_metered),
            ('false', set()), (None, set()), ('[]', set()), ('["*"]', set()),
        ):
            with self.subTest(value=value):
                setting = f'[models]\nallow_metered = {value}\n' if value is not None else ''
                self._write_cfg('[accounts]\nenabled = ["claude"]\n' + setting)
                rec = route.recommend(self.repo, load_config(self.repo), task_class="large")
                self.assertEqual({c["model"] for c in rec.candidates if c["cost"] == "api" and c["eligible"]},
                                 expected)

    def test_provider_cli_missing_and_quota_pause_backoff_exclusion(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "agy"]\n')
        cfg = load_config(self.repo)
        now = 10_000.0
        book = QuotaBook(self.repo, cfg.quota)
        book.mark_hit("agy", now=now, reset_at=now + 3600, window="5h", group="gemini")
        book.mark_hit("agy", now=now, reset_at=now + 3600, window="5h", group="3p")
        book.mark_hit("claude", now=now, reset_at=None, busy=True)

        with mock.patch("agent_pipeline.selection.route.time.time", return_value=now), \
                mock.patch("agent_pipeline.executors.program_installed", side_effect=lambda b: b != "qwen"):
            rec = route.recommend(self.repo, cfg, exclude=["gemini-4-argon"])
        by_key = {c["model"]: c for c in rec.candidates}
        self.assertEqual(by_key["gemini-4-neon"]["reason"], "quota paused")
        self.assertEqual(by_key["sonnet"]["reason"], "quota backoff")
        self.assertEqual(by_key["gemini-4-argon"]["reason"], "excluded")
        self.assertEqual(by_key["qwen4-max"]["reason"], "executor not enabled")
        self.assertEqual(rec.model, "")

    def test_empirical_folding_cost_per_landed_and_demotion(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        cfg = load_config(self.repo)
        # sonnet: 2 failed attempts (rework) + 1 landed with reviewer tokens -> 3 trials, 1 landed.
        # Price for sonnet: input=$2/M, output=$10/M.
        # Attempt 1: 1M input = $2, rework
        # Attempt 2: 1M input + reviewer 1M input (sonnet) = $2 + $2 = $4, rework
        # Attempt 3: 1M input = $2, landed -> total $8 / 1 landed = $8.0/landed
        # first_pass = 0 -> Laplace (0+1)/(3+2) = 0.2 -> < 0.5 -> demoted!
        self._log_attempt("r1", model="sonnet", outcome="rework", wall_s=10.0)
        self._log_attempt("r2", model="sonnet", outcome="rework", wall_s=20.0,
                          reviewer_costs=[{"model": "sonnet", "tokens": {"input": 1_000_000}}])
        self._log_attempt("r3", model="sonnet", outcome="landed", wall_s=30.0, attempt=2)

        # haiku: 3 landed first-pass (price input=$0.1/M) -> total $0.3 / 3 = $0.1/landed, fpr=(3+1)/(3+2)=0.8
        for i in range(3):
            self._log_attempt(f"h{i}", model="haiku", outcome="landed", wall_s=5.0 + i)

        # opus: 3 trials with no_diff=True (1 landed, 2 no-diff) -> ndr >= 0.5 -> demoted
        self._log_attempt("o1", model="opus", outcome="landed", wall_s=12.0, diff_lines=0)
        self._log_attempt("o2", model="opus", outcome="abandoned", wall_s=15.0, no_diff=True)
        self._log_attempt("o3", model="opus", outcome="rework", wall_s=18.0, diff_lines=0)

        # quota runs are excluded from trials/stats
        self._log_attempt("q1", model="haiku", outcome="quota", wall_s=1.0)

        ms = route.model_stats(self.repo, cfg)
        self.assertEqual(ms["totals"], {"runs": 10, "landed": 5, "rework": 3, "abandoned": 1})
        rows = {r["model"]: r for r in ms["by_class"]["medium"]}

        self.assertAlmostEqual(rows["sonnet"]["effective_cost_per_landed"], 8.0)
        self.assertAlmostEqual(rows["sonnet"]["first_pass_rate"], 0.2)
        self.assertEqual(rows["sonnet"]["median_wall_s"], 20.0)
        self.assertTrue(rows["sonnet"]["demoted"])

        self.assertAlmostEqual(rows["haiku"]["effective_cost_per_landed"], 0.1)
        self.assertAlmostEqual(rows["haiku"]["first_pass_rate"], 0.8)
        self.assertEqual(rows["haiku"]["median_wall_s"], 6.0)
        self.assertFalse(rows["haiku"]["demoted"])

        self.assertAlmostEqual(rows["opus"]["no_diff_rate"], 1.0)
        self.assertTrue(rows["opus"]["demoted"])

        # recommend picks haiku (cheapest non-demoted measured)
        rec = route.recommend(self.repo, cfg, task_class="medium", exclude=["opus", "sonnet"])
        self.assertEqual(rec.model, "haiku")
        self.assertFalse(rec.exploratory)

    def test_unpriced_model_uses_reference_price_only_for_fallback(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n')
        cfg = load_config(self.repo)
        for i in range(3):
            self._log_attempt(f"q{i}", executor="qwen", model="qwen3.8-flash",
                              effort="default", cls="small", tokens={"input": 1_000_000})
            self._log_attempt(f"h{i}", model="haiku", cls="small", tokens={"input": 1_000_000})

        rec = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(rec.model, "haiku")
        self.assertFalse(rec.exploratory)
        candidates = {c["model"]: c for c in rec.candidates}
        ref = route._ref_price(load_catalogue()["qwen3.8-flash"])
        self.assertEqual(ref, 1.0)
        self.assertEqual(candidates["qwen3.8-flash"]["trials"], 3)
        self.assertIsNone(candidates["qwen3.8-flash"]["effective_cost_per_landed"])

        rec_estimated = route.recommend(self.repo, cfg, task_class="small", exclude=["haiku"])
        self.assertEqual(rec_estimated.model, "qwen3.8-flash")
        self.assertIn(f"${ref:.2f}/1M ref", rec_estimated.reason)

        # An explicit USD observation is reportable even for an unpriced model.
        record_outcome(self.repo, "q0", "landed", cost_usd=0.01)
        rec = route.recommend(self.repo, cfg, task_class="small")
        flash = next(c for c in rec.candidates if c["model"] == "qwen3.8-flash")
        self.assertEqual(flash["effective_cost_per_landed"], 0.01)
        self.assertEqual(rec.model, "haiku")

    def test_cost_per_landed_excludes_runs_without_usage_or_recorded_cost(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        cfg = load_config(self.repo)
        for model in ("sonnet", "haiku"):
            for i in range(3):
                rid = f"{model}-{i}"
                append_run(self.repo, {"run_id": rid, "item_id": rid, "executor": "claude",
                                       "model": model, "effort": "medium", "cls": "small",
                                       "outcome": "landed",
                                       **({"usage_norm": {"input": None, "output": None}} if i == 2 else {})})
        self._log_attempt("s-landed", cls="small", tokens={"input": 1_000_000})
        self._log_attempt("s-rework", cls="small", outcome="rework", tokens={"input": 1_000_000})
        append_run(self.repo, {"run_id": "s-cost", "item_id": "s-cost", "executor": "claude",
                               "model": "sonnet", "effort": "medium", "cls": "small",
                               "outcome": "landed", "cost_usd": 6.0})
        append_run(self.repo, {"run_id": "h-rework", "item_id": "h-rework", "executor": "claude",
                               "model": "haiku", "effort": "medium", "cls": "small",
                               "outcome": "rework", "cost_usd": 0.1})

        rec = route.recommend(self.repo, cfg, task_class="small")
        candidates = {c["model"]: c for c in rec.candidates}
        self.assertEqual(candidates["sonnet"]["landed"], 5)
        self.assertAlmostEqual(candidates["sonnet"]["effective_cost_per_landed"], 5.0)
        self.assertEqual(candidates["haiku"]["landed"], 3)
        self.assertIsNone(candidates["haiku"]["effective_cost_per_landed"])
        self.assertEqual(rec.model, "sonnet")

    def test_missing_cache_read_price_uses_tenth_of_input_price(self):
        cfg = load_config(self.repo)
        cat = load_catalogue()
        cat["sonnet"] = cat["sonnet"]._replace(price={"input": 2, "output": 10})
        self._log_attempt("cache-only", tokens={"cache_read": 1_000_000})

        with mock.patch.object(route, "load_catalogue", return_value=cat):
            rows = route.model_stats(self.repo, cfg)["by_class"]["medium"]
        self.assertAlmostEqual(rows[0]["effective_cost_per_landed"], 0.2)

    def test_bounded_exploration_picks_cheaper_unmeasured_model_periodically(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                        '[models]\ndisabled = ["haiku", "sonnet", "qwen3.8-max", "qwen3.8-flash"]\n')
        cfg = load_config(self.repo)
        # opus (plan tier, rank=1) has 4 trials in small (4 % EXPLORE_EVERY(4) == 0), all landed.
        # qwen4-max (flat tier, rank=0) has 0 trials -> cheaper tier -> explored on small!
        for i in range(4):
            self._log_attempt(f"op-s{i}", model="opus", cls="small", outcome="landed", wall_s=10.0)
        rec = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(rec.model, "qwen4-max")
        self.assertTrue(rec.exploratory)

        # At 5 trials (5 % 4 != 0), exploit measured opus instead of exploring.
        self._log_attempt("op-s4", model="opus", cls="small", outcome="landed", wall_s=10.0)
        rec2 = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(rec2.model, "opus")
        self.assertFalse(rec2.exploratory)

        # On large (and heavy alias), 0-trial exploration is disabled: exploit measured opus.
        for i in range(4):
            self._log_attempt(f"op-l{i}", model="opus", cls="large", outcome="landed", wall_s=10.0)
        rec_l = route.recommend(self.repo, cfg, task_class="heavy")
        self.assertEqual(rec_l.model, "opus")
        self.assertFalse(rec_l.exploratory)

    def test_in_flight_provider_spread_prefers_idle_provider(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                        '[models]\ndisabled = ["haiku", "opus", "qwen4-max", "qwen3.8-flash"]\n')
        cfg = load_config(self.repo)
        # Unmeasured: qwen3.8-max (flat, coding) is normally cheaper than sonnet (plan, coding).
        rec_idle = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec_idle.model, "qwen3.8-max")

        # Mark qwen as having an active in-flight run -> router spreads to idle claude.
        state.save_run(self.repo, state.RunRecord(
            run_id="live-qwen", item_id="item-1", executor="qwen", model="qwen3.8-max", state="running", started=100.0,
        ))
        rec_spread = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec_spread.model, "sonnet")

        # Measured: even if qwen3.8-max has lower measured cost, busy qwen is deprioritized behind idle claude.
        for i in range(route.MIN_TRIALS):
            self._log_attempt(f"q{i}", executor="qwen", model="qwen3.8-max", effort="default",
                              cls="medium", outcome="landed", tokens={"input": 500_000})
            self._log_attempt(f"c{i}", executor="claude", model="sonnet", effort="medium", cls="medium", outcome="landed")
        rec_measured = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec_measured.model, "sonnet")
        self.assertFalse(rec_measured.exploratory)

        # If all eligible providers are busy, router still selects the cheapest busy provider.
        state.save_run(self.repo, state.RunRecord(
            run_id="live-claude", item_id="item-2", executor="claude", model="sonnet", state="starting", started=101.0,
        ))
        rec_all_busy = route.recommend(self.repo, cfg, task_class="medium")
        self.assertTrue(rec_all_busy.model)

    def test_medium_keeps_measured_winner_on_exploration_slot(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                        '[models]\ndisabled = ["haiku", "sonnet", "qwen3.8-max", "qwen3.8-flash"]\n')
        cfg = load_config(self.repo)
        # Even on an exploration slot, a measured medium model wins.
        for i in range(4):
            self._log_attempt(f"op-m{i}", model="opus", cls="medium", outcome="landed", wall_s=10.0)
        rec = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec.model, "opus")
        self.assertFalse(rec.exploratory)
        self.assertIn("cheapest capable", rec.reason)
        untried = next(c for c in rec.candidates if c["model"] == "qwen4-max")
        self.assertEqual((untried["eligible"], untried["trials"]), (True, 0))

        # At 5 trials (5 % 4 != 0), exploit measured opus.
        self._log_attempt("op-m4", model="opus", cls="medium", outcome="landed", wall_s=10.0)
        rec2 = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec2.model, "opus")
        self.assertFalse(rec2.exploratory)

    def test_all_demoted_falls_back_and_outcome_update_folds(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n'
                        '[models]\ndisabled = ["opus", "haiku"]\n')
        cfg = load_config(self.repo)
        for i in range(3):
            self._log_attempt(f"s{i}", model="sonnet", outcome="rework", no_diff=True)
        record_outcome(self.repo, "s2", "landed")
        rec = route.recommend(self.repo, cfg, task_class="medium")
        # Only sonnet is eligible (even though demoted), so fallback selects it.
        self.assertEqual(rec.model, "sonnet")
        self.assertEqual(rec.candidates[0]["model"] if len(rec.candidates) == 1 else next(c for c in rec.candidates if c["model"] == "sonnet")["reason"], "demoted")
        self.assertEqual(load_catalogue()["sonnet"].executor, "claude")

    def test_resolve_model_returns_route_reason(self):
        from agent_pipeline.commands.build import _resolve_model
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        cfg = load_config(self.repo)

        *_, route_reason = _resolve_model(self.repo, cfg, None, None, "medium", 1000)
        self.assertIsInstance(route_reason, str)
        self.assertTrue(route_reason)

        *_, explicit_reason = _resolve_model(self.repo, cfg, "sonnet", None, "medium", 1000)
        self.assertEqual(explicit_reason, "explicit")

        *_, custom_reason = _resolve_model(self.repo, cfg, "claude/custom-model", None, "medium", 1000)
        self.assertEqual(custom_reason, "explicit")

    def test_cold_start_large_prefers_frontier_and_falls_back_to_coding(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        cfg = load_config(self.repo)

        # On cold start, large prefers frontier (opus) even when cheaper coding-only (sonnet) is eligible.
        rec_large = route.recommend(self.repo, cfg, task_class="large")
        self.assertEqual(rec_large.model, "opus")
        self.assertTrue(rec_large.exploratory)

        # If no frontier model is eligible, large falls back to coding (sonnet) over fast/cheap (haiku).
        rec_large_no_frontier = route.recommend(self.repo, cfg, task_class="large", exclude=["opus"])
        self.assertEqual(rec_large_no_frontier.model, "sonnet")

        # Medium still picks the cheaper coding model (sonnet) over pricier frontier (opus).
        rec_medium = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec_medium.model, "sonnet")

    def test_large_capability_floor_blocks_haiku_even_with_landed_runs(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n')
        cfg = load_config(self.repo)
        cat = load_catalogue()

        # Seed 1..MIN_TRIALS landed runs for haiku on large; frontier models must still be picked.
        for i in range(1, route.MIN_TRIALS + 1):
            self._log_attempt(f"h-l{i}", model="haiku", cls="large", outcome="landed", wall_s=5.0)
            rec_fresh = route.recommend(self.repo, cfg, task_class="large")
            self.assertNotEqual(rec_fresh.model, "haiku")
            self.assertIn("frontier", (cat[rec_fresh.model].tags or {}).get("purpose") or ())

            # Rework rotation with opus excluded still picks another frontier model (never haiku).
            rec_rot = route.recommend(self.repo, cfg, task_class="large", exclude=["opus"])
            self.assertNotEqual(rec_rot.model, "haiku")
            self.assertIn("frontier", (cat[rec_rot.model].tags or {}).get("purpose") or ())

    def test_large_single_landed_trial_does_not_lock_out_unmeasured_frontier(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n')
        cfg = load_config(self.repo)

        # opus has n=1 (< MIN_TRIALS) landed run on large; unmeasured frontier (qwen4-max) is not locked out.
        self._log_attempt("op-l0", model="opus", cls="large", outcome="landed", wall_s=10.0)
        rec = route.recommend(self.repo, cfg, task_class="large")
        self.assertEqual(rec.model, "qwen4-max")
        self.assertTrue(rec.exploratory)

        # Likewise, if qwen4-max has n=1 landed run, unmeasured frontier opus is not locked out.
        self._log_attempt("qw-l0", executor="qwen", model="qwen4-max", effort="default", cls="large", outcome="landed", wall_s=10.0)
        self._log_attempt("qw-l1", executor="qwen", model="qwen4-max", effort="default", cls="large", outcome="landed", wall_s=10.0)
        rec2 = route.recommend(self.repo, cfg, task_class="large")
        self.assertEqual(rec2.model, "opus")
        self.assertTrue(rec2.exploratory)

        # Once qwen4-max reaches MIN_TRIALS, it enters measured selection and is exploited.
        self._log_attempt("qw-l2", executor="qwen", model="qwen4-max", effort="default", cls="large", outcome="landed", wall_s=10.0)
        rec3 = route.recommend(self.repo, cfg, task_class="large")
        self.assertEqual(rec3.model, "qwen4-max")
        self.assertFalse(rec3.exploratory)

    def test_medium_capability_floor_excludes_fast_models_even_with_landed_runs(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        cfg = load_config(self.repo)
        cat = load_catalogue()

        # Seed MIN_TRIALS landed runs for haiku (fast/cheap) on medium.
        for i in range(route.MIN_TRIALS):
            self._log_attempt(f"h-m{i}", model="haiku", cls="medium", outcome="landed", wall_s=5.0)

        # Coding/frontier models (sonnet/opus) are eligible, so fast/cheap haiku is excluded.
        rec = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec.model, "sonnet")
        purposes = (cat[rec.model].tags or {}).get("purpose") or ()
        self.assertTrue("coding" in purposes or "frontier" in purposes)

    def test_medium_reserves_plan_frontier_models_like_neon_for_large(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "agy"]\n[models]\ndisabled = ["agy-claude-opus", "agy-claude-sonnet"]\n')
        cfg = load_config(self.repo)
        # On medium, everyday coding (sonnet) is preferred over plan frontier (gemini-4-neon, opus),
        # even if claude is busy or on untried-provider exploration.
        rec_cold = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec_cold.model, "sonnet")

        for i in range(4):
            self._log_attempt(f"s-m{i}", model="sonnet", cls="medium", outcome="landed", wall_s=10.0)
        rec_explore = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec_explore.model, "sonnet")
        self.assertFalse(rec_explore.exploratory)

        # On large, plan frontier models (gemini-4-argon, gemini-4-neon, opus) ARE candidates.
        rec_large = route.recommend(self.repo, cfg, task_class="large", exclude=["gemini-4-argon"])
        self.assertEqual(rec_large.model, "gemini-4-neon")

    def test_small_cold_start_never_routes_to_frontier(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen", "agy"]\n')
        cfg = load_config(self.repo)
        cat = load_catalogue()

        for i in range(30):
            rec = route.recommend(self.repo, cfg, task_class="small")
            self.assertTrue(rec.model)
            purposes = (cat[rec.model].tags or {}).get("purpose") or ()
            self.assertNotIn("frontier", purposes, f"pick {i}: {rec.model} has frontier tag")
            self._log_attempt(
                f"s-{i}",
                executor=cat[rec.model].executor,
                model=rec.model,
                effort=rec.effort,
                cls="small",
                outcome="landed",
            )

    def test_small_falls_back_to_frontier_with_reason_when_no_non_frontier_eligible(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n'
                        '[models]\ndisabled = ["haiku", "sonnet"]\n')
        cfg = load_config(self.repo)
        rec = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(rec.model, "opus")
        self.assertIn("no non-frontier model eligible", rec.reason)

    def test_medium_excludes_flat_frontier_when_coding_non_frontier_eligible(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                        '[models]\ndisabled = ["haiku", "qwen3.8-max", "qwen3.8-flash"]\n')
        cfg = load_config(self.repo)
        # sonnet (plan, coding) is eligible, so flat frontier qwen4-max is excluded on medium.
        rec = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec.model, "sonnet")

    def test_unmeasured_sort_prefers_cheaper_tier_over_fewer_trials(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                        '[models]\ndisabled = ["haiku", "opus", "qwen4-max", "qwen3.8-max"]\n')
        cfg = load_config(self.repo)
        # qwen3.8-flash (flat) with 1 trial still beats sonnet (plan) with 0 trials.
        self._log_attempt("qf-0", executor="qwen", model="qwen3.8-flash", effort="default", cls="small", outcome="landed")
        rec = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(rec.model, "qwen3.8-flash")

    def test_timeouts_count_as_trials_and_demote(self):
        cfg = load_config(self.repo)
        for i in range(3):
            self._log_attempt(f"timeout-{i}", model="haiku", outcome="timeout")
        row = next(r for r in route.model_stats(self.repo, cfg)["by_class"]["medium"] if r["model"] == "haiku")
        self.assertEqual(row["trials"], 3)
        self.assertEqual(row["landed"], 0)
        self.assertTrue(row["demoted"])

    def test_retest_offered_without_measured_model_in_pool(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n'
                        '[models]\ndisabled = ["opus", "sonnet"]\n')
        cfg = load_config(self.repo)
        for i in range(3):
            self._log_attempt(f"h-fail-{i}", model="haiku", cls="small", outcome="rework")
        for i in range(20):
            self._log_attempt(f"s-ok-{i}", model="sonnet", cls="small", outcome="landed")
        rec = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(rec.model, "haiku")
        self.assertTrue(rec.exploratory)
        self.assertIn("retesting demoted model", rec.reason)

    def test_demotion_cooldown_offers_trial_after_20_runs_and_redemotes_on_failure(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n'
                        '[models]\ndisabled = ["opus"]\n')
        cfg = load_config(self.repo)
        for i in range(route.MIN_TRIALS):
            self._log_attempt(f"h-fail-{i}", model="haiku", cls="small", outcome="rework")

        # 19 further runs in small: haiku stays demoted.
        for i in range(19):
            self._log_attempt(f"s-ok-{i}", model="sonnet", cls="small", outcome="landed")
        rec_19 = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(rec_19.model, "sonnet")
        self.assertTrue(next(c for c in rec_19.candidates if c["model"] == "haiku")["demoted"])

        # 20th further run in small: haiku is offered one trial again.
        self._log_attempt("s-ok-19", model="sonnet", cls="small", outcome="landed")
        rec_20 = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(rec_20.model, "haiku")
        self.assertTrue(rec_20.exploratory)

        # Trial does not land -> haiku returns to demoted status.
        self._log_attempt("h-retest", model="haiku", cls="small", outcome="rework")
        rec_after = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(rec_after.model, "sonnet")
        self.assertTrue(next(c for c in rec_after.candidates if c["model"] == "haiku")["demoted"])

    def test_demotion_ignores_runs_older_than_30_days(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        cfg = load_config(self.repo)
        now = 2_000_000_000.0
        old_ts = now - (31 * 86400)
        with mock.patch("agent_pipeline.scoring.log.time.time", side_effect=[old_ts + i for i in range(3)]):
            for i in range(route.MIN_TRIALS):
                self._log_attempt(f"h-old-{i}", model="haiku", cls="medium", outcome="rework")

        with mock.patch("agent_pipeline.selection.route.time.time", return_value=now):
            rows = {r["model"]: r for r in route.model_stats(self.repo, cfg)["by_class"]["medium"]}
        self.assertEqual(rows["haiku"]["trials"], 3)
        self.assertFalse(rows["haiku"]["demoted"])

    def test_outcomeless_and_cancelled_runs_not_counted_as_trials_or_failures(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        cfg = load_config(self.repo)
        for i in range(3):
            self._log_attempt(f"h-land-{i}", model="haiku", cls="medium", outcome="landed")
            self._log_attempt(f"h-none-{i}", model="haiku", cls="medium", outcome=None)
        self._log_attempt("h-cancel-0", model="haiku", cls="medium", outcome="cancelled")
        self._log_attempt("h-cancel-1", model="haiku", cls="medium", outcome=None)
        record_outcome(self.repo, "h-cancel-1", "cancelled")
        self._log_attempt("h-cancel-2", model="haiku", cls="medium", outcome="cancelled")

        ms = route.model_stats(self.repo, cfg)
        self.assertEqual(ms["totals"], {"runs": 9, "landed": 3, "rework": 0, "abandoned": 3})
        row = next(r for r in ms["by_class"]["medium"] if r["model"] == "haiku")
        self.assertEqual(row["trials"], 3)
        self.assertEqual(row["landed"], 3)
        self.assertAlmostEqual(row["first_pass_rate"], 0.8)
        self.assertFalse(row["demoted"])

    def test_rejected_outcome_event_treated_as_rework(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        cfg = load_config(self.repo)
        self._log_attempt("s-rej", model="sonnet", cls="medium", outcome=None)
        record_outcome(self.repo, "s-rej", "rejected")

        ms = route.model_stats(self.repo, cfg)
        self.assertEqual(ms["totals"], {"runs": 1, "landed": 0, "rework": 1, "abandoned": 0})
        row = next(r for r in ms["by_class"]["medium"] if r["model"] == "sonnet")
        self.assertEqual(row["trials"], 1)
        self.assertAlmostEqual(row["first_pass_rate"], round(1 / 3, 4))

    def _fp_row(self, model="haiku"):
        ms = route.model_stats(self.repo, load_config(self.repo))
        return next(r for r in ms["by_class"]["medium"] if r["model"] == model)

    def _log_cause(self, rid, cause, **kw):
        self._log_attempt(rid, **kw)
        if cause:
            state.append_log(self.repo, {"event": "outcome", "run_id": rid, "ts": time.time(), "cause": cause})

    def _cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--repo", str(self.repo), *argv])
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_non_model_reworks_preserve_capability(self):
        model = "gpt-6.1-terra"
        for i, cause in enumerate(("package", "stale_premise", "package_scope", "package_verify")):
            self._log_cause(f"pkg-{i}", cause, executor="codex", model=model, outcome="rework", no_diff=True)
        self.assertFalse(self._fp_row(model)["demoted"])
        self._log_cause("env", "environment", executor="codex", model=model, outcome="rework", no_diff=True)
        self._log_attempt("ok", executor="codex", model=model)
        row = self._fp_row(model)
        self.assertEqual(row["trials"], 6)
        self.assertEqual(row["first_pass"]["trials"], 6)
        self.assertAlmostEqual(row["first_pass_rate"], 0.6667)
        self.assertEqual(row["first_pass_excl_package"]["trials"], 2)
        self.assertEqual(row["no_diff_rate"], 0)
        self.assertFalse(row["demoted"])

    def test_auto_rework_exclusion_uses_record_or_latest_rework(self):
        from agent_pipeline.commands import build
        from agent_pipeline.config import ConfigError
        prior = state.RunRecord(run_id="prior", item_id="task", executor="codex", model="gpt-6.1-terra",
                                branch="trunk", state="rework")
        for cause, in_record in (("package", True), ("stale_premise", False), ("environment", False), ("model", False)):
            with self.subTest(cause=cause):
                prior.cause = cause if in_record else None
                state.save_run(self.repo, prior)
                if not in_record:
                    state.append_log(self.repo, state.run_event(prior, "rework", cause=cause))
                with mock.patch.object(build, "_resolve_model", side_effect=ConfigError("end probe")) as resolve:
                    with contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(cli.main(["--repo", str(self.repo), "run", "repair", "--item", "task"]), 2)
                self.assertEqual(resolve.call_args.kwargs["exclude"], {prior.model} if cause == "model" else None)

    def test_frontier_reference_price_is_never_measured_usd(self):
        cat = load_catalogue()
        astra, sol = cat["gpt-6.3-astra"], cat["gpt-6.2-sol"]
        self.assertEqual(route._ref_price(astra), 20)
        self.assertGreater(route._ref_price(astra), route._ref_price(sol))
        self._log_attempt("usage", executor="codex", model=astra.key)
        row = self._fp_row(astra.key)
        self.assertFalse(row["priced"])
        self.assertIsNone(row["effective_cost_per_landed"])
        record_outcome(self.repo, "usage", "landed", cost_usd=0.12)
        self.assertEqual(self._fp_row(astra.key)["effective_cost_per_landed"], 0.12)

    def test_unpriced_zero_trial_waits_for_exploration_slot(self):
        self._write_cfg('[accounts]\nenabled = ["codex"]\n')
        cfg = load_config(self.repo)
        model = "gpt-6.3-astra"
        exclude = set(load_catalogue()) - {model}
        self._log_attempt("other", cls="small")
        self.assertFalse(route.recommend(self.repo, cfg, "small", exclude=exclude).model)
        for i in range(3):
            self._log_attempt(f"other-{i}", cls="small")
        rec = route.recommend(self.repo, cfg, "small", exclude=exclude)
        self.assertEqual((rec.model, rec.exploratory), (model, True))

    def test_measured_price_precedes_partial_executor_load(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "codex"]\n')
        cfg = load_config(self.repo)
        cheap, expensive = "gpt-6.2-sol", "sonnet"
        exclude = set(load_catalogue()) - {cheap, expensive}
        for i in range(3):
            self._log_attempt(f"cheap-{i}", executor="codex", model=cheap, effort="low", cls="small",
                              tokens={"input": 5000})
            self._log_attempt(f"expensive-{i}", model=expensive, cls="small", tokens={"input": 985000})
        for n, expected in ((1, cheap), (2, expensive)):
            state.save_run(self.repo, state.RunRecord(run_id=f"live-{n}", executor="codex", state="running",
                                                      supervisor_pid=os.getpid()))
            rec = route.recommend(self.repo, cfg, "small", exclude=exclude)
            self.assertEqual(rec.model, expected)
            if n == 2:
                row = next(c for c in rec.candidates if c["model"] == cheap)
                self.assertEqual((row["eligible"], row["reason"]), (False, "executor at max_concurrent"))

    def test_reviewer_inherits_normalized_builder_class(self):
        from agent_pipeline.commands import build
        from agent_pipeline.config import ConfigError
        self._write_cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["claude"]\n')
        builder = state.RunRecord(run_id="builder", executor="codex", account="codex", cls="heavy",
                                  state="exited", branch="trunk")
        state.save_run(self.repo, builder)
        role = ["--role", "reviewer", "--of", "builder"]
        for override, expected, model in (([], "large", "opus"), (["medium"], "medium", "sonnet")):
            args = ["--class", *override] if override else []
            rec = json.loads(self._cli("models", "recommend", *role, *args, "--json"))
            self.assertEqual(rec["model"], model)
            args = ["--task-class", *override] if override else []
            with mock.patch.object(build, "_resolve_model", side_effect=ConfigError("end probe")) as resolve:
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.main(["--repo", str(self.repo), "run", "review", *role, *args]), 2)
            self.assertEqual(resolve.call_args.args[4], expected)

    def test_models_list_flags_and_wait_cost_provenance(self):
        model = "gpt-6.3-astra"
        self._log_attempt("sol", executor="codex", model="gpt-6.2-sol")
        rows = json.loads(self._cli("models", "list", "--all", "--json"))["models"]
        priced = next(r for r in rows if r["key"] == "gpt-6.2-sol")
        self.assertFalse(priced["unpriced"])
        self.assertFalse(priced["unmeasured"])
        row = next(r for r in rows if r["key"] == model)
        self.assertTrue(row["unpriced"])
        self.assertTrue(row["unmeasured"])
        table = self._cli("models", "list", "--all")
        line = next(line for line in table.splitlines() if line.split()[0] == model)
        self.assertIn("unpriced", line)
        self.assertIn("0*", line)
        share = {"5h": 0.01, "weekly": None}
        for key, source in ((model, "unpriced"), ("gpt-6.2-sol", "list_price")):
            rec = state.RunRecord(run_id=key, executor="codex", model=key, state="exited", window_share=share)
            state.save_run(self.repo, rec)
            payload = json.loads(self._cli("wait", key))
            self.assertEqual((payload["window_share"], payload["cost_source"]), (share, source))
            self.assertIsNone(payload["cost_est"])

    def test_wait_estimates_priced_models_with_partial_cache_prices(self):
        cat = load_catalogue()
        m = 1_000_000
        cases = (  # Absent cache rates derive from the input rate, as in routing (cache_read 0.1x, cache_write 1.25x).
            ("gemini-4-neon", "agy", {"input": m, "output": m, "cache_read": m, "cache_write": m}, 21.9),
            ("qwen4-max", "qwen", {"input": m, "output": 0, "cache_read": 2 * m, "cache_write": m}, 3.525),
            ("sonnet", "claude", {"input": m, "output": 0, "cache_read": 0, "cache_write": m}, 4.5),
        )
        for key, executor, usage, expected in cases:
            with self.subTest(model=key):
                if key != "sonnet": self.assertNotIn("cache_write", cat[key].price)  # partial price tables
                rec = state.RunRecord(run_id=f"w-{key}", executor=executor, model=key, state="exited", usage_norm=usage)
                state.save_run(self.repo, rec)
                payload = json.loads(self._cli("wait", rec.run_id))
                self.assertEqual(payload["cost_source"], "list_price")
                self.assertAlmostEqual(payload["cost_est"], expected)
                self.assertAlmostEqual(payload["cost_est"], route._tokens_usd(usage, cat[key]))
                self.assertAlmostEqual(state.load_run(self.repo, rec.run_id).cost_est, expected)

    def test_explicit_zero_cache_write_rate_is_preserved_in_routing_and_wait(self):
        from agent_pipeline.commands import wait
        m = 1_000_000
        usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": m}
        cat = load_catalogue()
        for price, expected in (({"input": 2, "output": 10, "cache_write": 0}, 0.0),
                                ({"input": 2, "output": 10, "cache_write_ratio": 0}, 0.0),
                                ({"input": 2, "output": 10}, 2.5)):  # missing rate keeps the 1.25x fallback
            with self.subTest(price=price):
                cat["sonnet"] = cat["sonnet"]._replace(price=price)
                self.assertEqual(route.token_rates(price)["cache_write"], expected)
                self.assertAlmostEqual(route._tokens_usd(usage, cat["sonnet"]), expected)
                rid = f"zero-cw-{len(price)}-{expected}"
                with mock.patch.object(route, "load_catalogue", return_value=cat):
                    rows = route._fold_stats({rid: {"run_id": rid, "executor": "claude", "model": "sonnet",
                                                    "effort": "medium", "task_class": "small", "landed": True,
                                                    "outcome": "landed", "tokens": usage}}, cat)[0]
                self.assertAlmostEqual(rows[("small", "sonnet", "medium")]["effective_cost_per_landed"], expected)
                rec = state.RunRecord(run_id=f"w-{rid}", executor="claude", model="sonnet", state="exited", usage_norm=usage)
                state.save_run(self.repo, rec)
                with mock.patch.object(wait, "load_catalogue", return_value=cat):
                    payload = json.loads(self._cli("wait", rec.run_id))
                self.assertEqual(payload["cost_source"], "list_price")
                self.assertAlmostEqual(payload["cost_est"], expected)

    def test_unpriced_frontier_ranks_at_tier_price_against_priced_frontier(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "codex"]\n')
        cfg = load_config(self.repo)
        cat = load_catalogue()
        unpriced, priced = cat["gpt-6.3-astra"], cat["opus"]
        exclude = set(cat) - {unpriced.key, priced.key}
        self.assertEqual((route._ref_price(unpriced), route._ref_price(priced)), (20.0, 16.0))
        fresh = route.recommend(self.repo, cfg, "large", exclude=exclude)
        by_key = {c["model"]: c for c in fresh.candidates}
        self.assertTrue(by_key[unpriced.key]["eligible"])
        self.assertEqual((fresh.model, fresh.exploratory), (priced.key, True))
        self.assertIn("$16.00/1M ref", fresh.reason)
        for m in (unpriced, priced):
            eff = route.automatic_effort(m.default_effort)
            for i in range(3):
                self._log_attempt(f"{m.key}-{i}", executor=m.executor, model=m.key, effort=eff, cls="large",
                                  tokens={"input": 1_000_000})
        rec = route.recommend(self.repo, cfg, "large", exclude=exclude)
        by_key = {c["model"]: c for c in rec.candidates}
        self.assertEqual((by_key[unpriced.key]["trials"], by_key[unpriced.key]["eligible"]), (3, True))
        self.assertIsNone(by_key[unpriced.key]["effective_cost_per_landed"])
        self.assertEqual(by_key[priced.key]["effective_cost_per_landed"], 4.0)
        self.assertEqual((rec.model, rec.exploratory), (priced.key, False))
        self.assertIn("cheapest capable ($4.0000/landed", rec.reason)

    def test_medium_explores_untried_provider_when_every_measured_model_is_demoted(self):
        for untried, slot_only in (("qwen4-max", False), ("qwen3.8-max", True)):
            with self.subTest(untried=untried):
                self.setUp()
                disabled = sorted({"haiku", "opus", "qwen4-max", "qwen3.8-max", "qwen3.8-flash"} - {untried})
                self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                                f'[models]\ndisabled = {json.dumps(disabled)}\n')
                cfg = load_config(self.repo)
                for i, outcome in enumerate(("landed", "rework", "rework", "rework", "rework")):
                    self._log_attempt(f"s-{i}", model="sonnet", cls="medium", outcome=outcome)
                    if i < 3: continue
                    rec = route.recommend(self.repo, cfg, "medium")
                    by_key = {c["model"]: c for c in rec.candidates}
                    self.assertTrue(by_key["sonnet"]["demoted"])
                    self.assertIsNotNone(by_key["sonnet"]["effective_cost_per_landed"])
                    explore = not slot_only or (i + 1) % route.EXPLORE_EVERY == 0
                    self.assertEqual((rec.model, rec.exploratory), (untried, True) if explore else ("sonnet", False))
                    self.assertEqual(by_key[untried]["trials"], 0)

    def test_wilson_three_of_three(self):
        lo, hi = route.wilson95(3, 3)
        self.assertTrue(0.43 <= lo <= 0.44, lo)
        self.assertEqual(hi, 1.0)
        self.assertEqual(route.wilson95(0, 0), [0.0, 1.0])

    def test_first_pass_three_of_three_and_missing_cause(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        for i in range(3):
            self._log_attempt(f"a{i}", model="haiku")
        row = self._fp_row()
        fp = row["first_pass"]
        self.assertEqual((fp["successes"], fp["trials"], fp["rate_raw"]), (3, 3, 1.0))
        self.assertAlmostEqual(fp["rate_smoothed"], 0.8)
        self.assertTrue(0.43 <= fp["wilson95"][0] <= 0.44)
        self.assertEqual(row["first_pass_excl_package"], fp)
        self.assertEqual(row["demotion"], {"demoted": False, "trigger": None, "window_trials": 3,
                                           "min_trials": 3, "threshold": 0.5})

    def test_first_pass_every_failure_package(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        for i in range(3):
            self._log_cause(f"p{i}", "package", model="haiku", outcome="rework")
        row = self._fp_row()
        self.assertEqual((row["first_pass"]["successes"], row["first_pass"]["trials"]), (0, 3))
        ex = row["first_pass_excl_package"]
        self.assertEqual((ex["successes"], ex["trials"], ex["rate_raw"]), (0, 0, None))
        self.assertAlmostEqual(ex["rate_smoothed"], 0.5)
        self.assertIsNone(row["demotion"]["trigger"])
        self.assertFalse(row["demotion"]["demoted"])
        self.assertEqual(row["demotion"]["window_trials"], 0)
        self.assertEqual(row["first_pass_rate"], 0.5)

    def test_first_pass_retry_counts_once_and_reviews_excluded(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        self._log_cause("r1", "model", model="haiku", outcome="rework", attempt=1, item="AP-9")
        self._log_attempt("r1b", model="haiku", attempt=2, item="AP-9")
        state.append_log(self.repo, {"event": "outcome", "run_id": "r1b", "ts": time.time()})
        self._log_attempt("ok", model="haiku")
        append_run(self.repo, {"run_id": "rev", "item_id": "AP-1-review", "executor": "claude", "model": "haiku",
                               "effort": "medium", "cls": "medium", "task_class": "medium", "outcome": "landed",
                               "wall_s": 1.0, "attempt": 1})
        fp = self._fp_row()["first_pass"]
        self.assertEqual((fp["successes"], fp["trials"]), (1, 2))

    def test_recommend_unchanged_for_fixed_ledger(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n[models]\ndisabled = ["opus", "sonnet"]\n')
        cfg = load_config(self.repo)
        for i in range(3):
            self._log_attempt(f"h-fail-{i}", model="haiku", cls="small", outcome="rework")
        for i in range(5):
            self._log_attempt(f"s-ok-{i}", model="sonnet", cls="small", outcome="landed")
        with mock.patch.object(route.QuotaBook, "refresh_usage"):
            rec = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual((rec.model, rec.effort, rec.exploratory), ("haiku", "medium", False))
        # Digest of the full Recommendation (all candidates), including agy Claude routes.
        digest = hashlib.sha256(json.dumps(rec.to_dict(), sort_keys=True).encode()).hexdigest()
        self.assertEqual(digest, "5b2fb8a0bc3cc9f79b7e2829d3287976a3f06f176b211191b38610d197ee5b0d")

    def test_recommend_flags_orchestrator_account_and_appends_quota_suffix(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n[roles]\norchestrator = "claude"\n')
        cfg = load_config(self.repo)
        now = 1_000_000.0
        QuotaBook(self.repo, cfg.quota).record_utilization("claude", {"5h": 0.46}, now=now)
        suffix = "; shares the orchestrator's quota (46% used, reserve at 80%, sampled 1m00s ago)"
        with mock.patch("agent_pipeline.selection.route.time.time", return_value=now + 60):
            rec = route.recommend(self.repo, cfg, task_class="medium")
            data = json.loads(self._cli("models", "recommend", "--class", "medium", "--json"))
        self.assertEqual(rec.model, "sonnet")
        self.assertTrue(rec.reason.endswith(suffix), rec.reason)
        self.assertTrue(next(c for c in rec.candidates if c["model"] == "sonnet")["orchestrator_account"])
        self.assertTrue(data["reason"].endswith(suffix), data["reason"])

    def test_recommend_driver_suffix_without_reading_says_usage_unavailable(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n[roles]\norchestrator = "claude"\n')
        cfg = load_config(self.repo)
        with mock.patch.object(route.QuotaBook, "refresh_usage"):
            rec = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec.model, "sonnet")
        self.assertTrue(rec.reason.endswith("; shares the orchestrator's quota (usage unavailable, reserve at 80%)"),
                        rec.reason)
        self.assertNotIn("0% used", rec.reason)
        self.assertNotIn("sampled", rec.reason)

    def test_recommend_driver_suffix_pairs_usage_with_its_own_reading(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n[roles]\norchestrator = "claude"\n')
        cfg = load_config(self.repo)
        now = 1_000_000.0
        book = QuotaBook(self.repo, cfg.quota)
        book.record_utilization("claude", {"5h": 0.71}, now=now - 600)
        book.record_utilization("claude", {"weekly": 0.12}, now=now - 30)
        suffix = "; shares the orchestrator's quota (71% used, reserve at 80%, sampled 10m00s ago)"
        with mock.patch("agent_pipeline.selection.route.time.time", return_value=now), \
                mock.patch.object(route.QuotaBook, "refresh_usage"):
            rec = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual(rec.model, "sonnet")
        self.assertTrue(rec.reason.endswith(suffix), rec.reason)

    def test_recommend_without_orchestrator_has_no_driver_flag(self):
        self._write_cfg('[accounts]\nenabled = ["claude"]\n')
        cfg = load_config(self.repo)
        rec = route.recommend(self.repo, cfg, task_class="medium")
        self.assertNotIn("shares the orchestrator's quota", rec.reason)
        self.assertFalse(any(c.get("orchestrator_account") for c in rec.candidates))


# --- AP-951: demotion floor replay over the frozen AP-1.8 route fixture -------------------------
_FIXTURE = Path(__file__).parent / "fixtures" / "ap18" / "routes.json"
_FIXTURE_NOW = 1796293404  # source_window_end_utc, truncated to the second (fixture timestamps are second-precision)
_DAY = 86400
_FLOORS = (3, 9, 12)


def _fixture_runs() -> list[dict]:
    data = json.loads(_FIXTURE.read_text())
    runs = []
    for row in data["rows"]:
        r = dict(zip(data["schema"], row))
        out = r["outcome"]
        runs.append({"model": r["model"], "cls": r["class"], "task_class": r["class"], "effort": r["effort"],
                     "attempt": r["attempt"], "outcome": out, "cause": r["cause"], "no_diff": r["no_diff"],
                     "landed": out in ("landed", "rework-landed"), "rework": out in ("rework", "rejected", "rework-landed"),
                     "item": "x-review" if r["review"] else None, "last_ts": r["last_ts"]})
    return runs


def _replay(floor: int) -> dict:
    """Fold the fixture into per-(model, class) buckets and ask `_demotion_status` for each.

    `final` is the set demoted at the end of the window; `events` the buckets demoted after any of
    their own trials; `missed` the buckets with >= 12 eligible first-pass failures that are not in `final`.
    """
    trials = sorted(((route._run_ts(r), i, r) for i, r in enumerate(_fixture_runs()) if route._is_trial(r)),
                    key=lambda x: x[:2])
    seq: dict[str, list] = {}
    buckets: dict[tuple[str, str], list] = {}
    for ts, i, r in trials:
        key = (r["model"], r["task_class"])
        if r.get("cause") in route.NON_MODEL_CAUSES:
            continue
        seq.setdefault(r["task_class"], []).append(((ts, i), (r["task_class"], r["model"], "")))
        buckets.setdefault(key, []).append(((ts, i), r))
    final, events, persistent = set(), set(), set()
    for key, keyed in buckets.items():
        bk = (key[1], key[0], "")
        for n in range(1, len(keyed) + 1):
            at = keyed[n - 1][0]
            prefix = [(o, b) for o, b in seq[key[1]] if o <= at]
            if route._demotion_status([r for _, r in keyed[:n]], bk, prefix, at[0] - 30 * _DAY, floor=floor)[0]:
                events.add(key)
        if route._demotion_status([r for _, r in keyed], bk, seq[key[1]], _FIXTURE_NOW - 30 * _DAY, floor=floor)[0]:
            final.add(key)
        if sum(1 for _, r in keyed if not (r["landed"] and not r["rework"] and r["attempt"] <= 1)) >= 12:
            persistent.add(key)
    return {"final": final, "events": events, "missed": persistent - final}


def _bucket(n: int, *, landed: bool = False) -> list[dict]:
    return [{"landed": landed, "rework": not landed, "attempt": 1, "last_ts": 1000.0 + i} for i in range(n)]


class DemotionFloorTests(HermeticTestCase):
    BK = ("small", "m", "")

    def _status(self, items, others=0, **kw):
        seq = [((r["last_ts"], i), self.BK) for i, r in enumerate(items)]
        seq += [((2000.0 + i, 1000 + i), ("small", "other", "")) for i in range(others)]
        return route._demotion_status(items, self.BK, seq, 0.0, **kw)

    def test_default_floor_is_min_trials(self):
        self.assertEqual(route._demotion_status.__kwdefaults__["floor"], route.MIN_TRIALS)
        self.assertIsNone(self._status(_bucket(2))[0])
        self.assertEqual(self._status(_bucket(3))[0]["min_trials"], route.MIN_TRIALS)

    def test_boundary_five_eight_nine_failing_trials(self):
        for n, at9 in ((5, False), (8, False), (9, True)):
            with self.subTest(n=n):
                self.assertEqual(self._status(_bucket(n), floor=9)[0] is not None, at9)
                self.assertIsNotNone(self._status(_bucket(n), floor=3)[0])
        self.assertEqual(self._status(_bucket(9), floor=9)[0]["min_trials"], 9)

    def test_no_diff_trigger_also_waits_for_the_floor(self):
        def items(n):
            return [{"landed": True, "rework": False, "attempt": 1, "no_diff": i < n // 2 + 1, "last_ts": 1000.0 + i}
                    for i in range(n)]
        self.assertIsNone(self._status(items(8), floor=9)[0])
        ev = self._status(items(9), floor=9)[0]
        self.assertGreaterEqual(ev["no_diff_rate"], route.DEMOTION_THRESHOLD)

    def test_cooldown_and_clearing_unchanged_at_both_floors(self):
        cd = route.DEMOTION_COOLDOWN_RUNS
        for floor in (3, 9):
            with self.subTest(floor=floor):
                self.assertIsNotNone(self._status(_bucket(floor), others=cd - 1, floor=floor)[0])
                self.assertEqual(self._status(_bucket(floor), others=cd, floor=floor), (None, True))
                retest = _bucket(floor) + [{"landed": False, "rework": True, "attempt": 1, "last_ts": 1500.0}]
                seq = [((r["last_ts"], i), self.BK) for i, r in enumerate(retest[:-1])]
                seq += [((2000.0 + i, 1000 + i), ("small", "other", "")) for i in range(cd)]
                seq += [((3000.0, 2000), self.BK)]
                # Retest after the cooldown fails: demoted again.
                self.assertIsNotNone(route._demotion_status(retest, self.BK, seq, 0.0, floor=floor)[0])
                # Retest lands: cleared.
                retest[-1] = {"landed": True, "rework": False, "attempt": 1, "last_ts": 1500.0}
                self.assertEqual(route._demotion_status(retest, self.BK, seq, 0.0, floor=floor), (None, False))

    def test_fold_stats_reports_floor_in_force_and_window_trials(self):
        runs = {f"r{i}": {**r, "run_id": f"r{i}"} for i, r in enumerate(_fixture_runs())}
        base, _, _ = route._fold_stats(runs, {}, now=_FIXTURE_NOW)
        wide, _, _ = route._fold_stats(runs, {}, now=_FIXTURE_NOW, floor=9)
        self.assertTrue(base)
        for key, row in base.items():
            self.assertEqual(row["demotion"]["min_trials"], route.MIN_TRIALS)
            self.assertEqual(wide[key]["demotion"]["min_trials"], 9)
            self.assertEqual(row["demotion"]["window_trials"], wide[key]["demotion"]["window_trials"])
            self.assertEqual(row["trials"], wide[key]["trials"])
        # Exploration eligibility depends on trials and MIN_TRIALS alone, so it is identical at both floors.
        self.assertEqual({k for k, v in base.items() if v["trials"] >= route.MIN_TRIALS},
                         {k for k, v in wide.items() if v["trials"] >= route.MIN_TRIALS})

    def test_candidate_rule_excludes_package_reworks(self):
        pkg = [{"landed": False, "rework": True, "attempt": 1, "cause": "package", "last_ts": 900.0 + i} for i in range(4)]
        items = _bucket(5) + pkg
        self.assertIsNone(self._status(items, floor=9)[0])
        self.assertEqual(self._status(items, floor=5)[0]["trials"], 5)
        nulls = [{**r, "cause": None} for r in _bucket(9)]  # a null cause is eligible
        self.assertIsNotNone(self._status(nulls, floor=9)[0])

    def test_replay_floors(self):
        self.assertEqual(len(_fixture_runs()), 314)
        # Compare all three floors on the same capability trials and cooldown history.
        res = {f: _replay(f) for f in _FLOORS}
        base = res[3]["final"]
        table = {f: (len(r["final"]), len(r["final"] ^ base), len(r["events"]), len(r["missed"])) for f, r in res.items()}
        # (demoted buckets, differs from floor 3, demotion events, missed persistent failures)
        self.assertEqual(table, {3: (11, 0, 19, 1), 9: (5, 6, 8, 1), 12: (5, 6, 6, 1)}, table)
        self.assertLessEqual(res[9]["final"], base)
        self.assertLessEqual(res[12]["final"], res[9]["final"])
        for f in _FLOORS:
            self.assertLessEqual(res[f]["final"], res[f]["events"])
            self.assertEqual(res[f]["missed"], {("m1", "standard")})  # cooldown expired
        # Candidate decision: rejected, a floor-9 bucket has a missed persistent failure.
        self.assertTrue(res[9]["missed"])

    def test_replay_exploration_pool_identical_across_floors(self):
        runs = [r for r in _fixture_runs() if route._is_trial(r)]
        counts: dict = {}
        for r in runs:
            counts[(r["model"], r["task_class"])] = counts.get((r["model"], r["task_class"]), 0) + 1
        pools = {f: {k for k, n in counts.items() if n >= route.MIN_TRIALS} for f in _FLOORS}
        self.assertEqual(pools[3], pools[9])
        self.assertEqual(pools[3], pools[12])
