"""AP-1020: named resource caps (`[limits.resources]`), `max_parallel` refusal on dispatch, and
supervisor slot queueing (`queued` state) before any provider CLI is spawned."""
import contextlib
import fcntl
import io
import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_pipeline import cli, state, status as status_mod, supervisor, worktree
from agent_pipeline.commands import build
from agent_pipeline.config import ConfigError, load_config
from tests.helpers import MINIMAL_TOML, HermeticTestCase, copy_repo

RES_TOML = MINIMAL_TOML + "\n[limits]\nmax_parallel = 3\n\n[limits.resources]\nbuild = 1\naudio = 1\n"
WAIT_S = 30.0


def _worker_script(path: Path) -> Path:
    """A fake qwen worker: logs start/end (wall clock) to $RES_LOG, holds for $RES_HOLD s, reports."""
    path.write_text(f"#!{sys.executable}\n" + """
import json, os, time
log, rid = os.environ["RES_LOG"], os.environ.get("AP_RUN_ID", "?")
with open(log, "a") as f: f.write(f"start {rid} {time.time()!r}\\n")
time.sleep(float(os.environ.get("RES_HOLD", "0.3")))
with open(log, "a") as f: f.write(f"end {rid} {time.time()!r}\\n")
print(json.dumps({"type": "assistant", "session_id": "s1", "message": {"role": "assistant", "content": []}}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": "done",
                  "session_id": "s1", "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}), flush=True)
""")
    path.chmod(0o755)
    return path


def _slot(repo: Path, name: str, k: int = 0) -> Path:
    return state.state_dir(repo) / "resources" / f"{name}.slot.{k}.lock"


@contextlib.contextmanager
def _hold(repo: Path, name: str, k: int = 0):
    path = _slot(repo, name, k)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def _slot_free(repo: Path, name: str, k: int = 0) -> bool:
    try:
        with _hold(repo, name, k): return True
    except BlockingIOError:
        return False


def _live_record(repo: Path, run_id: str, *, run_state: str = "running", resources=()) -> state.RunRecord:
    """A run whose supervisor is this (live) test process."""
    me = os.getpid()
    rec = state.RunRecord(run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max", cls="small",
                          started=time.time(), deadline=time.time() + 900, state=run_state,
                          supervisor_pid=me, supervisor_fingerprint=state.pid_fingerprint(me),
                          host=socket.gethostname(), resources=list(resources))
    state.save_run(repo, rec)
    return rec


def _ledger(repo: Path, run_id: str) -> list[dict]:
    path = state.state_dir(repo) / "runs.jsonl"
    if not path.exists(): return []
    return [e for e in map(json.loads, path.read_text().splitlines()) if e.get("run_id") == run_id]


def _intervals(log: Path) -> dict[str, tuple[float, float]]:
    starts, ends = {}, {}
    for line in log.read_text().splitlines():
        kind, rid, ts = line.split()
        (starts if kind == "start" else ends)[rid] = float(ts)
    return {rid: (starts[rid], ends.get(rid, float("inf"))) for rid in starts}


class ResourceBase(HermeticTestCase):
    toml = RES_TOML

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / ".agent-pipeline.toml").write_text(self.toml)

    def cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def dispatch(self, *argv: str) -> tuple[int, str, str]:
        return self.cli("run", "Do work", "--model", "qwen4-max", "--task-class", "small", *argv)

    def await_state(self, run_id: str, wanted, timeout: float = WAIT_S) -> state.RunRecord:
        end = time.monotonic() + timeout
        while True:
            rec = state.load_run(self.repo, run_id)
            if rec.state in wanted: return rec
            if time.monotonic() > end: self.fail(f"{run_id} never reached {wanted}; state={rec.state}")
            time.sleep(0.02)

    def await_done(self, run_id: str) -> state.RunRecord:
        self.await_state(run_id, ("exited", "failed", *state.RECORDED_OUTCOMES))
        return supervisor.wait(self.repo, run_id, poll_s=0.05)


