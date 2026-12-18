import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from agent_pipeline import executors, state, supervisor, usage
from agent_pipeline.cli import main
from agent_pipeline.commands import doctor
from agent_pipeline.config import load_config
from agent_pipeline.quota import USAGE_PROBE_INTERVAL_S, QuotaBook
from agent_pipeline.scoring.usage import window_share, window_snapshot
from agent_pipeline.selection import route
from tests.helpers import HermeticTestCase, MINIMAL_TOML, copy_repo


class UsageRoutingLastTests(HermeticTestCase):
    now = 1000.0
    reset = 5000.0

    def setUp(self):
        super().setUp()
        self.repo = copy_repo(self.state_home.parent)
        usage.load_builtin()
        for registry in (usage._readers, usage._windows, usage._shares, usage._stream_snapshots):
            self.enterContext(mock.patch.dict(registry, clear=True))
        self.configure()

    def configure(self, extra=''):
        (self.repo / '.agent-pipeline.toml').write_text(
            MINIMAL_TOML + '[accounts]\nenabled = ["claude", "agy", "qwen"]\n' + extra
        )
        self.cfg = load_config(self.repo)
        self.book = QuotaBook(self.repo, self.cfg.quota)

    def reader(self, account, used, window='5h'):
        reader = mock.Mock(return_value=[usage.Reading(window, used, self.reset, 'fake', True)])
        usage.register(account, reader, windows=[window])
        self.enterContext(mock.patch.dict(os.environ, {f'AP_{account.upper()}_USAGE_PROBE': 'on'}))
        return reader

    def cli(self, *args):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = main(['--repo', str(self.repo), *args])
        return code, out.getvalue(), err.getvalue()

    def test_snapshots_reuse_fresh_routing_reading_with_or_without_book(self):
        reader = self.reader('claude', 0.65)
        with mock.patch.object(route.time, 'time', return_value=self.now):
            route.recommend(self.repo, self.cfg)
        reader.assert_called_once()
        reader.reset_mock()
        reader.return_value = [usage.Reading('5h', 0.2, None, 'different', False)]
        expected = {'ts': self.now, 'source': 'fake', 'estimate': True,
                    'windows': {'5h': 0.65}, 'resets': {'5h': self.reset}}

        for book in (None, self.book):
            with self.subTest(book=book):
                self.assertEqual(window_snapshot('claude', 'claude', book=book,
                                                 now=self.now + USAGE_PROBE_INTERVAL_S - 1), expected)
                reader.assert_not_called()

        expired = window_snapshot('claude', 'claude', book=self.book,
                                  now=self.now + USAGE_PROBE_INTERVAL_S)
        self.assertEqual(expired['windows'], {'5h': 0.2})
        reader.assert_called_once()

    def test_snapshot_without_cached_reading_calls_reader_once(self):
        reader = self.reader('claude', 0.4)
        snap = window_snapshot('claude', 'claude', book=self.book, now=self.now)
        self.assertEqual(snap['windows'], {'5h': 0.4})
        reader.assert_called_once()

    def test_snapshot_reader_failure_returns_none(self):
        reader = self.reader('claude', 0.4)
        reader.side_effect = OSError('usage unavailable')
        self.assertIsNone(window_snapshot('claude', 'claude', book=self.book, now=self.now))
        reader.assert_called_once()

    def test_reused_cached_snapshot_is_unmeasured_but_distinct_readings_have_delta(self):
        self.reader('claude', 0.4)
        self.book.refresh_usage(self.now, accounts={'claude'}, cfg=self.cfg)
        start = window_snapshot('claude', 'claude', book=self.book, now=self.now + 1)
        end = window_snapshot('claude', 'claude', book=self.book, now=self.now + 2)
        self.assertEqual(window_share(start, end, 0)['5h'], 'unmeasured')
        distinct = {**end, 'ts': self.now + 3, 'windows': {'5h': 0.55}}
        self.assertEqual(window_share(start, distinct, 0)['5h'], 0.15)

    def test_stream_snapshot_wins_over_cached_reading(self):
        from agent_pipeline.usage.claude import _snap_claude
        reader = self.reader('claude', 0.4)
        self.book.refresh_usage(self.now, accounts={'claude'}, cfg=self.cfg)
        reader.reset_mock()
        usage._stream_snapshots['claude'] = _snap_claude
        line = json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'unifiedWindows': {
            'five_hour': {'utilization': 0.55}}}})
        snap = window_snapshot('claude', 'claude', lines=[line], book=self.book, now=self.now + 1)
        self.assertEqual(snap['windows'], {'5h': 0.55})
        self.assertEqual(snap['source'], 'rate_limit_event')
        reader.assert_not_called()

    def test_cached_snapshot_marks_any_estimated_window(self):
        cached = {'5h': {'ts': self.now - 1, 'value': 0.4, 'source': 'fake', 'estimate': True},
                  'weekly': {'ts': self.now, 'value': 0.5, 'source': 'fake', 'estimate': False}}
        with mock.patch.object(QuotaBook, 'cached_utilization', return_value=cached):
            snap = window_snapshot('claude', 'claude', now=self.now)
        self.assertTrue(snap['estimate'])

    def test_status_and_quick_doctor_do_not_call_an_enabled_reader(self):
        reader = self.reader('claude', 0.5)
        for args in (('status',), ('doctor', '--quick')):
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args)[0], 0)
                reader.assert_not_called()

    def test_no_route_explains_accounts_on_one_line(self):
        self.configure('[quota.qwen]\nreserve_for_orchestrator = true\n'
                       '[models]\ndisabled = ["gemini-4-argon", "gemini-4-carbon", "gemini-4-neon", '
                       '"gemini-4-hydrogen", "gemini-3.8-flash", "agy-claude-opus", "agy-claude-sonnet"]\n')
        self.reader('claude', 1.0)
        self.reader('qwen', 0.9, 'weekly')
        self.book.record_utilization('agy', {'5h': 0.9}, self.now)
        with mock.patch.object(route.time, 'time', return_value=self.now):
            rec = route.recommend(self.repo, self.cfg)
        self.assertEqual(rec.model, '')
        self.assertEqual(len(rec.reason.splitlines()), 1)
        self.assertIn('claude: paused, resets in 1h', rec.reason)
        self.assertIn('qwen: held in reserve for the orchestrator', rec.reason)
        self.assertIn('agy: disabled, near limit', rec.reason)

    def test_run_without_model_exits_with_the_routing_reason(self):
        self.reader('claude', 1.0)
        self.reader('qwen', 1.0)
        self.reader('agy', 1.0)
        with mock.patch.object(route.time, 'time', return_value=self.now), \
                mock.patch.object(supervisor, 'spawn') as spawn:
            reason = route.recommend(self.repo, self.cfg).reason
            code, out, err = self.cli('run', 'Fix the test')
        self.assertEqual(code, 2)
        self.assertEqual(out, '')
        self.assertEqual(err, f'aa: {reason}\n')
        spawn.assert_not_called()

    def test_models_recommend_renders_reserved_window_as_headroom(self):
        self.configure('[quota.claude]\nreserve_for_orchestrator = true\n')
        self.reader('claude', 0.82)
        with mock.patch.object(route.time, 'time', return_value=self.now):
            code, out, _ = self.cli('models', 'recommend', '--json', '--verbose')
        self.assertEqual(code, 0)
        reason = next(c['reason'] for c in json.loads(out)['candidates'] if c['model'] == 'sonnet')
        self.assertIn('18% left', reason)
        self.assertNotIn('% used', reason)

    def test_doctor_reserve_hint_requires_measured_usage_and_no_reserved_account(self):
        self.reader('claude', 0.5)
        with mock.patch.object(doctor, 'check_providers', return_value=[]), \
                mock.patch.object(doctor.time, 'time', return_value=self.now):
            self.assertNotIn('reserve_for_orchestrator', self.cli('doctor')[1])
            self.book.refresh_usage(self.now, accounts={'claude'}, cfg=self.cfg)
            self.assertNotIn('reserve_for_orchestrator', self.cli('doctor', '--quick')[1])
            code, out, _ = self.cli('doctor')
            self.assertEqual(code, 0)
            hints = [line for line in out.splitlines() if 'reserve_for_orchestrator' in line]
            self.assertEqual(len(hints), 1)
            self.assertTrue(hints[0].startswith('note: '))
            self.configure('[quota.qwen]\nreserve_for_orchestrator = true\n')
            self.assertNotIn('reserve_for_orchestrator', self.cli('doctor')[1])

    def test_qwen_weekly_refusal_pauses_account_until_reset(self):
        refusal = "You've used up your weekly credits. Your credits are expected to reset in 6 days."
        rec = state.RunRecord('qwen-refusal', executor='qwen', model='qwen4-max',
                              account='qwen', started=self.now - 1, exit_code=1)
        state.save_run(self.repo, rec)
        run = supervisor._Run(self.repo, rec.run_id, clock=mock.Mock(now=lambda: self.now))
        spec = executors.spec_for('qwen', self.cfg)
        parsed = executors.parse_stream('qwen', [refusal])
        run._finish(rec, spec, self.cfg, parsed, [refusal], refusal, None, False, None, None)

        reset = self.now + 6 * 86400
        self.assertEqual(state.load_run(self.repo, rec.run_id).outcome, 'quota')
        self.assertEqual(self.book.paused_until('qwen', self.now), reset)
        self.assertEqual(self.book.status('qwen', reset - 1), 'paused')
        self.assertEqual(self.book.status('qwen', reset), 'open')
        with mock.patch.object(route.time, 'time', return_value=self.now):
            code, out, _ = self.cli('status', '--quota')
        self.assertEqual(code, 0)
        self.assertRegex(out, r'(?m)^  weekly +paused, resets in 6d$')
