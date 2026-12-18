"""AP-1021: worker status, full report retrieval, evidence events and ceiling basis in `ap wait`."""
import contextlib
import io
import json
import os
import signal
import stat
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state, supervisor, worktree
from agent_pipeline.commands import wait as wait_cmd
from agent_pipeline.config import load_config
from agent_pipeline.scoring import tokens
from tests.helpers import HermeticTestCase, copy_repo


class _Base(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def _save(self, run_id, **kw):
        base = dict(run_id=run_id, item_id=run_id, executor="claude", model="sonnet",
                    state="exited", outcome="ok", exit_code=0, started=10.0, ended=12.0)
        state.save_run(self.repo, state.RunRecord(**{**base, **kw}))


class WorkerStatusTests(_Base):
    def test_stale_premise_and_blocked_set_worker_status_and_blocked_with_ok_status(self):
        for word, want in (("STALE_PREMISE", "stale_premise"), ("blocked", "blocked"), ("Needs_Source", "needs_source")):
            rid = f"run-{want}"
            self._save(rid, report=f"intro\nSTATUS: {word}\nthe premise is wrong")
            payload = self._cli("wait", rid, "--poll", "0.01")
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["worker_status"], want)
            self.assertIs(payload["blocked"], True)

    def test_done_partial_and_missing_status(self):
        self._save("run-done", report="STATUS: DONE\nall good")
        done = self._cli("wait", "run-done", "--poll", "0.01")
        self.assertEqual((done["worker_status"], done["blocked"]), ("done", False))
        self._save("run-partial", report="status: partial\nsome")
        partial = self._cli("wait", "run-partial", "--poll", "0.01")
        self.assertEqual((partial["worker_status"], partial["blocked"]), ("partial", False))
        self._save("run-none", report="no structured line here")
        none = self._cli("wait", "run-none", "--poll", "0.01")
        self.assertIsNone(none["worker_status"])
        self._save("run-nores")
        self.assertIsNone(self._cli("wait", "run-nores", "--poll", "0.01")["worker_status"])

    def test_supervisor_stub_status_is_not_a_worker_status(self):
        self._save("run-stub", outcome="runaway", report="STATUS: runaway (no output)\nnotes")
        payload = self._cli("wait", "run-stub", "--poll", "0.01")
        self.assertEqual(payload["status"], "runaway")
        self.assertIsNone(payload["worker_status"])

    def test_blocking_event_derives_blocked_worker_status(self):
        ev = [{"category": "blocker", "summary": "cannot proceed", "blocking": True}]
        self._save("run-ev", report="finished work", events=ev, events_rejected=0)
        payload = self._cli("wait", "run-ev", "--poll", "0.01")
        self.assertEqual(payload["worker_status"], "blocked")
        self.assertIs(payload["blocked"], True)
        self.assertEqual(payload["status"], "ok")

    def test_no_automatic_retry(self):
        self._save("run-noretry", report="STATUS: BLOCKED\nx")
        with mock.patch.object(supervisor, "spawn") as spawn:
            self._cli("wait", "run-noretry", "--poll", "0.01")
        spawn.assert_not_called()


class FullReportTests(_Base):
    def test_report_path_and_full_report_flag(self):
        long_report = "STATUS: DONE\n" + "é" * (wait_cmd.REPORT_MAX_CHARS + 500)
        self._save("run-full", report=long_report)
        payload = self._cli("wait", "run-full", "--poll", "0.01")
        self.assertIs(payload["report_truncated"], True)
        self.assertTrue(payload["report"].endswith("\n...[truncated]"))
        path = Path(payload["report_path"])
        self.assertEqual(path, state.runs_dir(self.repo) / "run-full.report.txt")
        self.assertEqual(path.read_bytes(), long_report.strip().encode("utf-8"))
        self.assertEqual([p.name for p in path.parent.glob(".*.tmp")], [])
        self.assertEqual(payload["worker_status"], "done")

        full = self._cli("wait", "run-full", "--poll", "0.01", "--full-report")
        self.assertEqual(full["report"], long_report.strip())
        self.assertIs(full["report_truncated"], False)
        self.assertEqual(full["report_path"], payload["report_path"])

    def test_short_report_has_path_and_no_truncation_flag_change(self):
        self._save("run-short", report="short")
        payload = self._cli("wait", "run-short", "--poll", "0.01")
        self.assertEqual(payload["report"], "short")
        self.assertNotIn("report_truncated", payload)
        self.assertEqual(Path(payload["report_path"]).read_text(), "short")

    def test_no_report_means_no_path(self):
        self._save("run-empty")
        payload = self._cli("wait", "run-empty", "--poll", "0.01")
        self.assertNotIn("report", payload)
        self.assertNotIn("report_path", payload)
        self.assertFalse((state.runs_dir(self.repo) / "run-empty.report.txt").exists())


