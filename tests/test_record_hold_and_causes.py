"""Held run state, granular package rework causes and gate provenance for `aa record`."""
import contextlib
import io
import json
import tempfile
from pathlib import Path

from agent_pipeline import cli, state
from agent_pipeline.commands import record
from agent_pipeline.config import load_config
from agent_pipeline.scoring.log import read_log
from agent_pipeline.status import format_compact, status
from tests.helpers import HermeticTestCase, copy_repo, git


class RecordHoldTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = copy_repo(self.tmp)

    def _cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(["--repo", str(self.repo), *args])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def _exited(self, run_id="r1", with_worktree=False, **kw):
        wt, branch = "", ""
        if with_worktree:
            wt, branch = self.tmp / f"wt-{run_id}", f"task/{run_id}"
            git(self.repo, "worktree", "add", "-b", branch, str(wt))
        rec = state.RunRecord(run_id=run_id, item_id="AP-1", state="exited", outcome="ok",
                              worktree=str(wt) if wt else "", branch=branch, started=1.0, **kw)
        state.save_run(self.repo, rec)
        return rec

    def test_causes_constants(self):
        self.assertEqual(record.REWORK_CAUSES, ("package", "stale_premise", "package_verify", "package_scope",
                                                "model", "environment", "other"))
        self.assertEqual(record.PACKAGE_CAUSES, ("package", "stale_premise", "package_verify", "package_scope"))

    def test_each_package_cause_with_subtag(self):
        for i, cause in enumerate(record.PACKAGE_CAUSES):
            rec = self._exited(f"c{i}")
            code, _, err = self._cli("record", rec.run_id, "--outcome", "rework", "--cause", cause,
                                     "--subtag", f"tag_{i}-x")
            self.assertEqual(code, 0, err)
            cur = state.load_run(self.repo, rec.run_id)
            self.assertEqual((cur.cause, cur.subtag), (cause, f"tag_{i}-x"))
            event = [e for e in read_log(self.repo) if e["run_id"] == rec.run_id][-1]
            self.assertEqual((event["cause"], event["subtag"]), (cause, f"tag_{i}-x"))

    def test_bad_subtag_rejected(self):
        rec = self._exited()
        for bad in ("Bad Tag", "UP", "x" * 33, ""):
            code, _, _ = self._cli("record", rec.run_id, "--outcome", "rework", "--cause", "package", "--subtag", bad)
            self.assertEqual(code, 2, bad)
        self.assertEqual(state.load_run(self.repo, rec.run_id).state, "exited")

    def test_outcome_and_hold_mutually_exclusive(self):
        rec = self._exited()
        self.assertEqual(self._cli("record", rec.run_id, "--outcome", "landed", "--hold", "x")[0], 2)
        self.assertEqual(self._cli("record", rec.run_id)[0], 2)
        self.assertEqual(state.load_run(self.repo, rec.run_id).state, "exited")

    def test_hold_reason_validation(self):
        rec = self._exited()
        for bad in ("", "  ", "a\nb", "x" * 201):
            self.assertEqual(self._cli("record", rec.run_id, "--hold", bad)[0], 2, repr(bad))
        self.assertEqual(state.load_run(self.repo, rec.run_id).state, "exited")

    def test_hold_then_update_then_land(self):
        rec = self._exited(with_worktree=True)
        code, out, err = self._cli("record", rec.run_id, "--hold", "waiting on CI", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertFalse(payload["cleaned"])
        cur = state.load_run(self.repo, rec.run_id)
        self.assertEqual((cur.state, cur.hold_reason), ("held", "waiting on CI"))
        self.assertTrue(Path(cur.worktree).is_dir())
        self.assertIn("task/r1", git(self.repo, "branch", "--list", "task/r1"))
        ev = [e for e in read_log(self.repo) if e["event"] == "held"]
        self.assertEqual(ev[0]["hold_reason"], "waiting on CI")

        self.assertEqual(self._cli("record", rec.run_id, "--hold", "stacked on AP-2")[0], 0)
        self.assertEqual(state.load_run(self.repo, rec.run_id).hold_reason, "stacked on AP-2")
        self.assertEqual(len([e for e in read_log(self.repo) if e["event"] == "held"]), 2)

        code, out, err = self._cli("record", rec.run_id, "--outcome", "landed", "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["cleaned"])
        cur = state.load_run(self.repo, rec.run_id)
        self.assertEqual(cur.state, "landed")
        self.assertFalse(Path(rec.worktree).exists())

    def test_status_separates_held_and_wait_stays_idle(self):
        self._exited("pend")
        held = self._exited("hold")
        self.assertEqual(self._cli("record", held.run_id, "--hold", "owner review")[0], 0)
        self.assertEqual([r.run_id for r in state.pending_record(self.repo)], ["pend"])
        self.assertEqual([r.run_id for r in state.held_runs(self.repo)], ["hold"])
        st = status(self.repo, load_config(self.repo, allow_missing=True))
        self.assertEqual([r["run_id"] for r in st["pending_record"]], ["pend"])
        row, = st["held"]
        self.assertEqual((row["run_id"], row["hold_reason"]), ("hold", "owner review"))
        self.assertIn("age_s", row)
        self.assertIn("held=1", format_compact(st))
        code, out, _ = self._cli("status", "--json")
        self.assertEqual(json.loads(out)["held"][0]["hold_reason"], "owner review")

        self.assertEqual(self._cli("record", "pend", "--outcome", "abandoned")[0], 0)
        code, out, _ = self._cli("wait", "--next", "--timeout", "1", "--poll", "0.05")
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out.splitlines()[-1])["status"], "idle")

    def test_hold_refused_on_terminal_and_live(self):
        for st_name in ("landed", "rework", "abandoned"):
            rec = self._exited(f"t-{st_name}")
            rec.state = rec.outcome = st_name
            state.save_run(self.repo, rec)
            code, _, err = self._cli("record", rec.run_id, "--hold", "nope")
            self.assertEqual(code, 2, err)
            self.assertEqual(state.load_run(self.repo, rec.run_id).state, st_name)
        live = state.RunRecord(run_id="live", state="running", started=__import__("time").time())
        state.save_run(self.repo, live)
        self.assertEqual(self._cli("record", "live", "--hold", "nope")[0], 2)
        self.assertEqual(self._cli("record", "live", "--hold", "nope", "--stop")[0], 2)
        self.assertEqual(state.load_run(self.repo, "live").state, "running")

    def test_gate_provenance(self):
        a, b = self._exited("ga"), self._exited("gb")
        code, _, err = self._cli("record", a.run_id, "--hold", "remote gate", "--gate-status", "remote_pass",
                                 "--gate-note", "ci run 42")
        self.assertEqual(code, 0, err)
        cur = state.load_run(self.repo, a.run_id)
        self.assertEqual((cur.gate_status, cur.gate_note), ("remote_pass", "ci run 42"))
        ev = [e for e in read_log(self.repo) if e["event"] == "held"][0]
        self.assertEqual((ev["gate_status"], ev["gate_note"]), ("remote_pass", "ci run 42"))
        code, _, err = self._cli("record", b.run_id, "--outcome", "rework", "--cause", "package_verify",
                                 "--gate-status", "remote_fail", "--gate-note", "lint failed")
        self.assertEqual(code, 0, err)
        ev = [e for e in read_log(self.repo) if e["event"] == "rework"][0]
        self.assertEqual((ev["gate_status"], ev["gate_note"]), ("remote_fail", "lint failed"))
        self.assertEqual(state.load_run(self.repo, b.run_id).gate_status, "remote_fail")
        self.assertEqual(self._cli("record", a.run_id, "--hold", "x", "--gate-status", "bogus")[0], 2)
        self.assertEqual(self._cli("record", a.run_id, "--hold", "x", "--gate-note", "n" * 201)[0], 2)