class ConfigTests(ResourceBase):
    def write(self, body: str) -> None:
        (self.repo / ".agent-pipeline.toml").write_text(MINIMAL_TOML + body)

    def test_resources_parse_and_default(self):
        self.assertEqual(load_config(self.repo).limits.resources, {"build": 1, "audio": 1})
        self.write("\n[limits.resources]\nbuild = 1\ngpu-2_x = 4\n")
        self.assertEqual(load_config(self.repo).limits.resources, {"build": 1, "gpu-2_x": 4})
        self.write("\n[limits]\nmax_parallel = 2\n")
        self.assertEqual(load_config(self.repo).limits.resources, {})

    def test_rejects_bad_values(self):
        for bad in ("0", "-1", '"1"', "1.5", "true", "[1]"):
            with self.subTest(value=bad):
                self.write(f"\n[limits.resources]\nbuild = {bad}\n")
                with self.assertRaises(ConfigError) as cm:
                    load_config(self.repo)
                self.assertIn("build", str(cm.exception))

    def test_rejects_bad_names_and_shapes(self):
        for name in ('"Build"', '"bad name"', '"' + "a" * 33 + '"', '"x.y"', '""'):
            with self.subTest(name=name):
                self.write(f"\n[limits.resources]\n{name} = 1\n")
                with self.assertRaises(ConfigError):
                    load_config(self.repo)
        self.write("\n[limits]\nresources = 3\n")
        with self.assertRaises(ConfigError):
            load_config(self.repo)
        self.write("\n[limits]\nresource = { build = 1 }\n")
        with self.assertRaises(ConfigError) as cm:
            load_config(self.repo)
        self.assertIn("limits.resource", str(cm.exception))

    def test_queued_is_a_liveness_state(self):
        self.assertEqual(state.LIVENESS_STATES, ("starting", "queued", "running"))