class OutOfScopeTests(_Base):
    def _run_with_changes(self, run_id, scope_files, new_files):
        cfg = load_config(self.repo)
        wt, base = worktree.create(self.repo, cfg, run_id)
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for(run_id))
        (wt / "a.txt").write_text("a\n")
        (wt / "b.txt").write_text("b\n")
        (wt / "c.txt").write_text("c\n")
        self._save(run_id, worktree=str(wt), base_sha=base, scope_files=scope_files, new_files=new_files)

    def test_paths_outside_scope_and_new_files_are_listed(self):
        self._run_with_changes("run-scope", ["a.txt"], ["b.txt"])
        payload = self._cli("wait", "run-scope", "--poll", "0.01")
        self.assertEqual(sorted(payload["diff_stat"]["paths"]), ["a.txt", "b.txt", "c.txt"])
        self.assertEqual(payload["out_of_scope_paths"], ["c.txt"])

    def test_in_scope_only_is_empty_list(self):
        self._run_with_changes("run-inscope", ["a.txt", "b.txt", "c.txt"], [])
        self.assertEqual(self._cli("wait", "run-inscope", "--poll", "0.01")["out_of_scope_paths"], [])

    def test_no_declared_scope_omits_field(self):
        self._run_with_changes("run-noscope", [], [])
        self.assertNotIn("out_of_scope_paths", self._cli("wait", "run-noscope", "--poll", "0.01"))


class EvidenceEventTests(_Base):
    def _line(self, **kw):
        ev = {"category": "evidence", "summary": "42 tests passed", "blocking": False, "command": "python3 -m unittest"}
        ev.update(kw)
        return json.dumps(ev).encode()

    def test_valid_evidence_accepted(self):
        parsed = supervisor._parse_event_line(self._line())
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], {"category": "evidence", "summary": "42 tests passed", "blocking": False,
                                     "command": "python3 -m unittest"})

    def test_malformed_evidence_rejected(self):
        bad = [
            self._line(command=None), self._line(command=""), self._line(command="x" * 501),
            self._line(command="echo a\necho b"), self._line(command="echo a\rb"), self._line(command="a\x00b"),
            self._line(command="a\x1bb"), self._line(command="a b"), self._line(command=5), self._line(command="   "),
            self._line(blocking=True), self._line(summary="s" * 201),
            json.dumps({"category": "evidence", "summary": "x", "blocking": False}).encode(),
            json.dumps({"category": "note", "summary": "x", "blocking": False, "command": "ls"}).encode(),
        ]
        for raw in bad:
            self.assertIsInstance(supervisor._parse_event_line(raw), str, raw)
        self.assertIsNotNone(supervisor._parse_event_line(self._line(command="x" * 500)))

    def test_evidence_flows_through_read_run_events_and_wait(self):
        cfg = load_config(self.repo)
        wt, base = worktree.create(self.repo, cfg, "run-evid")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-evid"))
        (wt / ".ap-run").mkdir(exist_ok=True)
        (wt / ".ap-run" / "events.jsonl").write_bytes(self._line() + b"\n" + self._line(command="a\nb") + b"\n")
        events, rejected, reasons = supervisor.read_run_events(wt, never_send=[])
        self.assertEqual((len(events), rejected), (1, 1))
        self.assertEqual(events[0]["category"], "evidence")
        self._save("run-evid", worktree=str(wt), base_sha=base, events=events, events_rejected=rejected)
        payload = self._cli("wait", "run-evid", "--poll", "0.01")
        self.assertEqual(payload["events"][0]["command"], "python3 -m unittest")
        self.assertIs(payload["blocked"], False)


