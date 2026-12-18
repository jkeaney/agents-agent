"""Regression coverage for agy's separate Claude pool."""
import contextlib
import io
import json
from types import SimpleNamespace
from unittest import mock

from agent_pipeline import cli, models_check
from agent_pipeline.selection.catalogue import load_catalogue
from tests.helpers import HermeticTestCase

# IDs captured from agy models on 2026-12-18; display labels reconstructed.
LISTING = '''Fetching available models...
gemini-4-neon-high\tGemini 4 Neon (High)
gemini-4-neon-xhigh\tGemini 4 Neon (Xhigh)
gemini-4-neon-medium\tGemini 4 Neon (Medium)
gemini-4-neon-low\tGemini 4 Neon (Low)
gemini-4-carbon-medium\tGemini 4 Carbon (Medium)
gemini-4-carbon-high\tGemini 4 Carbon (High)
gemini-4-carbon-low\tGemini 4 Carbon (Low)
gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)
gemini-4-hydrogen-xhigh\tGemini 4 Hydrogen (Xhigh)
gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)
gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)
gemini-pro-orchestrator-neon\tGemini Pro Orchestrator Neon
gemini-pro-orchestrator\tGemini Pro Orchestrator
claude-opus-5-5-low\tClaude Opus 5.5 (Low)
claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)
claude-opus-5-5-high\tClaude Opus 5.5 (High)
claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)
claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)
claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)
'''

class AgyThirdPartyTests(HermeticTestCase):
    def test_discovery_and_drift(self):
        with mock.patch.object(models_check, '_run', return_value=LISTING + 'gpt-oss-test\tTest\n'):
            offered = models_check.probe_agy(5)
        self.assertIn('claude-opus-5-5-high', offered)
        self.assertNotIn('gpt-oss-test', offered)
        self.assertNotIn('gemini-pro-orchestrator', offered)
        new, _ = models_check.compare('agy', [], offered)
        self.assertIn('claude-opus-5-5', new)
        self.assertIn('claude-sonnet-5-5', new)

    def test_catalogue_and_refresh(self):
        cat = load_catalogue()
        for name in ('opus', 'sonnet'):
            m = cat['agy-claude-' + name]
            self.assertEqual((m.executor, m.account, m.family, m.usage_groups), ('agy', 'agy', 'anthropic', ('3p',)))
            self.assertEqual(m.efforts, ('low', 'medium', 'high'))
            self.assertEqual(m.default_effort, 'high')
            self.assertTrue(m.enabled)
            self.assertEqual(m.tags['purpose'], cat[name].tags['purpose'])
        with mock.patch.object(models_check, '_run', return_value=LISTING), mock.patch.object(models_check, 'fetch_models_dev', return_value={}):
            result = models_check.refresh(SimpleNamespace(enabled_executors=['agy'], profiles={}))
        self.assertFalse(any('claude-' in n for n in result.new))
        import tomllib
        with result.path.open('rb') as f:
            overlay = tomllib.load(f)['models']
        self.assertFalse({'claude-opus-5-5', 'claude-sonnet-5-5'} & overlay.keys())
        self.assertIn('agy-claude-opus', load_catalogue())
        self.assertNotIn('claude-opus-5-5', load_catalogue())

    def test_list_labels(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['models', 'list', '--json']), 0)
        row = next(r for r in json.loads(out.getvalue())['models'] if r['key'] == 'agy-claude-opus')
        self.assertEqual((row['pool'], row['family']), ('3p', 'anthropic'))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['models', 'list']), 0)
        self.assertIn('3p', out.getvalue())
        self.assertIn('anthropic', out.getvalue())

    def test_effort_suffix_in_launch_argv(self):
        from pathlib import Path
        from agent_pipeline.config import Config
        from agent_pipeline.executors import PROVIDERS
        m = load_catalogue()['agy-claude-opus']
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            brief = Path(tmp) / 'brief.txt'
            brief.write_text('test')
            argv = PROVIDERS['agy'].argv(m.model_id, brief, Config(), 'medium')
        self.assertEqual(argv[argv.index('--model') + 1], 'claude-opus-5-5-medium')

    def test_pool_specific_quota(self):
        import tempfile
        from pathlib import Path
        from agent_pipeline.config import load_config
        from agent_pipeline.quota import QuotaBook
        from tests.helpers import copy_repo
        with tempfile.TemporaryDirectory() as tmp:
            repo = copy_repo(Path(tmp))
            (repo / '.agent-pipeline.toml').write_text('[project]\ntrunk = "trunk"\ngate = "true"\n[accounts]\nenabled = ["agy"]\n')
            cfg = load_config(repo)
            book = QuotaBook(repo, cfg.quota)
            for full in ('gemini', '3p'):
                with self.subTest(full=full):
                    self._check_pool(book, repo, cfg, full)

    def test_near_gemini_remains_eligible(self):
        import tempfile
        from pathlib import Path
        from agent_pipeline.config import load_config
        from agent_pipeline.quota import QuotaBook
        from agent_pipeline.selection.route import recommend
        from tests.helpers import copy_repo
        with tempfile.TemporaryDirectory() as tmp:
            repo = copy_repo(Path(tmp))
            (repo / '.agent-pipeline.toml').write_text('[project]\ntrunk = "trunk"\ngate = "true"\n[accounts]\nenabled = ["agy"]\n')
            cfg = load_config(repo)
            book = QuotaBook(repo, cfg.quota)
            book.record_utilization('agy', {'5h:gemini': 0.99, '5h:3p': 0.0}, 10000)
            self.assertEqual(book.status('agy', 10000, groups=('gemini',)), 'near')
            with mock.patch('agent_pipeline.selection.route.time.time', return_value=10000):
                rows = {c['model']: c for c in recommend(repo, cfg).candidates}
            self.assertTrue(rows['gemini-4-neon']['eligible'])
            self.assertTrue(rows['agy-claude-opus']['eligible'])

    def _check_pool(self, book, repo, cfg, full):
        from agent_pipeline.selection.route import recommend
        book.record_utilization('agy', {'5h:gemini': 1.0 if full == 'gemini' else 0.0, '5h:3p': 1.0 if full == '3p' else 0.0}, 10000)
        with mock.patch('agent_pipeline.selection.route.time.time', return_value=10000):
            rows = {c['model']: c for c in recommend(repo, cfg).candidates}
        for key, group in [('gemini-4-neon', 'gemini'), ('agy-claude-opus', '3p'), ('agy-claude-sonnet', '3p')]:
            self.assertEqual(rows[key]['eligible'], group != full, (full, key, rows[key]))
            if group == full:
                self.assertEqual(rows[key]['reason'], 'quota paused')
