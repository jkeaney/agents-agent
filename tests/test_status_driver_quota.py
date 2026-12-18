import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline import status
from agent_pipeline.config import load_config
from agent_pipeline.quota import QuotaBook
from agent_pipeline.usage import Reading
from tests.helpers import HermeticTestCase, MINIMAL_TOML, make_repo


class DriverQuotaTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = make_repo(Path(tmp.name))
        (self.repo / '.agent-pipeline.toml').write_text(MINIMAL_TOML + '\n[roles]\norchestrator = "codex"\n')
        self.cfg = load_config(self.repo)
        self.book = QuotaBook(self.repo, self.cfg.quota)
        self.now = 10000.0
        self.book.record_utilization('codex', {'5h': 0.04}, 2800, {'5h': 20000}, {'5h': 'old'})

    def test_refresh_and_cache(self):
        reader = mock.Mock(return_value=([Reading('5h', 0.57, 20000, 'meter', False)], False))
        with mock.patch.dict('os.environ', {'AP_CODEX_USAGE_PROBE': 'on'}), mock.patch('agent_pipeline.telemetry.driver_session', return_value=('codex', {})), mock.patch('agent_pipeline.usage.read_with_status', reader):
            first = status.status(self.repo, self.cfg, self.now)
            second = status.status(self.repo, self.cfg, self.now + 10, driver=True)
        win = next(w for w in first['quota']['codex']['windows'] if w['name'] == '5h')
        self.assertEqual((win['used_fraction'], win['source'], win['age_s']), (0.57, 'meter', 0))
        self.assertEqual(second['driver']['windows'][0]['used_fraction'], 0.57)
        self.assertEqual(reader.call_count, 1)

    def test_probe_off_and_stale(self):
        with mock.patch.dict('os.environ', {'AP_CODEX_USAGE_PROBE': 'off'}), mock.patch('agent_pipeline.usage.read_with_status') as reader:
            q = status.status(self.repo, self.cfg, self.now)['quota']['codex']
        reader.assert_not_called()
        win = next(w for w in q['windows'] if w['name'] == '5h')
        self.assertEqual((win['used_fraction'], win['age_s'], win['source']), (0.04, 7200, 'old'))
        self.assertTrue(win['stale'])
        self.assertTrue(q['stale'])
        self.assertIsNotNone(win['sampled_at'])
        self.assertIn('codex:open(96%, sampled 2h00m ago)', status.format_compact({'quota': {'codex': q}, 'wip': 0, 'wip_cap': 1, 'orphans': [], 'in_flight': []}))
        q.pop('stale')
        self.assertIn('codex:open(96%)', status.format_compact({'quota': {'codex': q}, 'wip': 0, 'wip_cap': 1, 'orphans': [], 'in_flight': []}))

    def test_pools(self):
        self.book.record_utilization('agy', {'5h:gemini': 1.0, '5h:3p': 0.0}, self.now, {'5h:gemini': 20000, '5h:3p': 20000})
        with mock.patch.dict('os.environ', {'AP_CODEX_USAGE_PROBE': 'off'}):
            st = status.status(self.repo, self.cfg, self.now)
        q = st['quota']['agy']
        self.assertEqual(q['status'], 'paused')
        self.assertEqual(q['pools']['3p'], {'status': 'open', 'headroom': 1.0})
        self.assertEqual(q['pools']['gemini']['status'], 'paused')
        self.assertIn('agy:paused[3p:open(100%)]', status.format_compact(st))

    def test_near_pool(self):
        self.book.record_utilization('agy', {'5h:gemini': 0.986, '5h:3p': 0.0}, self.now, {'5h:gemini': 20000, '5h:3p': 20000})
        with mock.patch.dict('os.environ', {'AP_CODEX_USAGE_PROBE': 'off'}):
            st = status.status(self.repo, self.cfg, self.now)
        q = st['quota']['agy']
        self.assertEqual(q['status'], 'near')
        self.assertEqual(q['pools']['gemini']['status'], 'near')
        self.assertEqual(q['pools']['3p'], {'status': 'open', 'headroom': 1.0})
        self.assertIn('agy:near[3p:open(100%)]', status.format_compact(st))