class CeilingBasisTests(_Base):
    def test_constant(self):
        self.assertEqual(tokens.CEILING_BASIS, "fresh+0.1*cache_read")

    def _fake(self):
        script = self.repo.parent / "fake_cache_heavy.py"
        script.write_text(f"""#!{sys.executable}
import json
usage = {{"input_tokens": 150000, "output_tokens": 50000, "cache_read_input_tokens": 17100000}}
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "s-cache", "model": "sonnet"}}), flush=True)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
                  "result": "STATUS: DONE", "session_id": "s-cache", "usage": usage}}), flush=True)
""")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    def test_cache_heavy_run_records_ceiling_used_and_basis(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\n[accounts]\nenabled = ["claude"]\n[limits]\ntokens_small = 10000000\n')
        cfg = load_config(self.repo)
        wt, base = worktree.create(self.repo, cfg, "run-cache")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-cache"))
        brief = state.state_dir(self.repo) / "briefs" / "run-cache.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("work")
        rec = state.RunRecord(run_id="run-cache", item_id="run-cache", executor="claude", model="sonnet", account="claude",
                              cls="small", worktree=str(wt), branch=worktree.branch_for("run-cache"), base_sha=base,
                              brief_path=str(brief), started=time.time(), effort="default")
        state.save_run(self.repo, rec)
        orig = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in orig.items()])
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_CLAUDE": str(self._fake()), "AP_POLL_S": "0.05"}):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-cache", poll_s=0.05)
        self.assertEqual(done.outcome, "ok")
        un = done.usage_norm
        self.assertEqual(un["total"], 17_300_000)
        self.assertEqual(un["ceiling"], 10_000_000.0)
        self.assertEqual(un["ceiling_used"], round(tokens.ceiling_tokens(un)))
        self.assertEqual(un["ceiling_used"], 1_910_000)
        self.assertEqual(un["ceiling_basis"], "fresh+0.1*cache_read")
        status = json.loads((wt / ".ap-run" / "status.json").read_text())
        self.assertEqual(status["ceiling"]["used"], 1_910_000.0)
        self.assertEqual(status["ceiling"]["ceiling_used"], 1_910_000)
        self.assertEqual(status["ceiling"]["ceiling_basis"], tokens.CEILING_BASIS)
        payload = self._cli("wait", "run-cache", "--poll", "0.01")
        self.assertEqual(payload["tokens"]["ceiling_basis"], tokens.CEILING_BASIS)
        self.assertEqual(payload["tokens"]["ceiling_used"], 1_910_000)
        self.assertLess(payload["tokens"]["ceiling_used"], payload["tokens"]["ceiling"])
        self.assertEqual(payload["worker_status"], "done")


