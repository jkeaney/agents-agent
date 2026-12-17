import json
import os
import tempfile
from pathlib import Path
from unittest import mock

import types
from agent_pipeline.config import ConfigError, load_config
from agent_pipeline.quota import QuotaBook
from tests.helpers import HermeticTestCase, MINIMAL_TOML, make_repo


class ReaderInterfaceTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.config = self.repo / '.agent-pipeline.toml'
        self.config.write_text(MINIMAL_TOML)

    def profile(self, name, reader):
        with self.config.open('a') as f:
            f.write(f'\n[profiles.{name}]\nbase_url = "https://example.com"\n'
                    f'key_env = "ACME_KEY"\nkey_as = "ANTHROPIC_API_KEY"\n'
                    f'model = "model"\nreader = "{reader}"\n')

    def test_routing_uses_only_supported_config_attributes(self):
        from agent_pipeline.selection import route
        from agent_pipeline.selection.catalogue import Model

        repo = make_repo(self.repo)
        cfg = load_config(repo)
        model = Model("test-model", "claude", "test-model", "claude", 100, "plan",
                      price={"input": 1.0, "output": 5.0})
        stats = {("small", model.key, "default"): {
            "trials": route.MIN_TRIALS, "landed": route.MIN_TRIALS, "first_pass_rate": 1.0,
            "priced": True, "effective_cost_per_landed": 0.1, "demoted": False,
        }}

        def reject_attribute(name):
            def missing(_cfg, attr):
                if attr == name:
                    raise AssertionError(f"router read unsupported config attribute: {attr}")
                raise AttributeError(attr)
            return missing

        with (mock.patch.object(route, "load_catalogue", return_value={model.key: model}),
              mock.patch.object(route, "_fold_stats", return_value=(stats, {}, {}))):
            for name in ("enabled_models", "no_build_executors", "routing_explore_every"):
                with (self.subTest(attribute=name),
                      mock.patch.object(type(cfg), "__getattr__", reject_attribute(name), create=True)):
                    rec = route.recommend(repo, cfg, task_class="small")
                    self.assertEqual(rec.model, model.key)
                    self.assertFalse(rec.exploratory)

    def test_reading_without_share_keeps_totals(self):
        from agent_pipeline.usage import Reading, read_with_status, register
        r = Reading("monthly", None, None, "fake", True, tokens=122717766, requests=1966)
        register('fake', lambda account, *, context: [r])
        self.assertEqual(read_with_status('a', 'fake', context={}), ([r], False))

    def test_negative_tokens_dropped(self):
        from agent_pipeline.usage import Reading, read_with_status, register
        register('fake', lambda account, *, context: [
            Reading("monthly", None, None, "fake", True, tokens=-1),
            Reading("monthly", None, None, "fake", True, requests=True),
            Reading("monthly", 0.5, None, "fake", True, tokens=1.5)])
        self.assertEqual(read_with_status('a', 'fake', context={}), ([], False))

    def test_no_share_never_pauses(self):
        from agent_pipeline.usage import Reading, register
        register('acme', lambda account, *, context: [
            Reading('5h', None, 5000.0, 'acme', False, tokens=10, requests=2)])
        self.profile('acme', 'acme')
        book = QuotaBook(self.repo)
        book.mark_hit('claude-acme', 1000.0, 5000.0, window='5h')
        book.refresh_usage(1000.0)
        self.assertEqual(book.status('claude-acme', 1000.0), 'paused')
        self.assertEqual(book.utilization('claude-acme', 1000.0), {})

    def test_registered_reader_feeds_the_book(self):
        from agent_pipeline.usage import Reading, register
        register('acme', lambda account, *, context: [
            Reading('5h', 1.0, 5000.0, 'acme', False),
            Reading('monthly', 0.86, None, 'acme', False)])
        self.profile('acme', 'acme')
        book = QuotaBook(self.repo)
        book.refresh_usage(1000.0)
        self.assertEqual(book.status('claude-acme', 1000.0), 'paused')
        self.assertEqual(book.utilization('claude-acme', 1000.0), {'5h': 1.0, 'monthly': 0.86})

    def test_reader_source_is_recorded_and_a_newer_reading_is_kept(self):
        # AP-546: the reading's source is stored with it, and an older reading never
        # replaces a newer stored one.
        import json as _json
        from agent_pipeline.usage import Reading, register
        register('acme', lambda account, *, context: [
            Reading('5h', 0.3, None, 'acme-meter', False),
            Reading('monthly', 0.6, None, 'acme-meter', False)])
        self.profile('acme', 'acme')
        book = QuotaBook(self.repo)
        book.record_utilization('claude-acme', {'5h': 0.9}, now=1100.0)
        book.refresh_usage(1000.0)
        self.assertEqual(book.utilization('claude-acme', 1100.0), {'5h': 0.9, 'monthly': 0.6})
        util = _json.loads(book.path.read_text())['claude-acme']['utilization']
        self.assertEqual(util['monthly']['source'], 'acme-meter')
        self.assertNotIn('source', util['5h'])

    def test_usage_probes_file_is_written_atomically(self):
        # AP-546: the probe cache is written to a temp file and renamed into place.
        from agent_pipeline import quota
        from agent_pipeline.usage import register
        register('acme', lambda account, *, context: [])
        self.profile('acme', 'acme')
        book = QuotaBook(self.repo)
        probes = book.path.with_name('usage-probes.json')
        real = os.replace
        with mock.patch.object(quota.os, 'replace', side_effect=real) as rep:
            book.refresh_usage(1000.0)
        self.assertIn(str(probes), [str(c.args[1]) for c in rep.call_args_list])
        self.assertEqual(json.loads(probes.read_text())['claude-acme'], 1000.0)
        self.assertEqual(sorted(p.name for p in probes.parent.iterdir()
                                if p.name.startswith('usage-probes')), ['usage-probes.json'])

    def test_reader_exception_is_dropped(self):
        from agent_pipeline.usage import Reading, read, register
        def fail(account, *, context):
            raise ValueError('bad reader')
        register('broken', fail)
        self.assertIsNone(read('a', 'broken', context={}))
        register('invalid', lambda account, *, context: [Reading('x', x, None, 'test', False)
                 for x in (-1, 2, 'bad', float('nan'), True, 0.5)])
        self.assertEqual([r.used for r in read('a', 'invalid', context={})], [0.5])

    def test_interval_per_account(self):
        from agent_pipeline.usage import register
        reader = mock.Mock(return_value=[])
        register('acme', reader)
        self.profile('one', 'acme')
        self.profile('two', 'acme')
        book = QuotaBook(self.repo)
        book.refresh_usage(1000.0)
        book.refresh_usage(1001.0)
        self.assertEqual(reader.call_count, 2)
        book.refresh_usage(1600.0)
        self.assertEqual(reader.call_count, 4)

    def test_unknown_profile_reader_is_a_settings_error(self):
        self.profile('unknown', 'missing-reader')
        with self.assertRaisesRegex(ConfigError, 'profiles.unknown.*reader'):
            load_config(self.repo)

    def test_live_quota_probe_does_not_replace_the_run_stream(self):
        from agent_pipeline.scoring import usage as scoring_usage
        from agent_pipeline.usage import claude as claude_usage
        scoring_usage.register_usage_readers()
        line = json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {
            'unifiedWindows': {'seven_day': {'utilization': 0.2}}}})
        with mock.patch.dict(os.environ, {'AP_CLAUDE_USAGE_PROBE': 'on'}), \
                mock.patch.object(claude_usage, 'probe_claude_usage') as probe:
            snap = scoring_usage.window_snapshot('claude', 'claude', lines=[line])
        probe.assert_not_called()
        self.assertEqual(snap['windows'], {'weekly': 0.2, '5h': 0.0})  # no 5h window is open

    def test_builtin_refresh_does_not_require_a_project_config(self):
        import importlib
        from agent_pipeline import usage
        usage.load_builtin()
        claude_usage = importlib.import_module('agent_pipeline.usage.claude')
        self.config.unlink()
        book = QuotaBook(self.repo)
        windows = [{'name': '5h', 'used_fraction': 0.25, 'resets_at': 5000.0}]
        with mock.patch.dict(os.environ, {'AP_CLAUDE_USAGE_PROBE': 'on'}), \
                mock.patch.object(claude_usage, 'probe_claude_usage', return_value=windows):
            book.refresh_usage(1000.0)
        self.assertEqual(book.utilization('claude', 1000.0), {'5h': 0.25})


class UsageLogTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = make_repo(Path(tmp.name))
        self.config = self.repo / '.agent-pipeline.toml'
        self.config.write_text(MINIMAL_TOML + '\n[profiles.acme]\n'
                               'base_url = "https://example.com"\n'
                               'key_env = "ACME_KEY"\nkey_as = "ANTHROPIC_API_KEY"\n'
                               'model = "model"\nreader = "acme"\n')

    def _events(self):
        from agent_pipeline.state import state_dir
        path = state_dir(self.repo) / 'runs.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def _refresh(self, book, now):
        from agent_pipeline import usage
        with mock.patch.object(usage, 'load_builtin'):
            book.refresh_usage(now)

    def test_refresh_appends_a_usage_event(self):
        from agent_pipeline.usage import Reading, register
        register('acme', lambda account, *, context: [
            Reading('5h', 0.4, 5000.0, 'fake-reader', True),
            Reading('monthly', 0.7, None, 'fake-reader', False)])
        book = QuotaBook(self.repo)
        self._refresh(book, 1000.0)
        events = [ev for ev in self._events() if ev.get('event') == 'usage']
        self.assertEqual(len(events), 2)
        self.assertEqual({(ev['account'], ev['window'], ev['used'], ev['resets_at'],
                           ev['source'], ev['estimate']) for ev in events}, {
            ('claude-acme', '5h', 0.4, 5000.0, 'fake-reader', True),
            ('claude-acme', 'monthly', 0.7, None, 'fake-reader', False),
        })

    def test_skipped_refresh_writes_nothing(self):
        from agent_pipeline.usage import Reading, register
        register('acme', lambda account, *, context: [
            Reading('5h', 0.4, 5000.0, 'fake-reader', False)])
        book = QuotaBook(self.repo)
        self._refresh(book, 1000.0)
        self._refresh(book, 1001.0)
        self.assertEqual(len([ev for ev in self._events() if ev.get('event') == 'usage']), 1)

    def test_failed_reader_writes_a_null_usage_event(self):
        from agent_pipeline.usage import register
        def fail(account, *, context):
            raise ValueError('private provider response')
        register('acme', fail)
        self._refresh(QuotaBook(self.repo), 1000.0)
        events = [ev for ev in self._events() if ev.get('event') == 'usage']
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['account'], 'claude-acme')
        self.assertIsNone(events[0]['used'])
        self.assertEqual(events[0]['source'], 'acme')
        self.assertNotIn('private provider response', json.dumps(events))

    def test_unwritable_run_log_does_not_raise(self):
        from agent_pipeline import state
        from agent_pipeline.usage import Reading, register
        register('acme', lambda account, *, context: [
            Reading('5h', 0.4, 5000.0, 'fake-reader', False)])
        with mock.patch.object(state, 'append_log', side_effect=OSError('read only')):
            self._refresh(QuotaBook(self.repo), 1000.0)
        self.assertEqual([ev for ev in self._events() if ev.get('event') == 'usage'], [])

    def test_usage_events_do_not_change_scorecard_rows(self):
        from agent_pipeline import state, usage
        from agent_pipeline.scoring import log as scoring_log
        from agent_pipeline.selection import route
        from agent_pipeline.state import state_dir
        usage.register('acme', lambda account, *, context: [])
        cfg = load_config(self.repo)
        state.append_log(self.repo, {'ts': 1000.0, 'event': 'attempt', 'run_id': 'run-1',
                                     'item_id': 'AP-1', 'executor': 'claude', 'model': 'sonnet',
                                     'effort': 'medium', 'cls': 'medium', 'attempt': 1,
                                     'outcome': 'failed'})
        before = route.model_stats(self.repo, cfg)
        state.append_log(self.repo, {'ts': 1002.0, 'event': 'usage',
                                     'run_id': 'ask-usage-acme-1002', 'account': 'acme',
                                     'window': '5h', 'used': 0.4, 'resets_at': 5000.0,
                                     'source': 'fake-reader', 'estimate': False})
        log = scoring_log.read_log_file(state_dir(self.repo) / 'runs.jsonl')
        self.assertEqual([ev for ev in log if ev['event'] == 'usage'][0]['window'], '5h')
        self.assertEqual(route.model_stats(self.repo, cfg), before)


class DeclaredWindowTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        from agent_pipeline import usage
        orig_readers = dict(usage._readers)
        orig_windows = dict(usage._windows)
        def _restore():
            usage._readers.clear()
            usage._readers.update(orig_readers)
            usage._windows.clear()
            usage._windows.update(orig_windows)
        self.addCleanup(_restore)

    def test_register_with_windows(self):
        from agent_pipeline.usage import register, windows_for
        register('plan_with_windows', lambda account, *, context: [], windows=['5h', 'monthly'])
        self.assertEqual(windows_for('plan_with_windows'), ['5h', 'monthly'])

    def test_register_without_windows_unchanged(self):
        from agent_pipeline.usage import register, windows_for
        register('plan_without_windows', lambda account, *, context: [])
        self.assertIsNone(windows_for('plan_without_windows'))
        self.assertIsNone(windows_for('unregistered_kind'))


class BuiltinReaderTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        from agent_pipeline import usage
        orig_readers = dict(usage._readers)
        orig_windows = dict(usage._windows)
        orig_stream_snapshots = dict(usage._stream_snapshots)
        orig_builtins = getattr(usage, 'BUILTIN_READERS', None)
        orig_loaded = getattr(usage, '_loaded', None)
        import sys
        orig_modules = dict(sys.modules)

        def _restore():
            usage._readers.clear()
            usage._readers.update(orig_readers)
            usage._windows.clear()
            usage._windows.update(orig_windows)
            usage._stream_snapshots.clear()
            usage._stream_snapshots.update(orig_stream_snapshots)
            if orig_builtins is not None:
                usage.BUILTIN_READERS = orig_builtins
            if orig_loaded is not None:
                usage._loaded = orig_loaded
            sys.modules.clear()
            sys.modules.update(orig_modules)

        self.addCleanup(_restore)

    def test_provider_module_registers_itself(self):
        import sys
        from agent_pipeline import usage
        from agent_pipeline.usage import has_reader, load_builtin, register

        mod_name = 'agent_pipeline.usage.fakekind'
        class CustomModule(types.ModuleType):
            @property
            def __spec__(self):
                register('fakekind', lambda account, *, context: [])
                return None

        sys.modules[mod_name] = CustomModule(mod_name)
        usage.BUILTIN_READERS = ('fakekind',)
        load_builtin()
        self.assertTrue(has_reader('fakekind'))

    def test_missing_module_skipped(self):
        from agent_pipeline import usage
        from agent_pipeline.usage import load_builtin
        usage.BUILTIN_READERS = ('nonexistent_provider_test',)
        load_builtin()  # Should not raise

    def test_claude_module_and_existing_reader(self):
        from agent_pipeline import usage
        from agent_pipeline.usage import claude
        usage.load_builtin()
        self.assertIs(usage._readers['claude'], claude.read_usage)
        dummy_reader = lambda account, *, context: []
        usage.register('claude', dummy_reader)
        usage.load_builtin()
        self.assertIs(usage._readers['claude'], dummy_reader)

    def test_twice_is_harmless(self):
        from agent_pipeline.scoring.usage import register_usage_readers
        from agent_pipeline.usage import has_reader
        register_usage_readers()
        self.assertTrue(has_reader('claude'))
        register_usage_readers()
        self.assertTrue(has_reader('claude'))

    def test_broken_module_not_hidden(self):
        import sys
        from agent_pipeline import usage
        from agent_pipeline.usage import load_builtin

        mod_name = 'agent_pipeline.usage.broken_test'
        class BrokenModule(types.ModuleType):
            @property
            def __spec__(self):
                raise ImportError('boom')

        sys.modules[mod_name] = BrokenModule(mod_name)
        usage.BUILTIN_READERS = ('broken_test',)
        with self.assertRaises(ImportError) as ctx:
            load_builtin()
        self.assertEqual(str(ctx.exception), 'boom')

