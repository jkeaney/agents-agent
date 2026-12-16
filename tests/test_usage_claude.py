import inspect
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent_pipeline import usage
from agent_pipeline.quota import QuotaBook
from agent_pipeline.scoring import usage as scoring_usage
from agent_pipeline.usage import claude as claude_usage
from tests.helpers import HermeticTestCase


class ClaudeReaderTests(HermeticTestCase):
    def test_unknown_probe_is_not_a_failed_read(self):
        usage.load_builtin()
        with mock.patch.dict(os.environ, {'AP_CLAUDE_USAGE_PROBE': 'on'}), \
                mock.patch.object(claude_usage, 'probe_claude_usage', return_value=None):
            self.assertEqual(usage.read_with_status('claude', 'claude', context={'config': {}, 'now': 1000}),
                             (None, False))

    def test_registered_under_its_kind(self):
        usage.load_builtin()
        self.assertIs(usage._readers['claude'], claude_usage.read_usage)
        self.assertEqual(usage.windows_for('claude'), ['5h', 'weekly'])
        now = datetime(2026, 11, 20, 23, tzinfo=timezone.utc).timestamp()
        raw = {'local_command': 'usage', 'num_turns': 0, 'result': (
            'Current 5-hour: 4% used · resets 2pm (Australia/Melbourne)\n'
            'Current week (all models): 11% used · resets Nov 24 at 8pm (Australia/Melbourne)\n'
            'Current week (Sonnet): 23% used · resets Nov 24 at 8pm (Australia/Melbourne)')}
        with mock.patch.dict(os.environ, {'AP_CLAUDE_USAGE_PROBE': 'on'}), \
                mock.patch.object(claude_usage, 'probe_claude_usage', return_value=claude_usage.parse_claude_usage(raw, now)):
            readings = usage.read('claude', 'claude', context={'config': {}, 'now': now})
        self.assertEqual([r.window for r in readings], ['5h', 'weekly', 'weekly:sonnet'])

    def test_probe_switch_reads_only_its_own_env(self):
        with mock.patch.dict(os.environ, {'AP_AGY_USAGE_PROBE': 'off'}):
            os.environ.pop('AP_CLAUDE_USAGE_PROBE', None)
            self.assertTrue(claude_usage.claude_usage_probe_enabled())
        with mock.patch.dict(os.environ, {'AP_CLAUDE_USAGE_PROBE': 'off'}):
            self.assertFalse(claude_usage.claude_usage_probe_enabled())

    def test_shared_functions_do_not_name_provider(self):
        from agent_pipeline.scoring import usage as shared
        for fn in (shared.window_snapshot, shared.register_usage_readers):
            self.assertNotIn('claude', inspect.getsource(fn).lower())

    def test_daily_and_monthly_windows_parsed(self):
        now = datetime(2026, 11, 20, 23, tzinfo=timezone.utc).timestamp()
        raw = {'local_command': 'usage', 'num_turns': 0, 'result': (
            'Current session: 5% used · resets 2pm (Australia/Melbourne)\n'
            'Current day: 15% used · resets 11pm (Australia/Melbourne)\n'
            'Current day (Sonnet): 30% used · resets Nov 21 at 11pm (Australia/Melbourne)\n'
            'Current month: 45% used · resets Dec 15 at 8pm (Australia/Melbourne)\n'
            'Current month (Opus): 60% used · resets Dec 15 at 8pm (Australia/Melbourne)\n'
            'Current month (all models): 70% used · resets 8pm (Australia/Melbourne)')}
        parsed = claude_usage.parse_claude_usage(raw, now)
        self.assertEqual([w['name'] for w in parsed], ['5h', 'daily', 'daily:sonnet', 'monthly', 'monthly:opus'])
        self.assertEqual([w['used_fraction'] for w in parsed], [0.05, 0.15, 0.30, 0.45, 0.60])
        for w in parsed:
            self.assertGreater(w['resets_at'], now)


    def test_probe_uses_default_timeout(self):
        self.assertEqual(claude_usage.CLAUDE_PROBE_TIMEOUT_S, 25.0)
        proc = mock.Mock(returncode=0)
        proc.communicate.return_value = (json.dumps({'local_command': 'usage', 'num_turns': 0, 'result': ''}), None)
        with mock.patch.dict(os.environ, {'AP_CLAUDE_USAGE_PROBE': 'on'}), \
                mock.patch('agent_pipeline.usage.subprocess.Popen', return_value=proc):
            self.assertEqual(claude_usage.probe_claude_usage(now=1000.0), [])
        proc.communicate.assert_called_once_with(timeout=25.0)


class SnapClaudeTests(HermeticTestCase):
    def line(self):
        return json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'unifiedWindows': {
            'five_hour': {'utilization': 0.2, 'resetsAt': 1100},
            'seven_day': {'utilization': 0.3, 'resetsAt': 1200},
            'bad': {'utilization': 0.4, 'resetsAt': '1300'},
            'bool': {'utilization': 0.5, 'resetsAt': True}}}})

    def test_snap_claude_returns_resets_per_window(self):
        snap = claude_usage._snap_claude([self.line()], 1000)
        self.assertEqual(snap['resets'], {'5h': 1100.0, 'weekly': 1200.0})

    def test_stream_with_only_seven_day_reads_the_session_as_zero(self):
        line = json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'unifiedWindows': {
            'seven_day': {'utilization': 0.3, 'resetsAt': 1200}}}})
        snap = claude_usage._snap_claude([line], 1000)
        self.assertEqual(snap['windows'], {'5h': 0.0, 'weekly': 0.3})
        self.assertEqual(snap['resets'], {'weekly': 1200.0})

    def test_stream_with_a_malformed_five_hour_is_not_read_as_zero(self):
        line = json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'unifiedWindows': {
            'five_hour': {'utilization': 'lots'}, 'seven_day': {'utilization': 0.3}}}})
        self.assertNotIn('5h', claude_usage._snap_claude([line], 1000)['windows'])

    def test_run_reading_expires_at_the_windows_reset(self):
        usage.load_builtin()
        snap = scoring_usage.window_snapshot('claude', 'claude', lines=[self.line()], now=1000)
        with tempfile.TemporaryDirectory() as tmp:
            book = QuotaBook(Path(tmp))
            book.record_utilization('claude', snap['windows'], now=snap['ts'], resets=snap.get('resets'))
            self.assertEqual(book.utilization('claude', 1099)['5h'], 0.2)
            self.assertNotIn('5h', book.utilization('claude', 1100))
            self.assertEqual(book.utilization('claude', 1100)['weekly'], 0.3)

    def test_snap_claude_maps_one_day_and_thirty_day(self):
        line = json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'unifiedWindows': {
            'five_hour': {'utilization': 0.1, 'resetsAt': 1100},
            'one_day': {'utilization': 0.25, 'resetsAt': 1200},
            'thirty_day': {'utilization': 0.75, 'resetsAt': 1500}}}})
        snap = claude_usage._snap_claude([line], 1000)
        self.assertEqual(snap['windows'], {'5h': 0.1, 'daily': 0.25, 'monthly': 0.75})
        self.assertEqual(snap['resets'], {'5h': 1100.0, 'daily': 1200.0, 'monthly': 1500.0})
