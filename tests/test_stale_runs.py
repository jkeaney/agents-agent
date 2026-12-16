"""Three architecture-review faults, reproduced first with a failing test apiece:
(a) a reused/mismatched supervisor pid must not keep a dead run `running` forever, while a
    supervisor pid whose fingerprint cannot be read stays live (unreadable is not dead);
(b) `settle_orphan` kills the whole group only once its leader verifiably belongs to this run;
    when the leader is gone but members survive, or the group cannot be verified at all,
    nothing is signalled - a survivor is only named in a note (and, for a still-"running"
    record, in an `ap doctor` finding with the exact `kill` command to run by hand);
(c) the supervisor's stdout reader must cap a newline-less worker line in bytes, must not feed
    a truncated prefix to event parsing, and normalises every line ending (LF, CRLF, bare CR)
    to a single LF before parsing.
A pid's identity is compared on values that a clock step cannot move."""
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_pipeline import state, status, supervisor, worktree
from agent_pipeline.config import load_config
from agent_pipeline.commands import record as record_cmd
from agent_pipeline.commands import wait as wait_cmd
from tests.helpers import HermeticTestCase, copy_repo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI_TIMEOUT_S = 30.0


def _is_dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    except OSError:
        return False
    return out.startswith("Z")


def _poll_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (value := predicate()):
            return value
        time.sleep(interval)
    return predicate()