class DispatchTests(ResourceBase):
    def setUp(self):
        super().setUp()
        patch = mock.patch("agent_pipeline.supervisor.spawn")
        self.spawn = patch.start()
        self.addCleanup(patch.stop)

    def refused(self, code: int, *argv: str, needles=()) -> str:
        with mock.patch("agent_pipeline.worktree.create", side_effect=AssertionError("worktree created")) as wc:
            got, out, err = self.dispatch(*argv)
        self.assertEqual(got, code, err)
        self.assertEqual(out, "")
        for needle in needles:
            self.assertIn(needle, err)
        wc.assert_not_called()
        self.spawn.assert_not_called()
        return err

    def test_undeclared_resource_refused(self):
        self.refused(2, "--resource", "gpu", needles=("gpu", "limits.resources"))
        self.refused(2, "--resource", "build,gpu", needles=("gpu",))
        self.refused(2, "--resource", "BAD!", needles=("BAD!",))
        self.assertEqual(state.list_runs(self.repo), [])
        (self.repo / ".agent-pipeline.toml").write_text(MINIMAL_TOML)
        self.refused(2, "--resource", "build", needles=("build", "limits.resources"))

    def test_resources_persist_sorted_and_deduplicated(self):
        code, out, err = self.dispatch("--resource", "build,audio", "--resource", "build")
        self.assertEqual(code, 0, err)
        rec = state.load_run(self.repo, json.loads(out)["run_id"])
        self.assertEqual(rec.resources, ["audio", "build"])
        code, out, err = self.dispatch()
        self.assertEqual(code, 0, err)
        self.assertEqual(state.load_run(self.repo, json.loads(out)["run_id"]).resources, [])

    def test_concurrent_admission_counts_dispatch_in_progress(self):
        (self.repo / ".agent-pipeline.toml").write_text(MINIMAL_TOML + "\n[limits]\nmax_parallel = 1\n")
        entered, competing = threading.Event(), threading.Event()
        create = worktree.create

        def staged_create(*args, **kwargs):
            if entered.is_set():
                competing.set()
            else:
                entered.set()
                self.assertTrue(competing.wait(5))
            return create(*args, **kwargs)

        def publish(repo, rec):
            # Until spawn publishes the supervisor identity, in_flight cannot count it.
            rec.supervisor_pid = os.getpid()
            state.save_run(repo, rec)

        def dispatch():
            return cli.main(["--repo", str(self.repo), "run", "work", "--model", "qwen4-max"])

        self.spawn.side_effect = publish
        # Pause the first publisher until the competitor reaches creation (old path)
        # or blocks on the admission lock (serialized path).
        flock = fcntl.flock
        def observe_lock(fd, op):
            if entered.is_set() and op == fcntl.LOCK_EX:
                competing.set()
            return flock(fd, op)

        with (mock.patch.object(worktree, "create", side_effect=staged_create),
              mock.patch.object(fcntl, "flock", observe_lock),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(dispatch)
                self.assertTrue(entered.wait(5))
                second = pool.submit(dispatch)
                self.assertEqual(sorted([first.result(10), second.result(10)]), [0, 3])
        self.assertEqual(len(state.list_runs(self.repo)), 1)

    def test_admission_write_failure_cleans_up(self):
        with mock.patch.object(build, "save_run", side_effect=OSError("record write failed")):
            code, _, err = self.dispatch()
        self.assertEqual(code, 2, err)
        self.assertFalse(list(self.worktree_root.rglob(".git")))
        self.assertFalse(list((state.state_dir(self.repo) / "briefs").glob("*.md")))
        self.assertEqual(self.dispatch()[0], 0)

    def test_max_parallel_refused_with_exit_3(self):
        (self.repo / ".agent-pipeline.toml").write_text(MINIMAL_TOML + "\n[limits]\nmax_parallel = 2\n")
        _live_record(self.repo, "run-live-a")
        _live_record(self.repo, "run-live-b", run_state="queued", resources=["build"])
        err = self.refused(3, needles=("max_parallel", "2/2"))
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertEqual(sorted(r.run_id for r in state.list_runs(self.repo)), ["run-live-a", "run-live-b"])
        # A dead (not in-flight) record does not hold a parallel slot.
        dead = state.load_run(self.repo, "run-live-b"); dead.state = "exited"; state.save_run(self.repo, dead)
        code, _, err = self.dispatch()
        self.assertEqual(code, 0, err)


class SlotLeaseTests(ResourceBase):
    def test_acquire_is_all_or_nothing_in_name_order(self):
        caps = {"audio": 1, "build": 1}
        with _hold(self.repo, "audio"):
            lease = state.ResourceSlots(self.repo, caps, ["build", "audio"], holder="run-x")
            self.assertFalse(lease.try_acquire())
            self.assertTrue(_slot_free(self.repo, "build"), "a blocked lease must not keep build while waiting for audio")
        self.assertTrue(lease.try_acquire())
        self.assertEqual(lease.held, {"audio": 0, "build": 0})
        self.assertFalse(_slot_free(self.repo, "audio"))
        self.assertFalse(_slot_free(self.repo, "build"))
        lease.release()
        self.assertTrue(_slot_free(self.repo, "audio") and _slot_free(self.repo, "build"))

    def test_capacity_counts_slots(self):
        caps = {"build": 2}
        a = state.ResourceSlots(self.repo, caps, ["build"], holder="a")
        b = state.ResourceSlots(self.repo, caps, ["build"], holder="b")
        c = state.ResourceSlots(self.repo, caps, ["build"], holder="c")
        self.assertTrue(a.try_acquire()); self.assertTrue(b.try_acquire())
        self.assertEqual({a.held["build"], b.held["build"]}, {0, 1})
        self.assertFalse(c.try_acquire())
        a.release()
        self.assertTrue(c.try_acquire())
        b.release(); c.release()

    def test_crossed_multi_resource_waiters_do_not_deadlock(self):
        caps, spans, errors = {"audio": 1, "build": 1}, {}, []

        def worker(name, order):
            try:
                lease = state.ResourceSlots(self.repo, caps, order, holder=name)
                end = time.monotonic() + 10
                for _ in range(3):
                    while not lease.try_acquire():
                        if time.monotonic() > end: raise TimeoutError(name)
                        time.sleep(0.001)
                    t0 = time.monotonic(); time.sleep(0.02); spans.setdefault(name, []).append((t0, time.monotonic()))
                    lease.release()
            except BaseException as exc:  # surfaced below
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=("ab", ["audio", "build"])),
                   threading.Thread(target=worker, args=("ba", ["build", "audio"]))]
        for t in threads: t.start()
        for t in threads: t.join(15)
        self.assertFalse(any(t.is_alive() for t in threads), "lease waiters deadlocked")
        self.assertEqual(errors, [])
        flat = sorted(s for v in spans.values() for s in v)
        self.assertEqual(len(flat), 6)
        for (_, e1), (s2, _) in zip(flat, flat[1:]):
            self.assertLessEqual(e1, s2, "two holders of the same cap-1 resources overlapped")


