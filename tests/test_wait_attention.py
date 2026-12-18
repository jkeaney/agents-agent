import unittest

from agent_pipeline import supervisor
from agent_pipeline.commands.wait import _events_fields


class AttentionTests(unittest.TestCase):
    def test_rejection_reason(self):
        self.assertEqual(supervisor._parse_event_line(b'{'), 'bad_json')

    def test_event_counts_and_reasons(self):
        fields = _events_fields([], 1, [{'line': 2, 'reason': 'bad_json'}])
        self.assertEqual(fields['events_rejected_reasons'], {'bad_json': 1})
        self.assertEqual(fields['events_rejected_lines'], [[2, 'bad_json']])
        self.assertEqual(fields['evidence_events'], 0)

    def test_line_reasons_and_never_send(self):
        import json
        import tempfile
        from pathlib import Path

        base = {'category': 'note', 'summary': 'ok', 'blocking': False}
        cases = [
            (b'{', 'bad_json'), (b'[]', 'not_object'), (b'{}', 'missing_key'),
            (dict(base, extra=1), 'unknown_key'), (dict(base, category='bad'), 'bad_category'),
            (dict(base, summary=''), 'summary_empty'), (dict(base, summary='x' * 201), 'summary_too_long'),
            (dict(base, summary='x\ny'), 'summary_multiline'), (dict(base, blocking=1), 'blocking_not_bool'),
            (dict(base, seconds=1), 'seconds_invalid'), (dict(base, category='evidence'), 'command_missing'),
            (dict(base, category='evidence', command='x' * 501), 'command_too_long'),
            (dict(base, category='evidence', command='x\ny'), 'command_multiline'),
            (dict(base, command='x'), 'command_not_evidence'), (dict(base, paths='x'), 'paths_invalid'),
            (dict(base, paths=['/x']), 'path_absolute'), (dict(base, paths=['../x']), 'path_parent'),
            (dict(base, paths=['secret.env']), 'path_never_send'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / '.ap-run'
            meta.mkdir()
            (meta / 'events.jsonl').write_bytes(b'\n'.join(raw if isinstance(raw, bytes) else json.dumps(raw).encode() for raw, _ in cases))
            events, rejected, reasons = supervisor.read_run_events(tmp, never_send=['secret.env'])
        self.assertEqual(events, [])
        self.assertEqual(rejected, len(cases))
        self.assertEqual(reasons, [{'line': i, 'reason': code} for i, (_, code) in enumerate(cases, 1)])
        self.assertNotIn('secret.env', str(reasons))

    def test_counts_include_rejections_beyond_line_limit(self):
        import tempfile
        from pathlib import Path
        from agent_pipeline.commands.wait import _live_events
        from agent_pipeline.state import RunRecord
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / '.ap-run'
            meta.mkdir()
            (meta / 'events.jsonl').write_text('{\n' * 25)
            rec = RunRecord(run_id='run-counts', item_id='item', executor='x', model='x', worktree=tmp)
            fields = _live_events(rec, Path(tmp))
        self.assertEqual(fields['events_rejected_reasons'], {'bad_json': 25})
        self.assertEqual(len(fields['events_rejected_lines']), 20)

    def test_remaining_reasons(self):
        import json
        import tempfile
        from pathlib import Path
        silence = json.dumps({'category': 'silence', 'summary': 'ok', 'blocking': False, 'seconds': 1})
        note = json.dumps({'category': 'note', 'summary': 'ok', 'blocking': False})
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / '.ap-run'
            meta.mkdir()
            path = meta / 'events.jsonl'
            path.write_text(silence + '\n' + silence + '\n' + (note + '\n') * 50)
            _, _, reasons = supervisor.read_run_events(tmp)
            self.assertEqual(reasons, [{'line': 2, 'reason': 'duplicate_silence'}, {'line': 52, 'reason': 'over_count'}])
            path.write_bytes(b'x' * (supervisor.EVENTS_MAX_BYTES + 1))
            self.assertEqual(supervisor.read_run_events(tmp)[2], [{'line': 1, 'reason': 'file_truncated'}])
            path.unlink()
            path.symlink_to('missing')
            self.assertEqual(supervisor.read_run_events(tmp)[2], [{'line': 1, 'reason': 'unreadable'}])
