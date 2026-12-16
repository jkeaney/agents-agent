"""Regression tests for the never-cheat safety guards: process-group kill on a real worker
tree, a real SIGTERM to a real supervisor subprocess, a real timeout kill, worktree conflict
detection, and concurrent run/wait behaviour. Unlike test_supervisor_fail.py's SIGTERM test
(which raises SystemExit in-process), these send real signals to real subprocesses so a
regression that dropped the process-group kill or the signal trap would show up red."""
import contextlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state, supervisor, worktree
from agent_pipeline.config import load_config
from tests.helpers import HermeticTestCase, copy_repo, git

FAKE_EXEC = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"


def _poll_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (value := predicate()):
            return value
        time.sleep(interval)
    return predicate()


def _is_dead(pid: int) -> bool:
    """True once `pid` is gone, or is a zombie nobody will reap in time to observe otherwise."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    except OSError:
        return False
    return out.startswith("Z")


class SafetyGuardTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _write_script(self, name: str, body: str) -> Path:
        script = self.repo.parent / name
        script.write_text(f"#!{sys.executable}\n{body}")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    # 1. A worker that forks a grandchild is stopped by the token ceiling; both the worker
    # and the grandchild must be dead afterwards (killpg must reach the grandchild too).
    def test_ceiling_kill_reaches_a_forked_grandchild(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\n[accounts]\nenabled = ["claude"]\n[limits]\ntokens_small = 100\n'
        )
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-grandchild-1")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-grandchild-1"))
        brief = state.state_dir(self.repo) / "briefs" / "run-grandchild-1.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")

        pidfile = self.repo.parent / "grandchild.pid"
        fake = self._write_script("fake_grandchild.py", f"""
import json, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"])
open({str(pidfile)!r}, "w").write(str(child.pid))
print(json.dumps({{
    "type": "assistant",
    "message": {{"role": "assistant", "content": [{{"type": "text", "text": "working"}}],
                "usage": {{"input_tokens": 1000, "output_tokens": 10}}}},
}}), flush=True)
time.sleep(3600)
""")
        rec = state.RunRecord(
            run_id="run-grandchild-1", item_id="item-grandchild-1", executor="claude", model="sonnet",
            account="claude", cls="small", worktree=str(wt), branch=worktree.branch_for("run-grandchild-1"),
            base_sha=base_sha, brief_path=str(brief), started=time.time(), effort="default",
        )
        state.save_run(self.repo, rec)

        with mock.patch.dict(os.environ, {"AP_EXECUTOR_CLAUDE": str(fake), "AP_POLL_S": "0.05"}):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-grandchild-1", poll_s=0.05)

        self.assertEqual((done.state, done.outcome, done.stop_reason), ("exited", "ceiling_exceeded", "ceiling_exceeded"))
        self.assertIsNotNone(done.pid)
        grandchild_pid = int(_poll_until(lambda: pidfile.read_text() if pidfile.exists() and pidfile.read_text() else None, timeout=5.0))
        self.assertTrue(_poll_until(lambda: _is_dead(done.pid), timeout=5.0), "worker pid still alive")
        self.assertTrue(_poll_until(lambda: _is_dead(grandchild_pid), timeout=5.0), "grandchild pid still alive")

    # 2. A real supervisor subprocess gets a real SIGTERM mid-run: the worker's edits land on
    # task/<run_id>, a stub report is written, and the worker's process group dies with it.
    def test_sigterm_to_real_supervisor_commits_edits_and_kills_worker_group(self):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-sigterm-1")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-sigterm-1"))
        branch = worktree.branch_for("run-sigterm-1")
        brief = state.state_dir(self.repo) / "briefs" / "run-sigterm-1.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")

        fake = self._write_script("fake_sigterm.py", """