class QueueBudgetTests(ResourceBase):
    """In-process supervisor with a fake clock: queue wait must not spend wall-clock or silence budget."""
    toml = MINIMAL_TOML + "\n[limits]\nminutes_small = 1\n\n[limits.resources]\nbuild = 1\n"

    def setUp(self):
        super().setUp()
        self._signals = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in self._signals.items()])

    def staged_run(self, run_id):
        cfg = load_config(self.repo)
        wt, base = worktree.create(self.repo, cfg, run_id, external=True)
        brief = state.state_dir(self.repo) / "brief.md"
        brief.write_text("work")
        rec = state.RunRecord(run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max",
                              cls="small", worktree=str(wt), branch=worktree.branch_for(run_id), base_sha=base,
                              brief_path=str(brief), started=1000, deadline=1100, supervisor_pid=os.getpid(),
                              resources=["build"])
        state.save_run(self.repo, rec)
        self.now = 1000
        self.log = self.state_home / "launch.log"
        env = mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(_worker_script(self.state_home / "w")),
                                          "RES_LOG": str(self.log), "RES_HOLD": "0"})
        env.start()
        self.addCleanup(env.stop)
        return supervisor._Run(self.repo, run_id, SimpleNamespace(now=lambda: self.now, sleep=time.sleep))

    def test_stop_after_grant_before_launch(self):
        run = self.staged_run("run-stop-at-grant")
        def stop(*args, **kwargs):
            rec = state.load_run(self.repo, run.run_id)
            self.assertEqual(rec.state, "queued")
            self.assertTrue(supervisor.verify_group_owner(rec.pgid, rec.pgid_fingerprint)[0])
            supervisor.procs.kill_group(rec.pgid)
        with mock.patch.object(run, "_snapshot", side_effect=stop):
            run.run()
        self.assertFalse(self.log.exists())
        self.assertNotIn("start", [e["event"] for e in _ledger(self.repo, run.run_id)])
        self.assertEqual(state.load_run(self.repo, run.run_id).stop_reason, "cancelled_queued")

    def test_slow_launch_preparation_preserves_budget(self):
        run = self.staged_run("run-slow-prepare")
        def snapshot(*args, **kwargs):
            self.now = 9999
        with mock.patch.object(run, "_snapshot", side_effect=snapshot):
            run.run()
        rec = state.load_run(self.repo, run.run_id)
        self.assertEqual((rec.started, rec.deadline, rec.outcome), (9999, 10099, "ok"))

    def test_queue_wait_resets_started_deadline_and_runaway(self):
        cfg, run_id = load_config(self.repo), "run-budget"
        wt, base = worktree.create(self.repo, cfg, run_id, external=True)
        brief = state.state_dir(self.repo) / "brief.md"; brief.write_text("do it")
        me = os.getpid()
        rec = state.RunRecord(run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max", account="qwen",
                              cls="small", worktree=str(wt), branch=worktree.branch_for(run_id), base_sha=base,
                              brief_path=str(brief), started=1000.0, deadline=1100.0, state="starting",
                              supervisor_pid=me, supervisor_fingerprint=state.pid_fingerprint(me),
                              host=socket.gethostname(), resources=["build"])
        state.save_run(self.repo, rec)
        log = Path(self.state_home) / "budget.log"
        box = {"now": 1000.0, "released": False, "seen": None, "release_at": None}

        def fake_sleep(_):
            if not box["released"]: box["now"] += 1000.0  # queue wait: far past deadline and no-signal horizon
            time.sleep(0.005)

        run = supervisor._Run(self.repo, run_id, clock=SimpleNamespace(now=lambda: box["now"], sleep=fake_sleep))
        env = {"AP_EXECUTOR_QWEN": str(_worker_script(Path(self.state_home) / "w.py")), "RES_LOG": str(log),
               "RES_HOLD": "0", "AP_POLL_S": "0.01"}
        with _hold(self.repo, "build") as fd:
            def release():
                box["seen"] = state.load_run(self.repo, run_id).state
                box["release_at"] = time.time(); box["released"] = True
                fcntl.flock(fd, fcntl.LOCK_UN)
            timer = threading.Timer(0.5, release); timer.start()
            with mock.patch.dict(os.environ, env):
                run.run()
            timer.join()
        done = state.load_run(self.repo, run_id)
        self.assertEqual(box["seen"], "queued")
        start_ts = _intervals(log)[run_id][0]
        self.assertGreaterEqual(start_ts, box["release_at"], "worker started while the slot was held")
        self.assertGreater(done.started, 2000.0, "started must move to the spawn clock")
        self.assertAlmostEqual(done.deadline - done.started, 100.0)
        self.assertEqual(done.outcome, "ok", (done.stop_reason, done.notes))
        self.assertNotIn(done.stop_reason, ("timeout", "runaway"))
        st = json.loads((wt / worktree.RUN_META_DIR / supervisor.RUN_STATUS_FILE).read_text())
        self.assertLess(st["elapsed_s"], 10.0)
        start = [e for e in _ledger(self.repo, run_id) if e["event"] == "start"]
        self.assertEqual(len(start), 1)
        self.assertGreater(start[0]["queue_wait_s"], 0)
        self.assertEqual(start[0]["resources"], ["build"])
        self.assertTrue(_slot_free(self.repo, "build"), "slot lease must be released after the run")


