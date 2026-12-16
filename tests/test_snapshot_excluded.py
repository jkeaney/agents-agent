"""Excluded snapshot paths are visible to the orchestrator."""
import contextlib
import io
import signal
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_pipeline import state, supervisor, worktree
from agent_pipeline.commands.wait import _finalize
from agent_pipeline.config import load_config
from agent_pipeline.executors import ParsedResult
from tests.helpers import HermeticTestCase, copy_repo, git


class SnapshotExcludedTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / '.agent-pipeline.toml').write_text('[project]\ntrunk = "trunk"\ngate_written = ["device/"]\n')
        source = self.repo / 'src/device/x.js'
        source.parent.mkdir(parents=True)
        source.write_text('before\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-qm', 'source')
        self.wt, self.base = worktree.create(self.repo, load_config(self.repo), 'excluded')
        self.addCleanup(worktree.remove, self.repo, self.wt, worktree.branch_for('excluded'))
        (self.wt / 'src/device/x.js').write_text('after\n')
        (self.wt / 'src/device/sibling.js').write_text('new\n')
        (self.wt / 'src/other.js').write_text('included\n')

    def test_wait_records_exclusions_and_warns_for_tracked_source(self):
        rec = state.RunRecord(run_id='excluded', worktree=str(self.wt), base_sha=self.base, state='exited')
        state.save_run(self.repo, rec)
        result = _finalize(self.repo, rec)
        self.assertEqual(result['excluded'], {'paths': ['src/device/sibling.js', 'src/device/x.js'], 'count': 2})
        self.assertEqual(state.load_run(self.repo, rec.run_id).excluded, result['excluded'])
        self.assertIn('src/device/x.js', result['warning'])
        self.assertEqual(result['diff_stat']['paths'], ['src/other.js'])

    def test_warning_for_excluded_file_beside_diff(self):
        (self.wt / 'src/device/x.js').write_text('before\n')
        (self.wt / 'src/device/sibling.js').unlink()
        (self.wt / 'src/device/new.js').write_text('new\n')
        (self.wt / '.agent-pipeline.toml').write_text('changed\n')
        # A root-anchored file pattern leaves a sibling included.
        (self.repo / '.agent-pipeline.toml').write_text('[project]\ntrunk = "trunk"\ngate_written = ["/src/device/new.js"]\n')
        (self.wt / 'src/device/kept.js').write_text('kept\n')
        rec = state.RunRecord(run_id='excluded', worktree=str(self.wt), base_sha=self.base, state='exited')
        state.save_run(self.repo, rec)
        result = _finalize(self.repo, rec)
        self.assertIn('src/device/new.js', result['warning'])

    def test_warning_for_descendant_of_diff_directory_but_not_root_only(self):
        (self.wt / 'src/device/x.js').write_text('before\n')
        (self.wt / 'src/device/sibling.js').unlink()
        (self.wt / 'src/device/driver.cpp').write_text('new\n')
        (self.wt / 'src/main.cpp').write_text('changed\n')
        (self.wt / 'src/other.js').unlink()
        (self.wt / 'build').mkdir()
        (self.wt / 'build/out.o').write_text('new\n')
        (self.repo / '.agent-pipeline.toml').write_text('[project]\ntrunk = "trunk"\ngate_written = ["device/", "build/"]\n')
        rec = state.RunRecord(run_id='excluded', worktree=str(self.wt), base_sha=self.base, state='exited')
        state.save_run(self.repo, rec)
        result = _finalize(self.repo, rec)
        self.assertIn('src/device/driver.cpp', result['warning'])
        self.assertNotIn('build/out.o', result['warning'])
        self.assertEqual(result['excluded']['count'], 2)

    def test_wait_warning_uses_recorded_exclusions_when_snapshot_fails(self):
        rec = state.RunRecord(run_id='excluded', worktree=str(self.wt), base_sha=self.base, state='exited',
                              excluded={'paths': ['src/device/x.js'], 'count': 1})
        state.save_run(self.repo, rec)
        with patch.object(worktree, 'snapshot', side_effect=RuntimeError('commit failed')):
            result = _finalize(self.repo, rec)
        self.assertEqual(result['excluded'], rec.excluded)
        self.assertIn('src/device/x.js', result['warning'])

    def test_failed_normal_snapshot_records_exclusions(self):
        rec = state.RunRecord(run_id='excluded', worktree=str(self.wt), base_sha=self.base, state='running', exit_code=0, executor='claude')
        state.save_run(self.repo, rec)
        def fail_snapshot(*args, excluded, **kwargs):
            excluded.extend(['src/device/x.js', 'src/device/sibling.js'])
            raise RuntimeError('commit failed')
        spec = SimpleNamespace(profile=None, account='test')
        parsed = ParsedResult(True, '', None, {}, 0)
        with patch.object(worktree, 'snapshot', side_effect=fail_snapshot):
            supervisor._Run(self.repo, rec.run_id)._finish(rec, spec, load_config(self.repo), parsed, [], '', None, False, None, None)
        self.assertEqual(state.load_run(self.repo, rec.run_id).excluded['count'], 2)

    def test_failed_interrupted_snapshot_records_exclusions(self):
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(sig, handler) for sig, handler in handlers.items()])
        rec = state.RunRecord(run_id='excluded', worktree=str(self.wt), base_sha=self.base, state='running')
        state.save_run(self.repo, rec)
        def fail_snapshot(*args, excluded, **kwargs):
            excluded.extend(['src/device/x.js', 'src/device/sibling.js'])
            raise RuntimeError('commit failed')
        try:
            raise SystemExit(1)
        except SystemExit:
            with patch.object(worktree, 'snapshot', side_effect=fail_snapshot), contextlib.redirect_stderr(io.StringIO()):
                supervisor._Run(self.repo, rec.run_id).fail()
        self.assertEqual(state.load_run(self.repo, rec.run_id).excluded['count'], 2)

    def test_summary_is_limited_to_twenty_paths(self):
        for i in range(25):
            (self.wt / f'src/device/{i:02}.txt').write_text('new\n')
        rec = state.RunRecord(run_id='excluded', worktree=str(self.wt), base_sha=self.base, state='exited')
        state.save_run(self.repo, rec)
        result = _finalize(self.repo, rec)
        self.assertEqual(result['excluded']['count'], 27)
        self.assertEqual(len(result['excluded']['paths']), 20)
        self.assertIn('src/device/x.js', result['warning'])

    def test_interrupted_snapshot_records_exclusions(self):
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(sig, handler) for sig, handler in handlers.items()])
        rec = state.RunRecord(run_id='excluded', worktree=str(self.wt), base_sha=self.base, state='running')
        state.save_run(self.repo, rec)
        try:
            raise SystemExit(1)
        except SystemExit:
            with contextlib.redirect_stderr(io.StringIO()):
                supervisor._Run(self.repo, rec.run_id).fail()
        settled = state.load_run(self.repo, rec.run_id)
        self.assertEqual(settled.excluded['count'], 2)
        result = _finalize(self.repo, settled)
        self.assertEqual(result['excluded'], settled.excluded)
        self.assertIn('src/device/x.js', result['warning'])

    def test_wall_snapshot_reports_exclusions(self):
        config = self.repo / '.agent-pipeline.toml'
        config.write_text('[project]\ntrunk = "trunk"\nnever_send = ["secret/"]\nnever_send_mode = "wall"\ngate_written = ["device/"]\n')
        wt, base = worktree.create(self.repo, load_config(self.repo), 'wall-excluded')
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for('wall-excluded'))
        (wt / 'src/device/x.js').write_text('changed\n')
        (wt / 'src/kept.js').write_text('kept\n')
        rec = state.RunRecord(run_id='wall-excluded', worktree=str(wt), base_sha=base, state='exited')
        state.save_run(self.repo, rec)
        result = _finalize(self.repo, rec)
        self.assertEqual(result['excluded'], {'paths': ['src/device/x.js'], 'count': 1})
        self.assertIn('src/device/x.js', result['warning'])
        self.assertEqual(result['diff_stat']['paths'], ['src/kept.js'])
