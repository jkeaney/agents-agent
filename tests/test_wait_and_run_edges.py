"""Regression tests: `ap wait` must not raise when its deadline passes between the
liveness check and the sleep call, `ap run` must fail cleanly (no traceback, no
leftover worktree/branch/run record) on a repo with no commits or a bad --base, and
a worktree_setup command must see absolute paths for {repo} and {path}."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state, worktree
from agent_pipeline.commands import wait as wait_cmd
from agent_pipeline.config import load_config
from tests.helpers import HermeticTestCase, copy_repo, git


class WaitDeadlineRaceTests(HermeticTestCase):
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

    def _make_live_run(self, run_id: str) -> None:
        now = time.time()
        rec = state.RunRecord(
            run_id=run_id, item_id=run_id, executor="qwen", model="qwen4-max", account=None,
            cls="small", worktree=None, branch=worktree.branch_for(run_id), base_sha="deadbeef",
            brief_path="", started=now, deadline=now + 2700, state="running",
        )
        state.save_run(self.repo, rec)

    def test_wait_one_does_not_raise_when_deadline_passes_between_check_and_sleep(self):
        self._make_live_run("run-stuck")
        real_monotonic = time.monotonic
        calls = []

        def jumpy_monotonic():
            calls.append(1)
            # The first call is the deadline check; the clock jumps past deadline
            # by the time the sleep() argument is computed, in the same iteration.
            if len(calls) <= 1:
                return real_monotonic()
            return real_monotonic() + 10_000

        with mock.patch.object(wait_cmd.time, "monotonic", side_effect=jumpy_monotonic):
            with mock.patch.object(wait_cmd.state, "supervisor_alive", return_value=True):
                with mock.patch.object(wait_cmd.time, "sleep") as fake_sleep:
                    code = wait_cmd._wait_one(self.repo, "run-stuck", 2.0, real_monotonic() + 5)
        fake_sleep.assert_called_once_with(0.0)
        self.assertEqual(code, 3)

    def test_wait_pool_does_not_raise_when_deadline_passes_between_check_and_sleep(self):
        self._make_live_run("run-stuck-2")
        real_monotonic = time.monotonic
        calls = []

        def jumpy_monotonic():
            calls.append(1)
            if len(calls) <= 1:
                return real_monotonic()
            return real_monotonic() + 10_000

        with mock.patch.object(wait_cmd.time, "monotonic", side_effect=jumpy_monotonic):
            with mock.patch.object(wait_cmd.state, "supervisor_alive", return_value=True):
                with mock.patch.object(wait_cmd.time, "sleep") as fake_sleep:
                    code = wait_cmd._wait_pool(self.repo, wait_all=False, poll=2.0, deadline=real_monotonic() + 5)
        fake_sleep.assert_called_once_with(0.0)
        self.assertEqual(code, 3)


class RunBadBaseTests(HermeticTestCase):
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

    def _assert_nothing_left_behind(self):
        self.assertEqual(state.list_runs(self.repo), [])
        branches = git(self.repo, "for-each-ref", "--format=%(refname)", "refs/heads/task")
        self.assertEqual(branches, "")
        if self.worktree_root.exists():
            self.assertEqual(list(self.worktree_root.rglob("*")), [])

    def test_run_with_no_commits_fails_cleanly(self):
        empty_repo = self.repo.parent / "empty-repo"
        empty_repo.mkdir()
        git(empty_repo, "init", "-q", "-b", "trunk")
        git(empty_repo, "config", "user.email", "test@example.com")
        git(empty_repo, "config", "user.name", "Test")
        git(empty_repo, "config", "commit.gpgsign", "false")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(empty_repo), "run", "Do work", "--model", "qwen4-max"])
        self.assertEqual(code, 2)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
        self.assertTrue(err.getvalue().startswith("aa: "))
        self.assertEqual(state.list_runs(empty_repo), [])

    def test_run_with_bad_base_fails_cleanly(self):
        code, out, err = self._run_cli("run", "Do work", "--model", "qwen4-max", "--base", "no-such-ref")
        self.assertEqual(code, 2)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertTrue(err.startswith("aa: "))
        self.assertEqual(out, "")
        self._assert_nothing_left_behind()


class WorktreeSetupAbsolutePathsTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def test_repo_and_path_placeholders_render_absolute_in_worktree_setup(self):
        recorded = self.repo.parent / "recorded.txt"
        script = self.repo.parent / "record_setup.py"
        script.write_text(
            "import sys\n"
            f"open({str(recorded)!r}, 'w').write('\\n'.join(sys.argv[1:]))\n"
        )
        from agent_pipeline.config import load_config

        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\n'
            f'worktree_setup = "python3 {script} {{repo}} {{path}}"\n'
        )
        cfg = load_config(self.repo)

        # --repo defaults to "." on the CLI; reproduce that by handing create() a
        # relative repo path while the process cwd is the repo itself.
        old_cwd = Path.cwd()
        os.chdir(self.repo)
        try:
            wt, _base_sha = worktree.create(Path("."), cfg, "run-abs-paths", external=True)
        finally:
            os.chdir(old_cwd)
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-abs-paths"))

        argv = recorded.read_text().splitlines()
        self.assertEqual(len(argv), 2)
        repo_arg, path_arg = argv
        self.assertTrue(Path(repo_arg).is_absolute())
        self.assertTrue(Path(path_arg).is_absolute())
        self.assertEqual(Path(repo_arg), self.repo.resolve())
        self.assertEqual(Path(path_arg), Path(os.path.abspath(wt)))


class WaitSnapshotPayloadTests(HermeticTestCase):
    """`ap wait` exposes `snapshot` and, when null, `snapshot_absent` for every settled run."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate_written = ["gen/*"]\n'
        )

    def _wait_json(self, run_id: str) -> dict:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), "wait", run_id, "--poll", "0.01"])
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def test_wait_emits_snapshot_absent_for_clean_excluded_no_worktree_and_failed(self):
        cfg = load_config(self.repo)

        # no_worktree
        state.save_run(self.repo, state.RunRecord(
            run_id="run-nw", item_id="item-nw", executor="claude", model="sonnet",
            state="exited", outcome="ok", worktree="", started=10.0, ended=12.0,
        ))
        nw = self._wait_json("run-nw")
        self.assertIsNone(nw["snapshot"])
        self.assertEqual(nw.get("snapshot_absent"), "no_worktree")

        # clean
        wt_c, base_c = worktree.create(self.repo, cfg, "run-clean")
        self.addCleanup(worktree.remove, self.repo, wt_c, worktree.branch_for("run-clean"))
        state.save_run(self.repo, state.RunRecord(
            run_id="run-clean", item_id="item-clean", executor="claude", model="sonnet",
            state="exited", outcome="ok", worktree=str(wt_c), base_sha=base_c, started=10.0, ended=12.0,
        ))
        clean = self._wait_json("run-clean")
        self.assertIsNone(clean["snapshot"])
        self.assertEqual(clean.get("snapshot_absent"), "clean")

        # excluded_only
        wt_e, base_e = worktree.create(self.repo, cfg, "run-excl")
        self.addCleanup(worktree.remove, self.repo, wt_e, worktree.branch_for("run-excl"))
        (wt_e / "gen").mkdir()
        (wt_e / "gen/out.bin").write_text("x\n")
        state.save_run(self.repo, state.RunRecord(
            run_id="run-excl", item_id="item-excl", executor="claude", model="sonnet",
            state="exited", outcome="ok", worktree=str(wt_e), base_sha=base_e, started=10.0, ended=12.0,
        ))
        excl = self._wait_json("run-excl")
        self.assertIsNone(excl["snapshot"])
        self.assertEqual(excl.get("snapshot_absent"), "excluded_only")

        # failed (non-RuntimeError exception too: run still settles and records note)
        wt_f, base_f = worktree.create(self.repo, cfg, "run-fail")
        self.addCleanup(worktree.remove, self.repo, wt_f, worktree.branch_for("run-fail"))
        (wt_f / "work.txt").write_text("keep\n")
        state.save_run(self.repo, state.RunRecord(
            run_id="run-fail", item_id="item-fail", executor="claude", model="sonnet",
            state="exited", outcome="ok", worktree=str(wt_f), base_sha=base_f, started=10.0, ended=12.0,
        ))
        with mock.patch.object(worktree, "snapshot", side_effect=ValueError("bad git state")):
            failed = self._wait_json("run-fail")
        self.assertIsNone(failed["snapshot"])
        self.assertEqual(failed.get("snapshot_absent"), "failed")
        self.assertTrue(wt_f.is_dir())
        self.assertTrue(any("snapshot" in n.lower() and "fail" in n.lower() for n in state.load_run(self.repo, "run-fail").notes))

        # unmeasured usage_norm dict collapses to tokens=None (never measured zero)
        state.save_run(self.repo, state.RunRecord(
            run_id="run-unmeas", item_id="item-unmeas", executor="claude", model="sonnet",
            state="exited", outcome="runaway", stop_reason="runaway", worktree="",
            usage_norm={"input": None, "output": None, "cache_read": None, "cache_write": None,
                        "requests": None, "total": None, "ceiling": 100.0, "ceiling_source": "fixed"},
            started=10.0, ended=12.0,
        ))
        unmeas = self._wait_json("run-unmeas")
        self.assertIsNone(unmeas["tokens"])


class WaitEventsPayloadTests(HermeticTestCase):
    """`ap wait` exposes validated run events on settled runs and timed-out waits."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\nnever_send = [".env", "secrets/"]\ngate_written = ["gen/*"]\n'
        )

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_wait_timeout_emits_live_events_and_excludes_ap_run_from_peek(self):
        cfg = load_config(self.repo)
        wt, base = worktree.create(self.repo, cfg, "run-live-ev")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-live-ev"))
        ev_file = wt / ".ap-run" / "events.jsonl"
        ev_file.parent.mkdir(parents=True)
        dup = json.dumps({"category": "blocker", "summary": "waiting on schema", "blocking": True})
        bad = json.dumps({"category": "scope", "summary": "bad", "blocking": False, "paths": ["secrets/k.txt"]})
        ev_file.write_text(f"{dup}\n{dup}\n{bad}\n")

        state.save_run(self.repo, state.RunRecord(
            run_id="run-live-ev", item_id="item-live-ev", executor="claude", model="sonnet",
            state="running", supervisor_pid=os.getpid(),
            supervisor_fingerprint=state.pid_fingerprint(os.getpid()),
            worktree=str(wt), branch=worktree.branch_for("run-live-ev"), base_sha=base, started=time.time(),
        ))
        code, out, err = self._run_cli("wait", "run-live-ev", "--timeout", "0", "--poll", "0.01")
        self.assertEqual(code, 3, err)
        payload = json.loads(out.strip())
        self.assertEqual(payload["status"], "timeout")
        self.assertEqual(payload["events"], [{"category": "blocker", "summary": "waiting on schema", "blocking": True}])
        self.assertEqual(payload["events_rejected"], 1)
        self.assertTrue(payload["blocked"])
        self.assertEqual(payload["dirty_files"], 0)
        self.assertEqual(payload["changed_paths"], [])

        # Live run with no events file has empty events, 0 rejected, blocked=False.
        wt_empty, base_empty = worktree.create(self.repo, cfg, "run-live-noev")
        self.addCleanup(worktree.remove, self.repo, wt_empty, worktree.branch_for("run-live-noev"))
        state.save_run(self.repo, state.RunRecord(
            run_id="run-live-noev", item_id="item-live-noev", executor="claude", model="sonnet",
            state="running", supervisor_pid=os.getpid(),
            supervisor_fingerprint=state.pid_fingerprint(os.getpid()),
            worktree=str(wt_empty), branch=worktree.branch_for("run-live-noev"), base_sha=base_empty, started=time.time(),
        ))
        code2, out2, err2 = self._run_cli("wait", "run-live-noev", "--timeout", "0", "--poll", "0.01")
        self.assertEqual(code2, 3, err2)
        payload2 = json.loads(out2.strip())
        self.assertEqual(payload2["events"], [])
        self.assertEqual(payload2["events_rejected"], 0)
        self.assertFalse(payload2["blocked"])

    def test_wait_pool_timeout_isolates_events_across_concurrent_live_runs(self):
        cfg = load_config(self.repo)
        wt_a, base_a = worktree.create(self.repo, cfg, "run-pool-a")
        wt_b, base_b = worktree.create(self.repo, cfg, "run-pool-b")
        self.addCleanup(worktree.remove, self.repo, wt_a, worktree.branch_for("run-pool-a"))
        self.addCleanup(worktree.remove, self.repo, wt_b, worktree.branch_for("run-pool-b"))
        (wt_a / ".ap-run").mkdir()
        (wt_a / ".ap-run" / "events.jsonl").write_text(
            json.dumps({"category": "blocker", "summary": "only A", "blocking": True}) + "\n"
        )
        (wt_b / ".ap-run").mkdir()
        (wt_b / ".ap-run" / "events.jsonl").write_text(
            json.dumps({"category": "note", "summary": "only B", "blocking": False}) + "\n"
        )
        for rid, wt, base in (("run-pool-a", wt_a, base_a), ("run-pool-b", wt_b, base_b)):
            state.save_run(self.repo, state.RunRecord(
                run_id=rid, item_id=f"item-{rid}", executor="claude", model="sonnet",
                state="running", supervisor_pid=os.getpid(),
                supervisor_fingerprint=state.pid_fingerprint(os.getpid()),
                worktree=str(wt), branch=worktree.branch_for(rid), base_sha=base, started=time.time(),
            ))
        code, out, err = self._run_cli("wait", "--next", "--timeout", "0", "--poll", "0.01")
        self.assertEqual(code, 3, err)
        payload = json.loads(out.strip())
        by_id = {r["run_id"]: r for r in payload["active_runs"]}
        self.assertEqual(by_id["run-pool-a"]["events"], [{"category": "blocker", "summary": "only A", "blocking": True}])
        self.assertTrue(by_id["run-pool-a"]["blocked"])
        self.assertEqual(by_id["run-pool-b"]["events"], [{"category": "note", "summary": "only B", "blocking": False}])
        self.assertFalse(by_id["run-pool-b"]["blocked"])

    def test_wait_settled_with_only_ap_run_events_is_clean_and_survives_report_truncation(self):
        cfg = load_config(self.repo)
        wt, base = worktree.create(self.repo, cfg, "run-trunc")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-trunc"))
        (wt / ".ap-run").mkdir()
        (wt / ".ap-run" / "events.jsonl").write_text(
            json.dumps({"category": "blocker", "summary": "blocked before report", "blocking": True}) + "\n"
        )
        ev = [{"category": "blocker", "summary": "blocked before report", "blocking": True}]
        state.save_run(self.repo, state.RunRecord(
            run_id="run-trunc", item_id="item-trunc", executor="claude", model="sonnet",
            state="exited", outcome="ok", worktree=str(wt), branch=worktree.branch_for("run-trunc"),
            base_sha=base, report="R" * (wait_cmd.REPORT_MAX_CHARS + 500),
            events=ev, events_rejected=0, started=10.0, ended=12.0,
        ))
        code, out, err = self._run_cli("wait", "run-trunc", "--poll", "0.01")
        self.assertEqual(code, 0, err)
        payload = json.loads(out.strip())
        self.assertIsNone(payload["snapshot"])
        self.assertEqual(payload.get("snapshot_absent"), "clean")
        self.assertEqual(payload["diff_stat"]["files"], 0)
        self.assertEqual(payload["excluded"]["count"], 0)
        self.assertTrue(payload.get("report_truncated"))
        self.assertEqual(payload["events"], ev)
        self.assertEqual(payload["events_rejected"], 0)
        self.assertTrue(payload["blocked"])


class ReworkBaseSurvivesAbandonTests(HermeticTestCase):
    """AP-979: `record --outcome abandoned` keeps earlier rework branches for the item, and the
    next `ap run` bases on the newest surviving rework branch; `landed` still cleans them up."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self.cfg = load_config(self.repo)

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _finished_run(self, run_id: str, item_id: str, started: float, attempt: int = 1) -> None:
        wt, base = worktree.create(self.repo, self.cfg, run_id)
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for(run_id))
        (wt / f"{run_id}.txt").write_text("work\n")
        state.save_run(self.repo, state.RunRecord(
            run_id=run_id, item_id=item_id, executor="qwen", model="qwen4-max", cls="small",
            worktree=str(wt), branch=worktree.branch_for(run_id), base_sha=base,
            started=started, ended=started + 1, state="exited", outcome="ok", attempt=attempt,
        ))

    def _record(self, run_id: str, outcome: str, *extra: str) -> None:
        code, _out, err = self._run_cli("record", run_id, "--outcome", outcome, *extra)
        self.assertEqual(code, 0, err)

    def _rework_then_abandon(self, item: str) -> None:
        self._finished_run("run-a", item, 100.0)
        self._record("run-a", "rework", "--cause", "model", "--notes", "fix the null guard")
        self._finished_run("run-b", item, 200.0, attempt=2)
        self._record("run-b", "abandoned")

    def test_abandoned_run_keeps_earlier_rework_branch(self):
        self._rework_then_abandon("AP-T1")
        self.assertTrue(worktree._branch_exists(self.repo, worktree.branch_for("run-a")))
        self.assertFalse(worktree._branch_exists(self.repo, worktree.branch_for("run-b")))
        self.assertFalse(Path(state.load_run(self.repo, "run-b").worktree).exists())

    def test_run_after_abandon_bases_on_surviving_rework_branch_and_inherits_notes(self):
        from agent_pipeline.commands import build
        self._rework_then_abandon("AP-T2")
        prior = build._prior_rework(self.repo, "AP-T2")
        self.assertIsNotNone(prior)
        self.assertEqual(prior.run_id, "run-a")
        with mock.patch("agent_pipeline.supervisor.spawn") as fake_spawn:
            code, out, err = self._run_cli("run", "Implement it", "--item", "AP-T2", "--model", "qwen4-max")
        self.assertEqual(code, 0, err)
        fake_spawn.assert_called_once()
        payload = json.loads(out)
        new = state.load_run(self.repo, payload["run_id"])
        self.addCleanup(worktree.remove, self.repo, Path(new.worktree), new.branch)
        self.assertEqual(payload["base"], worktree.branch_for("run-a"))
        self.assertEqual(payload["attempt"], 2)
        self.assertTrue(payload.get("notes_inherited"))
        self.assertEqual(new.prev_run, "run-a")
        self.assertEqual(new.base_sha, git(self.repo, "rev-parse", worktree.branch_for("run-a")))
        self.assertTrue(Path(new.brief_path).read_text(encoding="utf-8").startswith(
            "## Rework Notes\nfix the null guard\n\n---\n\nImplement it"))

    def test_landed_run_still_cleans_prior_rework_branches(self):
        from agent_pipeline.commands import build
        self._finished_run("run-a", "AP-T3", 100.0)
        self._record("run-a", "rework", "--cause", "model", "--notes", "first")
        self._finished_run("run-b", "AP-T3", 200.0, attempt=2)
        self._record("run-b", "rework", "--cause", "model", "--notes", "second")
        self._finished_run("run-c", "AP-T3", 300.0, attempt=3)
        self._record("run-c", "landed")
        for rid in ("run-a", "run-b", "run-c"):
            self.assertFalse(worktree._branch_exists(self.repo, worktree.branch_for(rid)), rid)
        self.assertIsNone(build._prior_rework(self.repo, "AP-T3"))

    def test_prior_rework_scan_order(self):
        from agent_pipeline.commands import build

        def rec(rid, started, st, branch=True):
            state.save_run(self.repo, state.RunRecord(
                run_id=rid, item_id="AP-T4", executor="qwen", model="qwen4-max", started=started,
                state=st, outcome=st, branch=worktree.branch_for(rid) if branch else None))
            if branch: git(self.repo, "branch", worktree.branch_for(rid))

        rec("run-1", 10.0, "rework")
        rec("run-2", 20.0, "landed", branch=False)
        rec("run-3", 30.0, "rework")
        git(self.repo, "branch", "-D", worktree.branch_for("run-3"))  # newer rework branch deleted by hand
        rec("run-4", 40.0, "abandoned", branch=False)
        # run-3's branch is gone, so the scan continues and hits landed run-2 before run-1.
        self.assertIsNone(build._prior_rework(self.repo, "AP-T4"))
        rec("run-5", 50.0, "rework")
        rec("run-6", 60.0, "abandoned", branch=False)
        self.assertEqual(build._prior_rework(self.repo, "AP-T4").run_id, "run-5")


class RunSpawnFailureCleanupTests(HermeticTestCase):
    """AP-979: a supervisor spawn failure leaves no `starting` record, worktree, branch, or brief."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def _assert_spawn_failure_cleans_up(self, exc: Exception) -> None:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("agent_pipeline.supervisor.spawn", side_effect=exc):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["--repo", str(self.repo), "run", "Do work", "--model", "qwen4-max"])
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertTrue(err.getvalue().startswith("aa: "), err.getvalue())
        self.assertIn(str(exc).splitlines()[0], err.getvalue())
        self.assertEqual(state.list_runs(self.repo), [])
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/heads/task"), "")
        self.assertEqual(len(git(self.repo, "worktree", "list", "--porcelain").split("\n\n")), 1)
        sd = state.state_dir(self.repo)
        self.assertEqual(list((sd / "briefs").glob("*")) if (sd / "briefs").exists() else [], [])
        self.assertEqual(list((sd / "runs").glob("*")) if (sd / "runs").exists() else [], [])

    def test_spawn_oserror_cleans_up(self):
        self._assert_spawn_failure_cleans_up(OSError("cannot exec supervisor"))

    def test_spawn_runtimeerror_cleans_up(self):
        self._assert_spawn_failure_cleans_up(RuntimeError("supervisor handshake failed\nmore detail"))