class QueueEndToEndTests(ResourceBase):
    def setUp(self):
        super().setUp()
        self.log = Path(self.state_home) / "workers.log"
        env = {"AP_EXECUTOR_QWEN": str(_worker_script(Path(self.state_home) / "worker.py")),
               "RES_LOG": str(self.log), "RES_HOLD": "0.3", "AP_POLL_S": "0.05"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)

    def _serial(self, *flag_sets):
        ids = []
        with _hold(self.repo, "build"):
            for flags in flag_sets:
                code, out, err = self.dispatch(*flags)
                self.assertEqual(code, 0, err)
                ids.append(json.loads(out)["run_id"])
            for rid in ids:
                self.await_state(rid, ("queued",))
            self.assertFalse(self.log.exists(), "a provider CLI ran while its resource was held")
        done = [self.await_done(rid) for rid in ids]
        for rec in done:
            self.assertEqual((rec.state, rec.outcome), ("exited", "ok"), (rec.stop_reason, rec.notes, rec.report))
            self.assertAlmostEqual(rec.deadline - rec.started, 900.0, places=3)
        spans = sorted(_intervals(self.log).values())
        self.assertEqual(len(spans), len(ids))
        for (_, e1), (s2, _) in zip(spans, spans[1:]):
            self.assertLessEqual(e1, s2, "resource-sharing workers overlapped")
        self.assertTrue(_slot_free(self.repo, "build") and _slot_free(self.repo, "audio"))
        return done

    def test_two_build_runs_queue_and_execute_serially(self):
        self._serial(("--resource", "build"), ("--resource", "build"))

    def test_crossed_multi_resource_runs_complete(self):
        done = self._serial(("--resource", "audio", "--resource", "build"), ("--resource", "build,audio"))
        self.assertEqual([r.resources for r in done], [["audio", "build"], ["audio", "build"]])

    def test_lease_survives_supervisor_sigkill(self):
        release = self.state_home / "release"
        worker = self.state_home / "gated-worker"
        worker.write_text(f"#!{sys.executable}\n" + f"""
from pathlib import Path
import time
while not Path({str(release)!r}).exists():
    time.sleep(0.01)
""")
        worker.chmod(0o755)
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(worker)}):
            code, out, err = self.dispatch("--resource", "build")
        self.assertEqual(code, 0, err)
        rec = self.await_state(json.loads(out)["run_id"], ("running",))
        self.assertTrue(supervisor.verify_group_owner(rec.pgid, rec.pgid_fingerprint)[0])
        proc = supervisor._CHILDREN.pop(rec.supervisor_pid)
        try:
            proc.kill()
            proc.wait(timeout=5)
            self.assertFalse(_slot_free(self.repo, "build"), "live provider lost its slot")
            release.touch()
            until = time.monotonic() + 5
            while not _slot_free(self.repo, "build") and time.monotonic() < until:
                time.sleep(0.01)
            self.assertTrue(_slot_free(self.repo, "build"), "provider exit must free the slot")
        finally:
            release.touch()
            if supervisor.verify_group_owner(rec.pgid, rec.pgid_fingerprint)[0]:
                supervisor.procs.kill_group(rec.pgid)
        self.assertTrue(_slot_free(self.repo, "build"))

    def test_stop_cancels_a_queued_run(self):
        with _hold(self.repo, "build"):
            code, out, err = self.dispatch("--resource", "build")
            self.assertEqual(code, 0, err)
            rid = json.loads(out)["run_id"]
            queued = self.await_state(rid, ("queued",))
            self.assertTrue(queued.pgid and state.pid_alive(queued.pgid), "queued run needs a stoppable group")
            self.assertNotEqual(queued.pgid, queued.supervisor_pid)
            code, out, err = self.cli("record", rid, "--stop", "--outcome", "abandoned", "--json")
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["outcome"], "abandoned")
        self.assertFalse(self.log.exists(), "the cancelled run spawned its provider CLI")
        rec = state.load_run(self.repo, rid)
        self.assertEqual((rec.state, rec.outcome), ("abandoned", "abandoned"))
        self.assertEqual(rec.stop_reason, "cancelled_queued")
        self.assertIsNone(rec.usage_norm)
        events = [e["event"] for e in _ledger(self.repo, rid)]
        self.assertNotIn("start", events)
        self.assertNotIn("orphaned", events)
        self.assertEqual(events[-1], "abandoned")
        end = next(e for e in _ledger(self.repo, rid) if e["event"] == "end")
        self.assertEqual(end["outcome"], "cancelled")
        self.assertFalse(state.pid_alive(queued.pgid) and state.fingerprint_matches(queued.pgid_fingerprint, queued.pgid))
        self.assertTrue(_slot_free(self.repo, "build"))