import pathlib, time
pathlib.Path("note.txt").write_text("partial work\\n")
time.sleep(60)
""")
        rec = state.RunRecord(
            run_id="run-sigterm-1", item_id="item-sigterm-1", executor="qwen", model="qwen4-max",
            account="qwen", cls="small", worktree=str(wt), branch=branch,
            base_sha=base_sha, brief_path=str(brief), started=time.time(), effort="default",
        )
        state.save_run(self.repo, rec)

        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(fake), "AP_POLL_S": "0.05"}):
            supervisor.spawn(self.repo, rec)
            def _running_rec():
                r = state.load_run(self.repo, "run-sigterm-1")
                return r if r.state == "running" and r.pid else None

            running = _poll_until(_running_rec, timeout=5.0)
            self.assertIsNotNone(running, "worker never reached running state")
            worker_pid, supervisor_pid = running.pid, running.supervisor_pid
            self.assertTrue(_poll_until(lambda: (wt / "note.txt").is_file() and (wt / "note.txt").read_text() == "partial work\n", timeout=5.0), "worker never fully wrote note.txt")
            os.kill(supervisor_pid, signal.SIGTERM)
            done = supervisor.wait(self.repo, "run-sigterm-1", poll_s=0.05)

        self.assertEqual((done.state, done.outcome), ("failed", "supervisor_error"))
        self.assertIsNotNone(done.snapshot)
        self.assertEqual(git(wt, "rev-parse", branch), done.snapshot)
        self.assertEqual(git(wt, "show", f"{branch}:note.txt").strip(), "partial work")
        self.assertIn("STATUS: supervisor_error", done.report or "")
        self.assertTrue(_poll_until(lambda: _is_dead(worker_pid), timeout=5.0), "worker process group still alive")

    # 3. A hung worker past its (short, config-set) deadline is killed and recorded `timeout`.
    def test_hung_worker_past_deadline_is_killed_and_recorded_timeout(self):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-timeout-1")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-timeout-1"))
        brief = state.state_dir(self.repo) / "briefs" / "run-timeout-1.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")

        rec = state.RunRecord(
            run_id="run-timeout-1", item_id="item-timeout-1", executor="qwen", model="qwen4-max",
            account="qwen", cls="small", worktree=str(wt), branch=worktree.branch_for("run-timeout-1"),
            base_sha=base_sha, brief_path=str(brief), started=time.time(), deadline=time.time() + 0.3,
            effort="default",
        )
        state.save_run(self.repo, rec)

        with mock.patch.dict(os.environ, {
            "AP_EXECUTOR_QWEN": str(FAKE_EXEC), "FAKE_EXECUTOR": "qwen", "FAKE_MODE": "hang", "AP_POLL_S": "0.05",
        }):
            t0 = time.monotonic()
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-timeout-1", poll_s=0.05)
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 8.0)
        self.assertEqual((done.state, done.outcome, done.stop_reason), ("exited", "timeout", "timeout"))
        self.assertTrue(_poll_until(lambda: _is_dead(done.pid), timeout=5.0), "hung worker still alive")

    # 4. worktree.create twice with the same run id raises WorktreeExists and leaves the
    # first worktree (its files and branch) intact.
    def test_worktree_create_conflict_leaves_first_worktree_intact(self):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-dup-1")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-dup-1"))
        (wt / "marker.txt").write_text("keep me\n")

        with self.assertRaises(worktree.WorktreeExists):
            worktree.create(self.repo, cfg, "run-dup-1")

        self.assertTrue(wt.is_dir())
        self.assertEqual((wt / "marker.txt").read_text(), "keep me\n")
        self.assertEqual(git(wt, "rev-parse", "HEAD"), base_sha)
        self.assertTrue(worktree._branch_exists(self.repo, worktree.branch_for("run-dup-1")))

    # 5. Two `ap run` calls started together each produce their own run record and worktree.
    def test_concurrent_ap_run_calls_each_get_a_run_record_and_worktree(self):
        from agent_pipeline.commands import build as run_cmd

        fast_exec = self.repo.parent / "fast-qwen"
        fast_exec.write_text(f"#!/bin/sh\nFAKE_EXECUTOR=qwen FAKE_MODE=noop exec {FAKE_EXEC}\n")
        fast_exec.chmod(0o755)

        parser = cli.build_parser()
        results, errors = {}, {}

        def launch(i):
            try:
                args = parser.parse_args([
                    "--repo", str(self.repo), "run", f"task {i}",
                    "--model", "qwen4-max", "--task-class", "small", "--item", f"item-conc-{i}",
                ])
                results[i] = run_cmd.run(args)
            except Exception as exc:  # pragma: no cover - surfaced via assertion below
                errors[i] = exc

        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(fast_exec)}):
            threads = [threading.Thread(target=launch, args=(i,)) for i in (1, 2)]
            for t in threads: t.start()
            for t in threads: t.join(10)

            self.assertEqual(errors, {})
            self.assertEqual(results, {1: 0, 2: 0})
            runs = [r for r in state.list_runs(self.repo) if r.item_id in ("item-conc-1", "item-conc-2")]
            self.assertEqual(len(runs), 2)
            self.assertEqual({r.item_id for r in runs}, {"item-conc-1", "item-conc-2"})
            self.assertEqual(len({r.run_id for r in runs}), 2)
            self.assertEqual(len({r.worktree for r in runs}), 2)
            for r in runs:
                self.assertTrue(Path(r.worktree).is_dir())

            for r in runs:
                supervisor.wait(self.repo, r.run_id, poll_s=0.05)
        for r in runs:
            worktree.remove(self.repo, Path(r.worktree), r.branch)

    # 6. `ap wait --next` with three runs that finished out of order returns each run exactly
    # once, in the order they finished, across three separate calls.
    def test_wait_next_returns_each_out_of_order_finished_run_exactly_once(self):
        base = time.time() - 1000
        order = [("run-fin-a", base + 300), ("run-fin-b", base + 100), ("run-fin-c", base + 200)]
        for run_id, ended in order:
            state.save_run(self.repo, state.RunRecord(
                run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max",
                state="exited", outcome="ok", started=base, ended=ended,
            ))

        seen = []
        for _ in range(3):
            code, out, err = self._run_cli("wait", "--next", "--poll", "0.05")
            self.assertEqual(code, 0, err)
            seen.append(json.loads(out)["run_id"])

        self.assertEqual(seen, ["run-fin-b", "run-fin-c", "run-fin-a"])
        self.assertEqual(len(set(seen)), 3)