class StaleSupervisorPidTests(HermeticTestCase):
    """(a) a pid whose fingerprint does not match the recorded one is dead; a pid whose
    fingerprint cannot be read is still alive."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def _save_mismatched(self, run_id: str) -> state.RunRecord:
        # os.getpid() is a live process (this test), but the fingerprint recorded for it
        # does not match - the same situation a reboot or pid reuse would produce. Built from
        # this platform's own fingerprint (not a hardcoded macOS shape) with its start
        # identifier altered, so the comparison is a genuine MISMATCH on every platform.
        fp = dict(state.pid_fingerprint(os.getpid()) or {})
        fp["start_us"] = [v + 1 for v in (fp.get("start_us") or [1])]
        fp["command"] = "not-this-process"
        rec = state.RunRecord(
            run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max",
            state="running", supervisor_pid=os.getpid(),
            supervisor_fingerprint=fp,
            started=time.time(),
        )
        state.save_run(self.repo, rec)
        return rec

    def _ap(self, *argv: str) -> subprocess.CompletedProcess:
        """Run the real `ap` CLI in a subprocess, under a timeout so a regression fails
        the test instead of hanging the suite."""
        env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT)}
        return subprocess.run([sys.executable, "-m", "agent_pipeline.cli", "--repo", str(self.repo), *argv],
                              capture_output=True, text=True, timeout=CLI_TIMEOUT_S, env=env, cwd=str(PROJECT_ROOT))

    def test_status_treats_mismatched_fingerprint_as_dead(self):
        self._save_mismatched("run-stale-status")
        cfg = load_config(self.repo, allow_missing=True)
        st = status.status(self.repo, cfg)
        self.assertEqual(st["in_flight"], [])
        self.assertIn("run-stale-status", st["orphans"])

    def test_ap_wait_returns_instead_of_hanging_on_mismatched_fingerprint(self):
        self._save_mismatched("run-stale-wait")
        res = self._ap("wait", "run-stale-wait", "--poll", "0.05")
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(payload["run_id"], "run-stale-wait")
        self.assertEqual(payload["status"], "orphaned")
        self.assertIsNone(payload["snapshot"])
        self.assertEqual(payload.get("snapshot_absent"), "no_worktree")
        self.assertIsNone(payload["tokens"])
        self.assertTrue((payload.get("report") or "").startswith("STATUS:"), payload.get("report"))
        rec = state.load_run(self.repo, "run-stale-wait")
        self.assertEqual((rec.state, rec.outcome), ("failed", "orphaned"))

    def test_doctor_fix_sweeps_a_run_with_mismatched_fingerprint(self):
        self._save_mismatched("run-stale-doctor")
        cfg = load_config(self.repo, allow_missing=True)
        findings = status.diagnose(self.repo, cfg, fix=True)
        self.assertTrue(any("run-stale-doctor" in f.text and f.state == "fixed" for f in findings), findings)
        self.assertEqual(state.load_run(self.repo, "run-stale-doctor").outcome, "orphaned")

    def test_record_does_not_treat_a_mismatched_pid_as_live(self):
        rec = self._save_mismatched("run-stale-record")
        self.assertFalse(record_cmd._is_live(rec))

    def test_matching_fingerprint_is_still_alive(self):
        rec = state.RunRecord(
            run_id="run-alive", item_id="run-alive", executor="qwen", model="qwen4-max",
            state="running", supervisor_pid=os.getpid(),
            supervisor_fingerprint=state.pid_fingerprint(os.getpid()), started=time.time(),
        )
        state.save_run(self.repo, rec)
        self.assertTrue(state.supervisor_alive(rec))

    def test_unreadable_fingerprint_keeps_the_run_live(self):
        """A `ps` timeout or an unreadable start id means "unknown", never "dead": it must not
        let `ap record` reclaim the worktree or `ap wait` settle the run as orphaned."""
        rec = self._save_mismatched("run-unknown-fp")
        with mock.patch.object(state, "pid_fingerprint", return_value=None):
            self.assertEqual(state.fingerprint_status(rec.supervisor_fingerprint, rec.supervisor_pid),
                             state.UNKNOWN)
            self.assertTrue(state.supervisor_alive(rec))
            self.assertTrue(record_cmd._is_live(rec))
            self.assertEqual(supervisor.find_orphans(self.repo), [])
        self.assertEqual(state.load_run(self.repo, "run-unknown-fp").state, "running")

    def test_a_clock_step_does_not_mark_a_live_supervisor_dead(self):
        """On Linux a pid's start time is a count of ticks since boot; resolving it to a
        wall-clock instant means a clock step changes the answer. Identity is compared on the
        boot id and the raw start id, which a clock step cannot move."""
        recorded = {"boot_id": "boot-1", "start_us": [4242], "lstart": 1_700_000_000, "command": "python3"}
        stepped = {**recorded, "lstart": 1_700_003_600}
        with mock.patch.object(state, "pid_fingerprint", return_value=stepped):
            self.assertEqual(state.fingerprint_status(recorded, os.getpid()), state.MATCH)
        after_reboot = {**recorded, "boot_id": "boot-2"}
        with mock.patch.object(state, "pid_fingerprint", return_value=after_reboot):
            self.assertEqual(state.fingerprint_status(recorded, os.getpid()), state.MISMATCH)
        restarted = {**recorded, "start_us": [4243]}
        with mock.patch.object(state, "pid_fingerprint", return_value=restarted):
            self.assertEqual(state.fingerprint_status(recorded, os.getpid()), state.MISMATCH)

    def test_a_fingerprint_with_nothing_comparable_is_unknown(self):
        """Neither boot id nor start id can be read back: unknown, never dead."""
        recorded = {"boot_id": "boot-1", "start_us": [4242]}
        with mock.patch.object(state, "pid_fingerprint", return_value={"command": "python3"}):
            self.assertEqual(state.fingerprint_status(recorded, os.getpid()), state.UNKNOWN)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc start ids")
    def test_linux_fingerprint_carries_a_boot_id_and_no_wall_clock_start(self):
        fp = state.pid_fingerprint(os.getpid())
        self.assertIsNotNone(fp)
        self.assertTrue(fp.get("boot_id"), fp)
        self.assertIsNone(fp.get("lstart"), fp)
        self.assertEqual(state.fingerprint_status(fp, os.getpid()), state.MATCH)

    def test_spawn_fingerprints_the_supervisor_before_the_handshake(self):
        """A supervisor that dies before it can hand shake is identified only by what `spawn`
        recorded, so the pid and its fingerprint must be written together; otherwise a pid
        reused by an unrelated live process keeps the run `running` for ever."""
        rec = state.RunRecord(
            run_id="run-spawn-fp", item_id="run-spawn-fp", executor="qwen", model="qwen4-max",
            state="starting", worktree="", brief_path=str(self.repo / "missing-brief.md"),
            started=time.time(),
        )
        state.save_run(self.repo, rec)
        seen = []
        real_patch = supervisor.patch_run

        def spy(repo, record, fields=state.SUPERVISOR_FIELDS, **kw):
            seen.append((tuple(fields), record.supervisor_pid, record.supervisor_fingerprint))
            return real_patch(repo, record, fields, **kw)

        with mock.patch.object(supervisor, "patch_run", spy):
            supervisor.spawn(self.repo, rec)
        child = supervisor._CHILDREN.get(rec.supervisor_pid)
        if child is not None:
            child.wait(timeout=CLI_TIMEOUT_S)
        fields, pid, fingerprint = seen[0]
        self.assertEqual(fields, ("supervisor_pid", "supervisor_fingerprint", "host"), seen)
        self.assertEqual(pid, rec.supervisor_pid)
        self.assertIsNotNone(fingerprint, "spawn recorded a pid it cannot tell apart from a reused one")

        # The supervisor is gone; its pid now "belongs" to this live test process.
        reused = state.RunRecord(
            run_id="run-spawn-fp", item_id="run-spawn-fp", executor="qwen", model="qwen4-max",
            state="running", supervisor_pid=os.getpid(), supervisor_fingerprint=fingerprint,
            started=time.time(),
        )
        state.save_run(self.repo, reused)
        self.assertFalse(state.supervisor_alive(reused))
        self.assertIn("run-spawn-fp", supervisor.find_orphans(self.repo))

    def test_record_with_no_fingerprint_keeps_todays_pid_only_liveness(self):
        rec = state.RunRecord(
            run_id="run-legacy", item_id="run-legacy", executor="qwen", model="qwen4-max",
            state="running", supervisor_pid=os.getpid(), started=time.time(),
        )
        state.save_run(self.repo, rec)
        self.assertEqual(state.fingerprint_status(None, os.getpid()), state.MATCH)
        self.assertTrue(state.supervisor_alive(rec))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc fallback behaviour")
    def test_linux_unreadable_proc_never_falls_back_to_wall_clock_ps(self):
        """A failed `/proc` read is unknown, never resolved through `ps`'s wall-clock start
        time: that fallback is what let a clock step masquerade as a different process."""
        with mock.patch.object(state, "_linux_pid_fingerprint", return_value=None), \
             mock.patch.object(state, "_ps_pid_fingerprint") as ps_fp:
            self.assertIsNone(state.pid_fingerprint(os.getpid()))
            ps_fp.assert_not_called()

    def test_settle_orphan_does_not_orphan_a_run_whose_supervisor_is_still_alive(self):
        """The record settle_orphan acts on is reloaded fresh; if that fresh read shows a live
        supervisor, nothing is orphaned, closing the race where a stale caller saw it dead."""
        rec = state.RunRecord(
            run_id="run-recheck-alive", item_id="run-recheck-alive", executor="qwen", model="qwen4-max",
            state="running", supervisor_pid=os.getpid(),
            supervisor_fingerprint=state.pid_fingerprint(os.getpid()), started=time.time(),
        )
        state.save_run(self.repo, rec)
        done = supervisor.settle_orphan(self.repo, "run-recheck-alive")
        self.assertEqual(done.state, "running")
        self.assertIsNone(done.outcome)

    def test_wait_keeps_polling_when_settle_orphan_leaves_the_record_live(self):
        """If a supervisor is published between `ap wait`'s first read and `settle_orphan`'s
        own reload, `settle_orphan` correctly leaves the record alone (still "running"); `ap
        wait` must not finalise that still-live record, just keep polling under the deadline."""
        rec = state.RunRecord(
            run_id="run-race-wait", item_id="run-race-wait", executor="qwen", model="qwen4-max",
            state="running", supervisor_pid=os.getpid(), started=time.time(),
        )
        state.save_run(self.repo, rec)
        with mock.patch.object(state, "supervisor_alive", return_value=False), \
             mock.patch.object(supervisor, "settle_orphan", return_value=rec) as settle:
            rc = wait_cmd._wait_one(self.repo, "run-race-wait", 0.01, time.monotonic() + 0.1)
        self.assertEqual(rc, 3, "a still-running record was finalised instead of re-polled")
        self.assertGreaterEqual(settle.call_count, 1)
        self.assertEqual(state.load_run(self.repo, "run-race-wait").state, "running")


class OrphanGroupKillTests(HermeticTestCase):
    """(b) settle_orphan kills the whole group only once the leader verifies as this run's own;
    a leaderless group's surviving members are never signalled, only reported by pid - in a
    note on the settled record, and in an `ap doctor` finding with the exact `kill` command."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self.scratch = Path(tmp.name)

    def _write_script(self, name: str, body: str) -> Path:
        script = self.scratch / name
        script.write_text(body)
        return script

    def _group_with_gone_leader(self, name: str) -> tuple[int, int, dict | None]:
        """Start a leader in its own group that spawns a long-lived child and exits.
        Returns (pgid, member pid, the leader's fingerprint taken while it was alive)."""
        pidfile = self.scratch / f"{name}.pid"
        leader = self._write_script(f"{name}.py", f"""
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
open({str(pidfile)!r}, "w").write(str(child.pid))
time.sleep(0.3)
""")
        proc = subprocess.Popen([sys.executable, str(leader)], start_new_session=True)
        argv = [sys.executable, str(leader)]
        fp = supervisor.group_fingerprint(proc.pid, argv)
        for _ in range(50):
            if fp is not None or proc.poll() is not None:
                break
            time.sleep(0.02)
            fp = supervisor.group_fingerprint(proc.pid, argv)
        self.assertIsNotNone(fp, "could not fingerprint the leader while it was alive")
        proc.wait()  # reap the leader so it is truly gone, not a lingering zombie
        self.assertTrue(_poll_until(lambda: _is_dead(proc.pid), timeout=5.0), "leader did not exit")
        member_pid = int(_poll_until(lambda: pidfile.read_text() if pidfile.exists() and pidfile.read_text() else None, timeout=5.0))
        self.addCleanup(lambda: (os.kill(member_pid, 9) if not _is_dead(member_pid) else None))
        self.assertFalse(_is_dead(member_pid), "member exited before the test could observe it")
        return proc.pid, member_pid, fp

    def test_surviving_member_of_a_gone_leader_is_not_signalled_but_named_in_the_note(self):
        run_id = "run-orphan-members"
        pgid, member_pid, fp = self._group_with_gone_leader("leader")

        rec = state.RunRecord(
            run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max",
            state="running", pgid=pgid, pgid_fingerprint=fp, started=time.time(),
        )
        state.save_run(self.repo, rec)

        done = supervisor.settle_orphan(self.repo, run_id)

        self.assertEqual(done.outcome, "orphaned")
        self.assertFalse(_is_dead(member_pid), "a surviving group member was signalled")
        self.assertTrue(any(str(pgid) in n and str(member_pid) in n for n in (done.notes or [])), done.notes)

    def test_doctor_names_the_surviving_pid_with_a_kill_command(self):
        run_id = "run-orphan-doctor"
        pgid, member_pid, fp = self._group_with_gone_leader("doctor")

        rec = state.RunRecord(
            run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max",
            state="running", pgid=pgid, pgid_fingerprint=fp, started=time.time(),
        )
        state.save_run(self.repo, rec)

        cfg = load_config(self.repo, allow_missing=True)
        findings = status.diagnose(self.repo, cfg, fix=False)

        self.assertFalse(_is_dead(member_pid), "ap doctor signalled a surviving group member")
        match = next((f for f in findings if str(member_pid) in f.text), None)
        self.assertIsNotNone(match, [f.text for f in findings])
        self.assertIn(f"kill -9 {member_pid}", match.text)
        self.assertEqual(match.state, "info")

    def test_group_failing_ownership_check_is_not_signalled(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(lambda: (os.kill(proc.pid, 9) if not _is_dead(proc.pid) else None, proc.wait()))

        bad_fingerprint = {"lstart": 1, "start_us": [1, 0], "command": "bogus"}
        rec = state.RunRecord(
            run_id="run-orphan-mismatch", item_id="run-orphan-mismatch", executor="qwen", model="qwen4-max",
            state="running", pgid=proc.pid, pgid_fingerprint=bad_fingerprint, started=time.time(),
        )
        state.save_run(self.repo, rec)

        done = supervisor.settle_orphan(self.repo, "run-orphan-mismatch")

        self.assertEqual(done.outcome, "orphaned")
        self.assertTrue(any("kill_skipped" in n or "skipped" in n for n in (done.notes or [])), done.notes)
        self.assertFalse(_is_dead(proc.pid), "group that failed ownership verification was signalled anyway")

    def _group_with_alive_leader(self, name: str) -> int:
        """A leader that stays alive with one child, in its own group. Used to reproduce the
        "unrelated group reusing the pgid" case: the leader is alive, but verification fails."""
        script = self._write_script(f"{name}.py", """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
time.sleep(30)
""")
        proc = subprocess.Popen([sys.executable, str(script)], start_new_session=True)
        self.addCleanup(lambda: (os.killpg(proc.pid, 9) if not _is_dead(proc.pid) else None))
        return proc.pid

    def test_doctor_reports_a_terminal_runs_surviving_members_before_clearing_pgid(self):
        """`ap wait` has already settled a leaderless run as failed; its group still has a
        surviving member. `ap doctor` must name it (with the manual kill command) and must
        not clear the pgid, in both report-only and `--fix` mode."""
        run_id = "run-orphan-terminal"
        pgid, member_pid, fp = self._group_with_gone_leader("term-leader")
        rec = state.RunRecord(
            run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max",
            state="failed", outcome="orphaned", pgid=pgid, pgid_fingerprint=fp, started=time.time(),
        )
        state.save_run(self.repo, rec)
        cfg = load_config(self.repo, allow_missing=True)

        findings = status.diagnose(self.repo, cfg, fix=False)
        match = next((f for f in findings if str(member_pid) in f.text), None)
        self.assertIsNotNone(match, [f.text for f in findings])
        self.assertIn(f"kill -9 {member_pid}", match.text)
        self.assertEqual(state.load_run(self.repo, run_id).pgid, pgid, "pgid was cleared before being reported")

        findings = status.diagnose(self.repo, cfg, fix=True)
        match = next((f for f in findings if str(member_pid) in f.text), None)
        self.assertIsNotNone(match, [f.text for f in findings])
        self.assertIn(f"kill -9 {member_pid}", match.text)
        self.assertFalse(_is_dead(member_pid), "a surviving group member was signalled")
        self.assertEqual(state.load_run(self.repo, run_id).pgid, pgid, "--fix cleared a pgid that still has members")

    def test_doctor_names_no_kill_command_when_the_leader_is_alive_but_unverified(self):
        """The group's leader is alive (an unrelated program reusing the pgid), so its
        verification fails for a reason other than the leader being gone. `ap doctor` must not
        suggest killing that program's members."""
        run_id = "run-orphan-alive-leader"
        pgid = self._group_with_alive_leader("alive-leader")
        bad_fingerprint = {"lstart": 1, "start_us": [1, 0], "command": "bogus"}
        rec = state.RunRecord(
            run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max",
            state="running", pgid=pgid, pgid_fingerprint=bad_fingerprint, started=time.time(),
        )
        state.save_run(self.repo, rec)
        cfg = load_config(self.repo, allow_missing=True)

        findings = status.diagnose(self.repo, cfg, fix=False)

        match = next((f for f in findings if str(pgid) in f.text), None)
        self.assertIsNotNone(match, [f.text for f in findings])
        self.assertNotIn("kill -9", match.text)
        self.assertFalse(_is_dead(pgid), "doctor signalled a leader it could not verify")

    def test_terminal_run_with_a_live_verified_group_says_fix_kills_it_not_unverified(self):
        """A terminal run whose group leader is alive and verifies as this run's own: without
        --fix, doctor must say `--fix` kills the group, and must not call it unverified."""
        script = self._write_script("verified-live.py", """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
time.sleep(30)
""")
        proc = subprocess.Popen([sys.executable, str(script)], start_new_session=True)
        self.addCleanup(lambda: (os.killpg(proc.pid, 9) if not _is_dead(proc.pid) else None, proc.wait()))
        argv = [sys.executable, str(script)]
        fp = _poll_until(lambda: supervisor.group_fingerprint(proc.pid, argv), timeout=5.0)
        self.assertIsNotNone(fp, "could not fingerprint the live leader")
        run_id = "run-terminal-live-verified"
        rec = state.RunRecord(
            run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max",
            state="failed", outcome="orphaned", pgid=proc.pid, pgid_fingerprint=fp, started=time.time(),
        )
        state.save_run(self.repo, rec)
        cfg = load_config(self.repo, allow_missing=True)

        findings = status.diagnose(self.repo, cfg, fix=False)

        match = next((f for f in findings if str(proc.pid) in f.text), None)
        self.assertIsNotNone(match, [f.text for f in findings])
        self.assertIn("--fix", match.text)
        self.assertNotIn("unverified", match.text)
        self.assertNotIn("kill -9", match.text)
        self.assertFalse(_is_dead(proc.pid), "doctor without --fix signalled the group")


class ReaderLineCapTests(HermeticTestCase):
    """(c) a worker line longer than supervisor.MAX_LINE_BYTES is capped in bytes on read,
    counted, and never handed to event parsing."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self.scratch = Path(tmp.name)

    def test_reader_caps_a_newline_less_line_without_growing_memory(self):
        size = 50 * 1024 * 1024
        run = supervisor._Run(self.repo, "run-cap-unit")
        run.proc = subprocess.Popen(
            [sys.executable, "-c", f"import sys; sys.stdout.write('A' * {size}); sys.stdout.flush()"],
            stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        )
        appended, dropped = [], []

        class _Recorder:
            abort_reason = None
            def append(self, line):
                appended.append(len(line))
                return False
            def note_truncated(self, nbytes):
                dropped.append(nbytes)

        run.lines = _Recorder()
        tracemalloc.start()
        try:
            run._reader()
            peak = tracemalloc.get_traced_memory()[1]
            self.assertEqual(run.proc.wait(timeout=5.0), 0)
        finally:
            tracemalloc.stop()
            run.proc.stdout.close()

        self.assertEqual(appended, [], "an oversized line was handed to event parsing")
        self.assertEqual(dropped, [size])
        self.assertLess(peak, 8 * supervisor.MAX_LINE_BYTES, f"reader peaked at {peak} bytes")

    def test_truncated_line_with_a_complete_result_prefix_is_not_a_result(self):
        """The first MB of this line is, on its own, valid result JSON (the padding is
        whitespace, which `json.loads` ignores). Parsing a truncated prefix would record a
        result the worker never finished, so the prefix must never reach the parser."""
        result = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                             "result": "all done", "session_id": "s1"})
        prefix = (result + " " * supervisor.MAX_LINE_BYTES).encode()[:supervisor.MAX_LINE_BYTES]
        self.assertIsInstance(json.loads(prefix.decode()), dict, "prefix is not the hazard this test claims")
        stream = io.BytesIO(result.encode() + b" " * (3 * supervisor.MAX_LINE_BYTES)
                            + b'\n{"type":"system","subtype":"init","session_id":"s2"}\n')

        buf = supervisor._LineBuffer("qwen")
        results = [buf.append(line) if line is not None else buf.note_truncated(n)
                   for line, n in supervisor.capped_lines(stream)]

        self.assertEqual(buf.truncated, 1)
        self.assertNotIn(True, results, "a truncated line was treated as a result")
        self.assertIsNone(buf.acc.result)
        self.assertEqual(buf.events_seen, 1, "the line after the truncated one must still parse")
        self.assertEqual(buf.acc.session, "s2")
        self.assertTrue(any("dropped an output line" in r for r in buf.acc.raw), buf.acc.raw)

    def test_a_utf8_character_is_never_split_by_the_cap(self):
        line = ("é" * supervisor.MAX_LINE_BYTES).encode() + b"\n" + "café\n".encode()
        texts = [text for text, _ in supervisor.capped_lines(io.BytesIO(line))]
        self.assertEqual(texts, [None, "café\n"])
        self.assertNotIn("�", "".join(t for t in texts if t))

    def test_an_oversized_cr_terminated_line_does_not_swallow_the_next_line(self):
        """A text reader ends a line on a bare CR, so a CR-terminated oversized line must be
        dropped on its own: capping on LF alone would eat the valid line that follows it."""
        result = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                             "result": "all done", "session_id": "s9"})
        oversized = b"X" * (2 * supervisor.MAX_LINE_BYTES)
        stream = io.BytesIO(oversized + b"\r" + result.encode() + b"\n")

        buf = supervisor._LineBuffer("qwen")
        results = [buf.append(line) if line is not None else buf.note_truncated(n)
                   for line, n in supervisor.capped_lines(stream)]

        self.assertEqual(buf.truncated, 1)
        self.assertIn(True, results, "the result line after an oversized CR-terminated line was lost")
        self.assertIsNotNone(buf.acc.result)
        self.assertEqual(buf.events_seen, 1)

    def test_lines_end_on_lf_crlf_or_a_bare_cr_normalised_to_a_single_lf(self):
        texts = [text for text, _ in supervisor.capped_lines(io.BytesIO(b'{"a":1}\n{"b":2}\r\n{"c":3}\r'))]
        self.assertEqual(texts, ['{"a":1}\n', '{"b":2}\n', '{"c":3}\n'])

    def test_a_crlf_split_across_two_reads_is_one_normalised_line_ending(self):
        class _Chunks:
            def __init__(self, chunks): self.chunks = list(chunks)
            def read1(self, _size): return self.chunks.pop(0) if self.chunks else b""

        texts = [text for text, _ in supervisor.capped_lines(_Chunks([b'{"a":1}\r', b'\n{"b":2}\n']))]
        self.assertEqual(texts, ['{"a":1}\n', '{"b":2}\n'])

    def test_an_unterminated_final_line_of_exactly_the_cap_is_kept(self):
        payload = b"Z" * supervisor.MAX_LINE_BYTES
        self.assertEqual(list(supervisor.capped_lines(io.BytesIO(payload))), [(payload.decode(), 0)])
        over = b"Z" * (supervisor.MAX_LINE_BYTES + 1)
        self.assertEqual(list(supervisor.capped_lines(io.BytesIO(over))), [(None, len(over))])

    def test_worker_with_one_oversized_line_still_finishes_and_is_recorded(self):
        script = self.scratch / "big_line.py"
        script.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stdout.write('X' * (50 * 1024 * 1024))\n"
            "sys.stdout.flush()\n"
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-cap-e2e")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-cap-e2e"))
        brief = state.state_dir(self.repo) / "briefs" / "run-cap-e2e.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")

        rec = state.RunRecord(
            run_id="run-cap-e2e", item_id="run-cap-e2e", executor="qwen", model="qwen4-max",
            account="qwen", cls="small", worktree=str(wt), branch=worktree.branch_for("run-cap-e2e"),
            base_sha=base_sha, brief_path=str(brief), started=time.time(), effort="default",
        )
        state.save_run(self.repo, rec)

        t0 = time.monotonic()
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(script), "AP_POLL_S": "0.05"}):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-cap-e2e", poll_s=0.05)
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 8.0)
        self.assertEqual(done.state, "exited")
        self.assertTrue(any("output_truncated" in n for n in (done.notes or [])), done.notes)
        self.assertIsNotNone(done.supervisor_fingerprint)


THIS_HOST, OTHER_HOST = "ap-test-container", "ap-test-laptop"


class ForeignRunTests(HermeticTestCase):
    """AP-965: run records are shared between machines (host and container), but liveness is
    a pid on the machine that asks. A run claimed on another machine is foreign: it is never
    settled, swept or signalled from here while it is live. The foreign record's pid and pgid
    belong to a real local process with a valid group fingerprint, so any code path that
    treated the run as a local orphan would verify that group and kill it."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        host = mock.patch("socket.gethostname", return_value=THIS_HOST)
        host.start()
        self.addCleanup(host.stop)

    def _local_group(self) -> tuple[int, dict]:
        argv = [sys.executable, "-c", "import time; time.sleep(60)"]
        proc = subprocess.Popen(argv, start_new_session=True)
        self.addCleanup(lambda: (os.killpg(proc.pid, 9) if not _is_dead(proc.pid) else None, proc.wait()))
        fp = _poll_until(lambda: supervisor.group_fingerprint(proc.pid, argv), timeout=5.0)
        self.assertIsNotNone(fp, "could not fingerprint the local group")
        return proc.pid, fp

    def _dead_pid(self) -> int:
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        return proc.pid

    def _save(self, run_id: str, *, host: str | None = OTHER_HOST, run_state: str = "running") -> state.RunRecord:
        pid, fp = self._local_group()
        rec = state.RunRecord(
            run_id=run_id, item_id=f"item-{run_id}", executor="qwen", model="qwen4-max",
            state=run_state, pid=pid, pgid=pid, pgid_fingerprint=fp,
            supervisor_pid=self._dead_pid(), supervisor_fingerprint={"boot_id": "other-boot", "start_us": [1]},
            started=time.time() - 30, host=host,
        )
        state.save_run(self.repo, rec)
        return rec

    def _signals(self):
        """Spy on every signal sent from this process; the real call still happens."""
        sent, real_kill, real_killpg = [], os.kill, os.killpg
        def kill(pid, sig): sent.append(("kill", pid, sig)); return real_kill(pid, sig)
        def killpg(pgid, sig): sent.append(("killpg", pgid, sig)); return real_killpg(pgid, sig)
        stack = mock.patch.multiple(os, kill=kill, killpg=killpg)
        return sent, stack

    def _assert_untouched(self, rec: state.RunRecord, sent: list) -> None:
        self.assertFalse(_is_dead(rec.pid), "the local process sharing the foreign run's pid was killed")
        targeted = [s for s in sent if s[1] in (rec.pid, rec.pgid, rec.supervisor_pid)]
        self.assertEqual(targeted, [], "a signal was sent to a foreign run's recorded pid or pgid")

    def _record(self, run_id: str, outcome: str, *, stop: bool = False, as_json: bool = True):
        args = SimpleNamespace(repo=str(self.repo), run_id=run_id, outcome=outcome, notes=None,
                               cause="other" if outcome == "rework" else None, force=True,
                               keep_worktree=False, stop=stop, json=as_json)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = record_cmd.run(args)
        return rc, out.getvalue(), err.getvalue()

    # 1. the host stamp
    def test_handshake_stamps_the_host_with_the_supervisor_fingerprint(self):
        rec = state.RunRecord(run_id="run-hs", item_id="run-hs", state="starting",
                              supervisor_pid=os.getpid(), started=time.time())
        state.save_run(self.repo, rec)
        seen = []
        real_patch = supervisor.patch_run

        def spy(repo, record, fields=state.SUPERVISOR_FIELDS, **kw):
            seen.append(tuple(fields))
            return real_patch(repo, record, fields, **kw)

        with mock.patch.object(supervisor, "patch_run", spy):
            done = supervisor._Run(self.repo, "run-hs")._handshake()
        self.assertEqual(done.host, THIS_HOST)
        self.assertEqual(state.load_run(self.repo, "run-hs").host, THIS_HOST)
        self.assertTrue(any({"supervisor_fingerprint", "host"} <= set(f) for f in seen), seen)

    def test_spawn_stamps_the_host_with_the_supervisor_pid(self):
        """Between `spawn` and the handshake the record already names a supervisor pid; it
        must name the host too, or another machine sees a local, dead pid and settles it."""
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait(), supervisor._CHILDREN.pop(sleeper.pid, None)))
        rec = state.RunRecord(run_id="run-f-spawn", item_id="run-f-spawn", state="starting", started=time.time())
        state.save_run(self.repo, rec)
        seen = []
        real_patch = supervisor.patch_run

        def spy(repo, record, fields=state.SUPERVISOR_FIELDS, **kw):
            seen.append((tuple(fields), record.host))
            return real_patch(repo, record, fields, **kw)

        with mock.patch.object(supervisor, "patch_run", spy), \
             mock.patch.object(supervisor.subprocess, "Popen", return_value=sleeper):
            supervisor.spawn(self.repo, rec)
        self.assertEqual(seen, [(("supervisor_pid", "supervisor_fingerprint", "host"), THIS_HOST)])
        self.assertEqual(state.load_run(self.repo, "run-f-spawn").host, THIS_HOST)
        sleeper.kill(); sleeper.wait()
        with mock.patch("socket.gethostname", return_value=OTHER_HOST):
            self.assertEqual(supervisor.find_orphans(self.repo), [])
            self.assertEqual(supervisor.sweep_orphans(self.repo), [])
        self.assertEqual(state.load_run(self.repo, "run-f-spawn").state, "starting")

    def test_build_creates_the_record_with_this_host(self):
        from agent_pipeline.commands import build
        cfg = load_config(self.repo)
        saved = []
        args = SimpleNamespace(prompt=None, prompt_pos="test", item_id=None, notes=None,
                               task_class=None, model="opus-4.7", effort=None, base=None)
        with mock.patch.object(build, "_load", return_value=(self.repo, cfg)), \
             mock.patch.object(build.worktree, "create", return_value=(self.repo, "abc")), \
             mock.patch.object(build, "save_run", side_effect=lambda repo, r: saved.append(r.host)), \
             mock.patch.object(build.supervisor, "spawn"), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(build.run(args), 0)
        self.assertEqual(saved, [THIS_HOST])

    def test_an_old_record_without_host_loads_and_is_local(self):
        rec = self._save("run-old", host=None)
        path = state.runs_dir(self.repo) / "run-old.json"
        data = json.loads(path.read_text()); data.pop("host", None); path.write_text(json.dumps(data))
        loaded = state.load_run(self.repo, "run-old")
        self.assertIsNone(loaded.host)
        self.assertFalse(state.is_foreign(loaded))
        self.assertIn("run-old", supervisor.find_orphans(self.repo), "a host-less record is no longer local")
        self.assertEqual(rec.pid, loaded.pid)

    # 2. the single rule
    def test_is_foreign_only_when_host_is_set_and_differs(self):
        rec = state.RunRecord(run_id="r")
        self.assertFalse(state.is_foreign(rec))
        rec.host = ""
        self.assertFalse(state.is_foreign(rec))
        rec.host = THIS_HOST
        self.assertFalse(state.is_foreign(rec))
        rec.host = OTHER_HOST
        self.assertTrue(state.is_foreign(rec))

    # 3. live foreign runs are hands-off
    def test_find_orphans_and_sweep_skip_a_live_foreign_run(self):
        rec = self._save("run-f-sweep")
        sent, spy = self._signals()
        with spy:
            self.assertEqual(supervisor.find_orphans(self.repo), [])
            self.assertEqual(supervisor.sweep_orphans(self.repo), [])
            self.assertEqual(supervisor.settle_orphan(self.repo, "run-f-sweep").state, "running")
        self.assertEqual(state.load_run(self.repo, "run-f-sweep").state, "running")
        self._assert_untouched(rec, sent)

    def test_wait_on_a_foreign_run_does_not_settle_it(self):
        rec = self._save("run-f-wait")
        sent, spy = self._signals()
        with spy, mock.patch("sys.stdout", io.StringIO()):
            rc = wait_cmd._wait_one(self.repo, "run-f-wait", 0.01, time.monotonic() + 0.2)
        self.assertEqual(rc, 3)
        self.assertEqual(state.load_run(self.repo, "run-f-wait").state, "running")
        self._assert_untouched(rec, sent)

    def test_wait_on_a_foreign_run_prints_foreign_and_exits_3(self):
        self._save("run-f-wait-out")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            rc = wait_cmd._wait_one(self.repo, "run-f-wait-out", 0.01, None)
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out.getvalue().strip().splitlines()[-1]),
                         {"status": "foreign", "run_id": "run-f-wait-out", "host": OTHER_HOST})

    def test_wait_next_does_not_settle_a_foreign_run(self):
        rec = self._save("run-f-next")
        sent, spy = self._signals()
        with spy, mock.patch("sys.stdout", io.StringIO()):
            rc = wait_cmd._wait_pool(self.repo, wait_all=False, poll=0.01, deadline=time.monotonic() + 0.2)
        self.assertEqual(rc, 3)
        self.assertEqual(state.load_run(self.repo, "run-f-next").state, "running")
        self._assert_untouched(rec, sent)

    def _pool(self, wait_all: bool, timeout: float = 0.3):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            rc = wait_cmd._wait_pool(self.repo, wait_all=wait_all, poll=0.01, deadline=time.monotonic() + timeout)
        return rc, [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]

    def test_wait_next_with_only_a_foreign_run_is_idle(self):
        rec = self._save("run-f-idle")
        sent, spy = self._signals()
        with spy:
            rc, lines = self._pool(False, 0.2)
        self.assertEqual((rc, lines), (3, [{"status": "idle", "active": 0}]))
        self.assertEqual(state.load_run(self.repo, "run-f-idle").state, "running")
        self._assert_untouched(rec, sent)

    def test_wait_all_with_only_a_foreign_run_returns_instead_of_timing_out(self):
        rec = self._save("run-f-all")
        sent, spy = self._signals()
        with spy:
            rc, lines = self._pool(True, 5.0)
        self.assertEqual(lines, [{"status": "idle", "active": 0}])
        self.assertEqual(rc, 3)
        self.assertEqual(state.load_run(self.repo, "run-f-all").state, "running")
        self._assert_untouched(rec, sent)

    def test_wait_next_waits_for_the_local_run_only(self):
        self._save("run-f-mixed-foreign")
        local = self._save("run-f-mixed-local", host=THIS_HOST)
        local.supervisor_pid, local.supervisor_fingerprint = os.getpid(), None
        state.save_run(self.repo, local)
        with mock.patch.object(wait_cmd.supervisor, "sweep_orphans"):
            rc, lines = self._pool(False, 0.2)
        self.assertEqual(rc, 3)
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual((lines[0]["status"], lines[0]["active"], lines[0]["run_ids"]), ("timeout", 1, ["run-f-mixed-local"]))

    def test_status_lists_a_foreign_run_apart_and_not_in_wip(self):
        rec = self._save("run-f-status")
        cfg = load_config(self.repo, allow_missing=True)
        sent, spy = self._signals()
        with spy:
            st = status.status(self.repo, cfg)
        self.assertEqual(st["wip"], 0)
        self.assertEqual(st["in_flight"], [])
        self.assertEqual(st["orphans"], [])
        self.assertEqual(len(st["foreign"]), 1, st["foreign"])
        row = st["foreign"][0]
        self.assertEqual((row["run_id"], row["item_id"], row["host"]), ("run-f-status", "item-run-f-status", OTHER_HOST))
        self.assertGreaterEqual(row["age_s"], 29)
        json.dumps(st)
        self._assert_untouched(rec, sent)

    def test_doctor_reports_info_per_foreign_run_and_fix_leaves_it(self):
        a, b = self._save("run-f-doc-a"), self._save("run-f-doc-b")
        cfg = load_config(self.repo, allow_missing=True)
        sent, spy = self._signals()
        with spy:
            for fix in (False, True):
                findings = status.diagnose(self.repo, cfg, fix=fix)
                for rec in (a, b):
                    mine = [f for f in findings if rec.run_id in f.text]
                    self.assertEqual(len(mine), 1, [f.text for f in findings])
                    self.assertEqual(mine[0].state, "info")
                    self.assertIn(OTHER_HOST, mine[0].text)
        for rec in (a, b):
            after = state.load_run(self.repo, rec.run_id)
            self.assertEqual((after.state, after.outcome, after.pgid), ("running", None, rec.pgid))
            self._assert_untouched(rec, sent)

    def test_a_local_process_with_a_foreign_runs_pid_survives_doctor_wait_and_abandon(self):
        rec = self._save("run-f-pid")
        cfg = load_config(self.repo, allow_missing=True)
        sent, spy = self._signals()
        with spy, mock.patch.object(supervisor.procs, "kill_group") as kill_group:
            status.diagnose(self.repo, cfg, fix=True)
            with mock.patch("sys.stdout", io.StringIO()):
                wait_cmd._wait_one(self.repo, "run-f-pid", 0.01, time.monotonic() + 0.1)
            rc, _, _ = self._record("run-f-pid", "abandoned")
            # The settled record still carries the foreign host, pid and pgid: a later
            # `doctor --fix` must not mistake that pgid for a local stale group.
            self.assertEqual(state.load_run(self.repo, "run-f-pid").pgid, rec.pgid)
            status.diagnose(self.repo, cfg, fix=True)
        self.assertEqual(rc, 0)
        kill_group.assert_not_called()
        self._assert_untouched(rec, sent)

    def test_overlap_count_keeps_a_live_foreign_run_without_probing_it(self):
        from agent_pipeline.scoring.usage import overlap_count
        rec = self._save("run-f-overlap")
        mine = state.RunRecord(run_id="run-l-mine", item_id="mine", account=rec.account, started=time.time() - 10)
        sent, spy = self._signals()
        with spy:
            n = overlap_count(self.repo, mine, time.time() - 10, time.time())
        self.assertEqual(n, 1, "a live foreign run was dropped from the overlap count")
        self._assert_untouched(rec, sent)

    # 4. ap record on a foreign live run
    def test_await_settle_never_signals_a_foreign_run(self):
        rec = self._save("run-f-settle")
        sent, spy = self._signals()
        with spy, mock.patch.object(record_cmd.procs, "kill_group") as kill_group:
            self.assertIsNone(record_cmd._await_settle(self.repo, "run-f-settle", 0.1))
        kill_group.assert_not_called()
        self.assertEqual(state.load_run(self.repo, "run-f-settle").state, "running")
        self._assert_untouched(rec, sent)

    def test_record_abandoned_settles_a_foreign_run_without_signalling(self):
        rec = self._save("run-f-abandon")
        sent, spy = self._signals()
        with spy:
            rc, out, err = self._record("run-f-abandon", "abandoned")
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["outcome"], "abandoned")
        self.assertEqual(payload["host"], OTHER_HOST)
        self.assertIn("without signalling", payload["foreign"])
        after = state.load_run(self.repo, "run-f-abandon")
        self.assertEqual((after.state, after.outcome), ("abandoned", "abandoned"))
        self._assert_untouched(rec, sent)
        rec2 = self._save("run-f-abandon-text")
        rc, out, err = self._record("run-f-abandon-text", "abandoned", as_json=False)
        self.assertEqual(rc, 0, err)
        self.assertIn(OTHER_HOST, out)
        self.assertIn("without signalling", out)
        self._assert_untouched(rec2, sent)

    def test_record_landed_rework_and_stop_are_refused_on_a_foreign_live_run(self):
        rec = self._save("run-f-refuse")
        sent, spy = self._signals()
        with spy:
            for outcome, stop in (("landed", False), ("rework", False), ("landed", True), ("abandoned", True)):
                rc, out, err = self._record("run-f-refuse", outcome, stop=stop)
                self.assertEqual(rc, 2, (outcome, stop, out, err))
                self.assertIn(OTHER_HOST, err, (outcome, stop))
        after = state.load_run(self.repo, "run-f-refuse")
        self.assertEqual((after.state, after.outcome), ("running", None))
        self._assert_untouched(rec, sent)

    # 5. a settled foreign run behaves as a local one
    def test_a_settled_foreign_run_behaves_as_a_local_one(self):
        for run_state in ("exited", "failed"):
            foreign = self._save(f"run-f-{run_state}", run_state=run_state)
            local = self._save(f"run-l-{run_state}", host=THIS_HOST, run_state=run_state)
            self.assertFalse(record_cmd._is_live(foreign))
            self.assertEqual(record_cmd._is_live(foreign), record_cmd._is_live(local))
            for rec in (foreign, local):
                out = io.StringIO()
                with mock.patch("sys.stdout", out):
                    self.assertEqual(wait_cmd._wait_one(self.repo, rec.run_id, 0.01, time.monotonic() + 1), 0)
                self.assertEqual(json.loads(out.getvalue())["status"], run_state)
            cfg = load_config(self.repo, allow_missing=True)
            self.assertEqual(status.status(self.repo, cfg)["foreign"], [])
            for rec in (foreign, local):
                rc, _, err = self._record(rec.run_id, "rework")
                self.assertEqual(rc, 0, err)
                self.assertEqual(state.load_run(self.repo, rec.run_id).outcome, "rework")