class StatusTests(ResourceBase):
    toml = MINIMAL_TOML + "\n[limits.resources]\nbuild = 1\n"

    def test_status_reports_queue_and_occupancy(self):
        _live_record(self.repo, "run-a", resources=["build"])
        _live_record(self.repo, "run-b", run_state="queued", resources=["build"])
        _live_record(self.repo, "run-c")
        self.enterContext(_hold(self.repo, "build"))
        code, out, err = self.cli("status", "--json")
        self.assertEqual(code, 0, err)
        st = json.loads(out)
        self.assertEqual(st["queued"], 1)
        self.assertEqual(st["resources"], {"build": {"used": 1, "limit": 1}})
        rows = {r["run_id"]: r for r in st["in_flight"]}
        self.assertEqual(rows["run-a"]["resources"], ["build"])
        self.assertEqual(rows["run-b"]["state"], "queued")
        self.assertEqual(rows["run-c"]["resources"], [])
        code, out, err = self.cli("status")
        self.assertEqual(code, 0, err)
        self.assertIn("queued=1", out)
        self.assertIn("resources=[build:1/1]", out)

    def test_status_tracks_held_slot_without_running_record(self):
        with _hold(self.repo, "build"):
            st = status_mod.status(self.repo, load_config(self.repo))
        self.assertEqual(st["resources"]["build"]["used"], 1)
        _live_record(self.repo, "run-stale", resources=["build"])
        st = status_mod.status(self.repo, load_config(self.repo))
        self.assertEqual(st["resources"]["build"]["used"], 0)

    def test_status_lists_every_configured_resource(self):
        (self.repo / ".agent-pipeline.toml").write_text(RES_TOML)
        st = status_mod.status(self.repo, load_config(self.repo))
        self.assertEqual(st["queued"], 0)
        self.assertEqual(st["resources"], {"audio": {"used": 0, "limit": 1}, "build": {"used": 0, "limit": 1}})
        self.assertIn("resources=[audio:0/1, build:0/1]", status_mod.format_compact(st))
        (self.repo / ".agent-pipeline.toml").write_text(MINIMAL_TOML)
        st = status_mod.status(self.repo, load_config(self.repo))
        self.assertEqual(st["resources"], {})
        self.assertNotIn("resources=", status_mod.format_compact(st))