class ReportFidelityTests(_Base):
    def test_leading_whitespace_preserved_in_report_path_and_full_report(self):
        raw = "  \n\tSTATUS: DONE\nleading whitespace body"
        self._save("run-lead-ws", report=raw)
        payload = self._cli("wait", "run-lead-ws", "--poll", "0.01")
        self.assertEqual(payload["report"], raw.strip())
        self.assertNotIn("report_truncated", payload)
        self.assertEqual(payload["worker_status"], "done")
        self.assertEqual(Path(payload["report_path"]).read_bytes(), raw.encode("utf-8"))

        full = self._cli("wait", "run-lead-ws", "--poll", "0.01", "--full-report")
        self.assertEqual(full["report"], raw)
        self.assertIs(full["report_truncated"], False)
        self.assertEqual(full["report_path"], payload["report_path"])
        self.assertEqual(Path(full["report_path"]).read_bytes(), raw.encode("utf-8"))

    def test_trailing_whitespace_preserved_in_report_path_and_full_report(self):
        raw = "STATUS: PARTIAL\ntrailing whitespace body  \n\t "
        self._save("run-trail-ws", report=raw)
        payload = self._cli("wait", "run-trail-ws", "--poll", "0.01")
        self.assertEqual(payload["report"], raw.strip())
        self.assertNotIn("report_truncated", payload)
        self.assertEqual(payload["worker_status"], "partial")
        self.assertEqual(Path(payload["report_path"]).read_bytes(), raw.encode("utf-8"))

        full = self._cli("wait", "run-trail-ws", "--poll", "0.01", "--full-report")
        self.assertEqual(full["report"], raw)
        self.assertIs(full["report_truncated"], False)
        self.assertEqual(full["report_path"], payload["report_path"])
        self.assertEqual(Path(full["report_path"]).read_bytes(), raw.encode("utf-8"))

    def test_whitespace_only_report_omitted_by_default_but_preserved_in_path_and_full_report(self):
        raw = "  \n\t \n"
        self._save("run-ws-only", report=raw)
        payload = self._cli("wait", "run-ws-only", "--poll", "0.01")
        self.assertNotIn("report", payload)
        self.assertNotIn("report_truncated", payload)
        self.assertIsNone(payload["worker_status"])
        self.assertEqual(Path(payload["report_path"]).read_bytes(), raw.encode("utf-8"))

        full = self._cli("wait", "run-ws-only", "--poll", "0.01", "--full-report")
        self.assertEqual(full["report"], raw)
        self.assertIs(full["report_truncated"], False)
        self.assertEqual(full["report_path"], payload["report_path"])
        self.assertEqual(Path(full["report_path"]).read_bytes(), raw.encode("utf-8"))

    def test_long_report_with_surrounding_whitespace_preserves_exact_text_and_keeps_default_truncation(self):
        raw = " \n\tSTATUS: BLOCKED\n" + "é" * (wait_cmd.REPORT_MAX_CHARS + 200) + "\n\t "
        self._save("run-long-ws", report=raw)
        payload = self._cli("wait", "run-long-ws", "--poll", "0.01")
        self.assertEqual(payload["report"], raw.strip()[:wait_cmd.REPORT_MAX_CHARS] + "\n...[truncated]")
        self.assertIs(payload["report_truncated"], True)
        self.assertEqual(payload["worker_status"], "blocked")
        self.assertIs(payload["blocked"], True)
        self.assertEqual(Path(payload["report_path"]).read_bytes(), raw.encode("utf-8"))

        full = self._cli("wait", "run-long-ws", "--poll", "0.01", "--full-report")
        self.assertEqual(full["report"], raw)
        self.assertIs(full["report_truncated"], False)
        self.assertEqual(full["report_path"], payload["report_path"])
        self.assertEqual(Path(full["report_path"]).read_bytes(), raw.encode("utf-8"))

class AttentionCoverageTests(_Base):
    def test_attention_and_order(self):
        evidence = [{'category': 'evidence', 'summary': 'verified', 'blocking': False, 'command': 'check'}]
        for status, expected in [('done', []), ('partial', ['no_evidence', 'worker_partial']),
                                 ('blocked', ['worker_blocked']), ('stale_premise', ['worker_stale_premise']),
                                 ('needs_source', ['worker_needs_source']), (None, ['no_status_line'])]:
            with self.subTest(status=status):
                rid = 'run-' + (status or 'missing')
                self._save(rid, report='STATUS: ' + status if status else '', events=evidence if status == 'done' else [])
                payload = self._cli('wait', rid)
                self.assertEqual(list(payload)[:5], ['run_id', 'item_id', 'worker_status', 'attention', 'status'])
                self.assertEqual(payload['attention'], expected)
                self.assertEqual(payload['evidence_events'], int(status == 'done'))

    def test_rejected_scope_and_snapshot_attention(self):
        wt = self.repo / 'test-worktree'
        wt.mkdir()
        self._save('run-flags', report='STATUS: DONE', worktree=str(wt), scope_files=['allowed'],
                   events_rejected=1, events_rejected_reasons=[{'line': 1, 'reason': 'bad_json'}])
        with mock.patch.object(worktree, 'snapshot', side_effect=RuntimeError('failed')), \
             mock.patch.object(worktree, 'diff_stat', return_value={'files': 1, 'insertions': 0, 'deletions': 0, 'paths': ['other']}):
            payload = self._cli('wait', 'run-flags')
        self.assertEqual(payload['attention'], ['events_rejected', 'no_evidence', 'out_of_scope', 'snapshot_failed'])