class ForeignOrchestratorLockTests(HermeticTestCase):
    """AP-981: OrchestratorLock must be host-aware so foreign locks sharing $AP_STATE_HOME
    are never reclaimed by local PID checks and foreign PID collisions never fool self checks."""

    FOREIGN_HOST = "other-container-host"

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self.lock_path = state.state_dir(self.repo) / state.OrchestratorLock.NAME

    def _dead_pid(self) -> int:
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        return proc.pid

    def _write_lock(self, content: str, *, age_s: float | None = None) -> Path:
        self.lock_path.write_text(content)
        if age_s is not None:
            ts = time.time() - age_s
            os.utime(self.lock_path, (ts, ts))
        return self.lock_path

    def test_fresh_foreign_lock_with_dead_pid_is_not_reclaimed_and_names_host(self):
        dead_pid = self._dead_pid()
        body = f"{dead_pid}\n{self.FOREIGN_HOST}\nap\n"
        self._write_lock(body)

        with mock.patch.object(state, "pid_alive", wraps=state.pid_alive) as pa:
            with self.assertRaises(state.LockHeld) as ctx:
                with state.OrchestratorLock(self.repo, wait_s=0):
                    pass
            held, pid = state._lock_is_live(self.lock_path)
            holder = state.OrchestratorLock.holder(self.repo)

        pa.assert_not_called()
        self.assertEqual(ctx.exception.pid, dead_pid)
        self.assertEqual(ctx.exception.host, self.FOREIGN_HOST)
        self.assertIn(self.FOREIGN_HOST, str(ctx.exception))
        self.assertEqual((held, pid), (True, dead_pid))
        self.assertEqual(holder, dead_pid)
        self.assertEqual(self.lock_path.read_text(), body)

    def test_fresh_foreign_lock_sharing_local_pid_waits_and_is_not_reentrant(self):
        body = f"{os.getpid()}\n{self.FOREIGN_HOST}\nap\n"
        self._write_lock(body)

        with mock.patch.object(state, "pid_alive", wraps=state.pid_alive) as pa:
            with self.assertRaises(state.LockHeld) as ctx:
                with state.OrchestratorLock(self.repo, wait_s=0.05, poll_s=0.01):
                    pass
            with self.assertRaises(state.LockHeld) as ser_ctx:
                with state.serialised(self.repo, wait_s=0):
                    pass

        pa.assert_not_called()
        self.assertEqual(ctx.exception.pid, os.getpid())
        self.assertEqual(ctx.exception.host, self.FOREIGN_HOST)
        self.assertIn(self.FOREIGN_HOST, str(ctx.exception))
        self.assertIn("waited", str(ctx.exception))
        self.assertEqual(ser_ctx.exception.host, self.FOREIGN_HOST)
        self.assertIn(self.FOREIGN_HOST, str(ser_ctx.exception))
        self.assertEqual(self.lock_path.read_text(), body)

    def test_stale_foreign_lock_past_window_is_reclaimed(self):
        for foreign_pid in (self._dead_pid(), os.getpid()):
            with self.subTest(foreign_pid=foreign_pid):
                self._write_lock(f"{foreign_pid}\n{self.FOREIGN_HOST}\nap\n", age_s=10.0)

                with mock.patch.dict(os.environ, {"AP_FOREIGN_LOCK_STALE_S": "5"}), \
                     mock.patch.object(state, "pid_alive", wraps=state.pid_alive) as pa:
                    self.assertIsNone(state.OrchestratorLock.holder(self.repo))
                    with state.OrchestratorLock(self.repo, wait_s=0):
                        lines = self.lock_path.read_text().splitlines()
                        self.assertEqual(lines[0], str(os.getpid()))
                        self.assertEqual(lines[1], os.uname().nodename)

                pa.assert_not_called()
                self.assertFalse(self.lock_path.exists())

    def test_local_and_legacy_dead_pid_locks_reclaimed_immediately(self):
        dead_pid = self._dead_pid()
        cases = [
            f"{dead_pid}\n{os.uname().nodename}\nap\n",
            f"{dead_pid}\n",
        ]
        with mock.patch.dict(os.environ, {"AP_FOREIGN_LOCK_STALE_S": "3600"}):
            for body in cases:
                with self.subTest(body=body):
                    self._write_lock(body)
                    with state.OrchestratorLock(self.repo, wait_s=0):
                        lines = self.lock_path.read_text().splitlines()
                        self.assertEqual(lines[0], str(os.getpid()))
                        self.assertEqual(lines[1], os.uname().nodename)
                    self.assertFalse(self.lock_path.exists())

    def test_local_lock_held_message_preserves_legacy_format(self):
        for body in (f"{os.getpid()}\n{os.uname().nodename}\nap\n", f"{os.getpid()}\n"):
            with self.subTest(body=body):
                self._write_lock(body)
                with self.assertRaises(state.LockHeld) as ctx:
                    with state.OrchestratorLock(self.repo, wait_s=0):
                        pass
                self.assertEqual(str(ctx.exception), f"orchestrator lock held by live pid {os.getpid()}")

    def test_exit_does_not_unlink_foreign_lock_sharing_pid(self):
        foreign_body = f"{os.getpid()}\n{self.FOREIGN_HOST}\nap\n"
        lock = state.OrchestratorLock(self.repo, wait_s=0)
        lock.__enter__()
        try:
            self._write_lock(foreign_body)
        finally:
            lock.__exit__(None, None, None)

        self.assertTrue(self.lock_path.exists())
        self.assertEqual(self.lock_path.read_text(), foreign_body)


class DoctorRecoveryAdviceTests(HermeticTestCase):
    """Recovery commands in doctor findings must use the installed aa executable."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def test_recovery_findings_recommend_aa_doctor_fix(self):
        out = []
        lock_path = state.state_dir(self.repo) / "orchestrator.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text("stale\n")
        with mock.patch.object(status, "_lock_is_live", return_value=(False, 12345)):
            status._check_lock(self.repo, False, out)
        with mock.patch.object(supervisor, "find_orphans", return_value=["run-orphan"]):
            status._check_orphans(self.repo, False, None, out)
        recommendations = [f.text for f in out]
        self.assertEqual(len(recommendations), 2, recommendations)
        for finding in recommendations:
            self.assertIn("`aa doctor --fix`", finding)
            self.assertNotIn("`ap doctor --fix`", finding)


if __name__ == "__main__":
    unittest.main()
