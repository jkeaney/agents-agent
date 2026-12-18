import io
import json
import os
import subprocess
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from agent_pipeline import state, usage
from agent_pipeline.cli import main
from agent_pipeline.config import load_config
from agent_pipeline.quota import USAGE_PROBE_INTERVAL_S, QuotaBook
from agent_pipeline.scoring.log import append_run
from agent_pipeline.selection import route
from tests.helpers import HermeticTestCase, MINIMAL_TOML, copy_repo


class UsageRoutingTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / '.agent-pipeline.toml').write_text(
            MINIMAL_TOML + '[accounts]\nenabled = ["claude", "agy", "qwen"]\n'
        )
        usage.load_builtin()
        for registry in (usage._readers, usage._windows, usage._shares, usage._stream_snapshots):
            self.enterContext(mock.patch.dict(registry, clear=True))
        self.cfg = load_config(self.repo)
        self.book = QuotaBook(self.repo, self.cfg.quota, readonly=True)

    def register_reader(self, kind, reader):
        usage.register(kind, reader, windows=['5h'])
        self.enterContext(mock.patch.dict(os.environ, {f'AP_{kind.upper()}_USAGE_PROBE': 'on'}))

    def recommend_at(self, now):
        with mock.patch.object(route.time, 'time', return_value=now):
            return {c['model']: c for c in route.recommend(self.repo, self.cfg).candidates}

    def test_recommend_refreshes_each_account_at_most_once_per_interval(self):
        reader = mock.Mock(return_value=[usage.Reading('5h', 0.5, 5000.0, 'fake', False)])
        self.register_reader('claude', reader)
        (self.repo / '.agent-pipeline.toml').write_text(
            MINIMAL_TOML + '[accounts]\nenabled = ["claude", "claude-kimi", "qwen"]\n'
            '[profiles.kimi]\nbase_url = "https://example.test"\nkey_env = "TEST_KIMI_KEY"\n'
            'key_as = "ANTHROPIC_API_KEY"\nmodel = "k3.1-pro"\nreader = "claude"\n'
        )
        self.enterContext(mock.patch.dict(os.environ, {'TEST_KIMI_KEY': 'fake-key'}))
        self.cfg = load_config(self.repo)
        self.assertEqual(USAGE_PROBE_INTERVAL_S, 600)

        self.recommend_at(1000.0)
        candidates = self.recommend_at(1000.0 + USAGE_PROBE_INTERVAL_S - 1)
        self.assertCountEqual([call.args[0] for call in reader.call_args_list], ['claude', 'claude-kimi'])
        self.assertTrue(candidates['qwen4-max']['eligible'])  # no registered reader

        self.recommend_at(1000.0 + USAGE_PROBE_INTERVAL_S)
        self.assertCountEqual([call.args[0] for call in reader.call_args_list], ['claude', 'claude-kimi'] * 2)

    def test_failed_reads_preserve_the_last_reading_and_status(self):
        reader = mock.Mock(side_effect=[
            [usage.Reading('5h', 0.9, 5000.0, 'fake', False)],
            None, ValueError('reader failed'), subprocess.TimeoutExpired('fake', 5),
        ])
        self.register_reader('claude', reader)
        self.recommend_at(1000.0)
        expected = {'5h': {'value': 0.9, 'ts': 1000.0, 'resets_at': 5000.0}}
        self.assertEqual(self.book.utilization_status('claude', 1000.0), expected)

        for attempt in range(1, 4):
            now = 1000.0 + attempt * USAGE_PROBE_INTERVAL_S
            with self.subTest(attempt=attempt):
                self.assertTrue(self.recommend_at(now)['sonnet']['eligible'])
                self.assertEqual(reader.call_count, attempt + 1)
                self.assertEqual(self.book.utilization_status('claude', now), expected)
                self.assertEqual(self.book.status('claude', now), 'near')

    def test_full_window_pauses_models_until_reset_inside_probe_interval(self):
        reader = mock.Mock(return_value=[usage.Reading('5h', 1.0, 1100.0, 'fake', False)])
        self.register_reader('claude', reader)

        self.assertEqual(self.recommend_at(1000.0)['sonnet']['reason'], 'quota paused')
        self.assertEqual(self.book.window_status('claude', 1099.0)[0]['state'], 'paused')
        self.assertEqual(self.recommend_at(1099.0)['opus']['reason'], 'quota paused')
        self.assertTrue(self.recommend_at(1100.0)['sonnet']['eligible'])
        self.assertEqual(self.book.status('claude', 1100.0), 'open')
        reader.assert_called_once()

    def test_probe_off_does_not_call_the_reader(self):
        reader = mock.Mock(return_value=[usage.Reading('5h', 1.0, 5000.0, 'fake', False)])
        usage.register('claude', reader, windows=['5h'])
        with mock.patch.dict(os.environ, {'AP_CLAUDE_USAGE_PROBE': 'off'}):
            self.assertTrue(self.recommend_at(1000.0)['sonnet']['eligible'])
        reader.assert_not_called()

    def test_first_refresh_preserves_legacy_quota_entries(self):
        self.register_reader('claude', lambda account, *, context: [
            usage.Reading('5h', 0.5, 5000.0, 'fake', False),
        ])
        legacy_path = state.state_dir(self.repo) / 'quota.json'
        legacy_path.write_text(json.dumps({'qwen': {'backoff_until': 2000.0}}))

        candidates = self.recommend_at(1000.0)
        self.assertEqual(candidates['qwen4-max']['reason'], 'quota backoff')
        self.assertEqual(self.book.utilization('claude', 1000.0), {'5h': 0.5})

    def test_diagnostics_skip_readers_and_recommend_json_keeps_its_shape(self):
        reader = mock.Mock(return_value=[usage.Reading('5h', 0.5, 5000.0, 'fake', False)])
        self.register_reader('claude', reader)
        args = ['--repo', str(self.repo)]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(args + ['status', '--json']), 0)
            self.assertEqual(main(args + ['doctor', '--quick', '--json']), 0)
        reader.assert_not_called()

        with redirect_stdout(io.StringIO()) as out, mock.patch.object(route.time, 'time', return_value=1000.0):
            self.assertEqual(main(args + ['models', 'recommend', '--json']), 0)
        self.assertEqual(set(json.loads(out.getvalue())), {'model', 'effort', 'reason', 'exploratory', 'eligible_count'})
        reader.assert_called_once()

    # --- helpers for the near-ranking and reserve tests ------------------------

    def _write_cfg(self, extra: str) -> None:
        (self.repo / '.agent-pipeline.toml').write_text(MINIMAL_TOML + extra)
        self.cfg = load_config(self.repo)

    def _log_attempt(self, rid: str, *, executor="claude", model="sonnet", effort="medium",
                     cls="medium", outcome="landed"):
        append_run(self.repo, {
            "run_id": rid, "item_id": rid, "executor": executor, "model": model,
            "effort": effort, "cls": cls, "task_class": cls, "outcome": outcome,
            "wall_s": 10.0, "attempt": 1,
            "tokens": {"input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 0},
            "diff_lines": 5, "no_diff": False,
        })

    def recommend_full_at(self, now, **kwargs):
        with mock.patch.object(route.time, 'time', return_value=now):
            return route.recommend(self.repo, self.cfg, **kwargs)

    def _near_qwen_reader(self):
        reader = mock.Mock(return_value=[usage.Reading('5h', 0.9, 5000.0, 'fake', False)])
        self.register_reader('qwen', reader)
        return reader

    # --- a near account ranks last in every sort --------------------------------

    def test_near_account_sorts_last_in_fall_through(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n')
        # Cold medium: qwen3.8-max (flat tier) normally beats sonnet (plan tier).
        rec = self.recommend_full_at(1000.0, task_class="medium")
        self.assertEqual(rec.model, "qwen3.8-max")
        self.assertNotIn("near its limit", rec.reason)

        self._near_qwen_reader()
        rec_near = self.recommend_full_at(2000.0, task_class="medium")
        self.assertEqual(rec_near.model, "sonnet")

    def test_unpriced_model_cannot_win_measured_usd_comparison(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n')
        for i in range(3):
            self._log_attempt(f"s{i}", model="sonnet", cls="medium")
            self._log_attempt(f"q{i}", executor="qwen", model="qwen3.8-max", effort="default", cls="medium")
        rec = self.recommend_full_at(1000.0, task_class="medium")
        self.assertEqual(rec.model, "sonnet")
        self.assertFalse(rec.exploratory)
        self.assertIn("/landed", rec.reason)

    def test_near_account_sorts_last_in_measured_comparison(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "agy"]\n')
        for i in range(3):
            self._log_attempt(f"s{i}", model="sonnet", cls="small")
            self._log_attempt(f"g{i}", executor="agy", model="gemini-4-hydrogen", cls="small")

        rec = self.recommend_full_at(1000.0, task_class="small")
        self.assertEqual(rec.model, "gemini-4-hydrogen")
        self.assertFalse(rec.exploratory)
        self.assertIn("/landed", rec.reason)

        self.register_reader("agy", lambda *a, **kw: [usage.Reading("5h", 0.9, 5000.0, "fake", False)])
        rec_near = self.recommend_full_at(2000.0, task_class="small")
        self.assertTrue(next(c["eligible"] for c in rec_near.candidates if c["model"] == rec.model))
        self.assertEqual(rec_near.model, "sonnet")
        self.assertFalse(rec_near.exploratory)
        self.assertIn("/landed", rec_near.reason)

    def test_near_account_sorts_last_in_cheaper_exploration(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n')
        for i in range(4):  # 4 trials in small -> 4 % EXPLORE_EVERY == 0 -> explore cheaper
            self._log_attempt(f"s{i}", model="sonnet", cls="small")
        rec = self.recommend_full_at(1000.0, task_class="small")
        self.assertEqual(rec.model, "qwen3.8-flash")  # lower purpose-tier estimate than qwen3.8-max
        self.assertTrue(rec.exploratory)

        self._near_qwen_reader()
        rec_near = self.recommend_full_at(2000.0, task_class="small")
        self.assertEqual(rec_near.model, "haiku")
        self.assertTrue(rec_near.exploratory)

    def test_measured_medium_keeps_winner_with_untried_providers(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen", "agy"]\n'
                        '[models]\ndisabled = ["sonnet", "qwen3.8-max", "agy-claude-opus", "agy-claude-sonnet"]\n')
        for i in range(4):
            self._log_attempt(f"o{i}", model="opus", cls="medium")
        rec = self.recommend_full_at(1000.0, task_class="medium")
        self.assertEqual(rec.model, "opus")
        self.assertFalse(rec.exploratory)
        self.assertIn("/landed", rec.reason)

    def test_near_account_sorts_last_in_untried_provider_exploration(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "codex", "agy"]\n')
        # Neither untried model is cheaper than haiku, so this reaches provider exploration.
        catalogue = route.load_catalogue()
        models = {key: catalogue[key] for key in ("haiku", "gpt-6-luna", "gemini-4-hydrogen")}
        self.enterContext(mock.patch.object(route, "load_catalogue", return_value=models))
        for i in range(4):
            self._log_attempt(f"h{i}", model="haiku", cls="small")

        rec = self.recommend_full_at(1000.0, task_class="small")
        self.assertEqual(rec.model, "gpt-6-luna")
        self.assertTrue(rec.exploratory)
        self.assertIn("exploring untried provider", rec.reason)

        self.register_reader("codex", lambda *a, **kw: [usage.Reading("5h", 0.9, 5000.0, "fake", False)])
        rec_near = self.recommend_full_at(2000.0, task_class="small")
        self.assertTrue(next(c["eligible"] for c in rec_near.candidates if c["model"] == rec.model))
        self.assertEqual(rec_near.model, "gemini-4-hydrogen")
        self.assertTrue(rec_near.exploratory)
        self.assertIn("exploring untried provider", rec_near.reason)

    def test_near_account_sorts_last_in_retest(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n')
        for i in range(3):
            self._log_attempt(f"h{i}", model="haiku", cls="small", outcome="rework")
            self._log_attempt(f"qf{i}", executor="qwen", model="qwen3.8-flash", effort="default",
                              cls="small", outcome="rework")
        for i in range(20):  # cooldown: 20 further small runs -> both demoted models retest
            self._log_attempt(f"s{i}", model="sonnet", cls="small")
        rec = self.recommend_full_at(1000.0, task_class="small")
        self.assertEqual(rec.model, "qwen3.8-flash")  # retest, flat tier beats haiku's plan tier
        self.assertIn("retesting demoted model", rec.reason)

        self._near_qwen_reader()
        rec_near = self.recommend_full_at(2000.0, task_class="small")
        self.assertEqual(rec_near.model, "haiku")
        self.assertIn("retesting demoted model", rec_near.reason)

    def test_all_accounts_near_keeps_pick_and_reason_says_near(self):
        self._write_cfg('[accounts]\nenabled = ["qwen"]\n')
        self._near_qwen_reader()
        rec = self.recommend_full_at(1000.0, task_class="medium")
        self.assertEqual(rec.model, "qwen3.8-max")
        self.assertIn("; provider near its limit", rec.reason)

    # --- reserve_for_orchestrator ------------------------------------------------

    def test_reserve_for_orchestrator_withholds_at_or_above_reserve_at(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                        '[quota.claude]\nreserve_for_orchestrator = true\n')
        reader = mock.Mock(return_value=[usage.Reading('5h', 0.82, 5000.0, 'fake', False)])
        self.register_reader('claude', reader)
        rec = self.recommend_full_at(1000.0, task_class="medium")
        by_key = {c['model']: c for c in rec.candidates}
        self.assertFalse(by_key['sonnet']['eligible'])
        self.assertEqual(by_key['sonnet']['reason'],
                         'reserved for orchestrator (82% used, reserve at 80%)')
        self.assertEqual(rec.model, 'qwen3.8-max')

        # A custom reserve_at is honoured and named.
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                        '[quota.claude]\nreserve_for_orchestrator = true\nreserve_at = 0.5\n')
        reader.return_value = [usage.Reading('5h', 0.6, 9000.0, 'fake', False)]
        rec2 = self.recommend_full_at(2000.0, task_class="medium")
        by_key2 = {c['model']: c for c in rec2.candidates}
        self.assertEqual(by_key2['sonnet']['reason'],
                         'reserved for orchestrator (60% used, reserve at 50%)')

    def test_reserve_not_applied_below_threshold_or_without_flag(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                        '[quota.claude]\nreserve_for_orchestrator = true\n')
        reader = mock.Mock(return_value=[usage.Reading('5h', 0.5, 5000.0, 'fake', False)])
        self.register_reader('claude', reader)
        self.recommend_full_at(1000.0, task_class="medium")
        self.assertEqual(self.book.status('claude', 1000.0), 'open')
        by_key = self.recommend_at(1000.0)
        self.assertTrue(by_key['sonnet']['eligible'])

        # Flag off (default): a high reading demotes but never withholds.
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n')
        reader.return_value = [usage.Reading('5h', 0.9, 9000.0, 'fake', False)]
        by_key2 = self.recommend_at(2000.0)
        self.assertTrue(by_key2['sonnet']['eligible'])
        self.assertEqual(self.book.status('claude', 2000.0), 'near')

    def test_reserve_without_measured_usage_does_not_withhold(self):
        self._write_cfg('[accounts]\nenabled = ["claude", "qwen"]\n'
                        '[quota.claude]\nreserve_for_orchestrator = true\n')
        by_key = self.recommend_at(1000.0)
        self.assertTrue(by_key['sonnet']['eligible'])
        self.assertEqual(self.book.utilization('claude', 1000.0), {})
