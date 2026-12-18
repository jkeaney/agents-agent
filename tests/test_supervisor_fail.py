"""Tests for supervisor failure-path state preservation, signal handling, and early abort."""
import contextlib
import io
import json
import os
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from contextlib import redirect_stderr, suppress
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_pipeline import cli, executors, quota, state, supervisor, worktree
from agent_pipeline.config import load_config
from tests.helpers import HermeticTestCase, copy_repo, git


class SupervisorFailTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self._orig_signals = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(self._restore_signals)

    def _restore_signals(self):
        for sig, handler in self._orig_signals.items():
            signal.signal(sig, handler)

    def test_fail_preserves_worktree_snapshot_diff_stat_ended_and_parsed_output(self):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-fail-1")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-fail-1"))

        (wt / "partial.py").write_text("x = 1\ny = 2\n")

        rec = state.RunRecord(
            run_id="run-fail-1",
            item_id="item-fail-1",
            executor="claude",
            model="sonnet",
            cls="medium",
            worktree=str(wt),
            branch=worktree.branch_for("run-fail-1"),
            base_sha=base_sha,
            started=1000.0,
            state="running",
        )
        state.save_run(self.repo, rec)

        clock = SimpleNamespace(now=lambda: 1042.5, sleep=lambda _: None)
        run = supervisor._Run(self.repo, "run-fail-1", clock=clock)
        run.lines = supervisor._LineBuffer("claude")
        usage = {
            "input_tokens": 120,
            "output_tokens": 30,
            "cache_read_input_tokens": 10,
            "total_tokens": 160,
        }
        run.lines.append(json.dumps({
            "type": "system", "subtype": "init", "session_id": "sess-interrupted", "model": "sonnet",
        }))
        run.lines.append(json.dumps({
            "type": "assistant", "session_id": "sess-interrupted",
            "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Edit"}]},
        }))
        run.lines.append(json.dumps({
            "type": "result", "subtype": "success", "is_error": False,
            "result": "partial report text", "session_id": "sess-interrupted", "usage": usage,
        }))

        try:
            raise SystemExit(128 + signal.SIGTERM)
        except BaseException:
            with redirect_stderr(StringIO()):
                run.fail()

        settled = state.load_run(self.repo, "run-fail-1")
        self.assertEqual(settled.state, "failed")
        self.assertEqual(settled.outcome, "supervisor_error")
        self.assertEqual(settled.ended, 1042.5)
        self.assertEqual(settled.session_id, "sess-interrupted")
        self.assertEqual(settled.report, "partial report text")
        self.assertEqual(settled.usage, usage)
        self.assertIsNotNone(settled.usage_norm)
        self.assertEqual(settled.usage_norm["input"], 120)
        self.assertEqual(settled.usage_norm["output"], 30)
        self.assertEqual(settled.events_seen, 3)
        self.assertEqual(settled.tool_calls, 1)

        self.assertIsNotNone(settled.snapshot)
        self.assertEqual(settled.snapshot, git(wt, "rev-parse", "HEAD"))
        self.assertIn("ap: snapshot run-fail-1 (interrupted)", git(wt, "log", "-1", "--pretty=%s"))
        self.assertIsNotNone(settled.diff_stat)
        self.assertEqual(settled.diff_stat["files"], 1)
        self.assertEqual(settled.diff_stat["insertions"], 2)
        self.assertEqual(settled.diff_stat["paths"], ["partial.py"])

        rows = [
            json.loads(line)
            for line in (state.state_dir(self.repo) / "runs.jsonl").read_text().splitlines()
            if line.strip()
        ]
        end_row = next(r for r in rows if r["event"] == "end")
        attempt_row = next(r for r in rows if r["event"] == "attempt")
        self.assertEqual(end_row["state"], "failed")
        self.assertEqual(end_row["outcome"], "supervisor_error")
        self.assertEqual(end_row["ended"], 1042.5)
        self.assertEqual(end_row["usage_norm"], settled.usage_norm)
        self.assertEqual(attempt_row["wall_s"], 42.5)
        self.assertEqual(attempt_row["tokens"], settled.usage_norm)
        self.assertEqual(attempt_row["diff_stat"], settled.diff_stat)

    def test_save_run_preserving_outcome_survives_concurrent_record(self):
        rec = state.RunRecord(
            run_id="run-race-1", item_id="item-race-1", executor="qwen", model="qwen4-max",
            state="running", started=100.0,
        )
        state.save_run(self.repo, rec)
        loaded = state.load_run(self.repo, "run-race-1")  # supervisor's in-memory snapshot

        # `ap record` abandons the run between the supervisor's load and its next save.
        recorded = state.load_run(self.repo, "run-race-1")
        recorded.state, recorded.outcome = "abandoned", "abandoned"
        state.save_run(self.repo, recorded)

        loaded.usage_norm = {"total": 10}
        state.save_run_preserving_outcome(self.repo, loaded)

        final = state.load_run(self.repo, "run-race-1")
        self.assertEqual(final.state, "abandoned")
        self.assertEqual(final.outcome, "abandoned")
        self.assertEqual(final.usage_norm, {"total": 10})

    def test_patch_run_keeps_each_writer_to_its_own_fields(self):
        """Record and supervisor writes interleave without clobbering each other's fields."""
        rec = state.RunRecord(
            run_id="run-race-2", item_id="item-race-2", executor="qwen", model="qwen4-max",
            state="running", started=100.0,
        )
        state.save_run(self.repo, rec)
        loaded = state.load_run(self.repo, "run-race-2")  # supervisor's in-memory snapshot

        # `ap record` abandons the run (with notes) between the supervisor's load and its save.
        recorded = state.load_run(self.repo, "run-race-2")
        recorded.state, recorded.outcome = "abandoned", "abandoned"
        recorded.notes = [*recorded.notes, "operator stopped it"]
        state.patch_run(self.repo, recorded, state.RECORD_FIELDS, recorded=True)

        # The supervisor's final save lands afterwards, carrying its own measurements.
        loaded.state, loaded.outcome, loaded.ended = "exited", "killed", 150.0
        loaded.usage_norm, loaded.diff_stat = {"total": 42}, {"files": 1, "paths": ["a.py"]}
        loaded.notes = [*loaded.notes, "incomplete: live child at exit"]
        state.patch_run(self.repo, loaded, state.SUPERVISOR_FIELDS)

        final = state.load_run(self.repo, "run-race-2")
        self.assertEqual(final.state, "abandoned")
        self.assertEqual(final.outcome, "abandoned")
        self.assertIn("operator stopped it", final.notes)
        self.assertEqual(final.ended, 150.0)
        self.assertEqual(final.usage_norm, {"total": 42})
        self.assertEqual(final.diff_stat, {"files": 1, "paths": ["a.py"]})

        # And in the other order: a stale record write keeps the supervisor's fields.
        rec2 = state.RunRecord(
            run_id="run-race-3", item_id="item-race-3", executor="qwen", model="qwen4-max",
            state="running", started=100.0,
        )
        state.save_run(self.repo, rec2)
        stale = state.load_run(self.repo, "run-race-3")  # record's in-memory snapshot

        sup = state.load_run(self.repo, "run-race-3")
        sup.state, sup.outcome, sup.ended = "exited", "ok", 180.0
        sup.usage_norm, sup.diff_stat = {"total": 7}, {"files": 2, "paths": ["b.py", "c.py"]}
        state.patch_run(self.repo, sup, state.SUPERVISOR_FIELDS)

        stale.state, stale.outcome = "landed", "landed"
        stale.notes = [*stale.notes, "shipped"]
        state.patch_run(self.repo, stale, state.RECORD_FIELDS, recorded=True)

        final2 = state.load_run(self.repo, "run-race-3")
        self.assertEqual(final2.state, "landed")
        self.assertEqual(final2.outcome, "landed")
        self.assertEqual(final2.notes, ["shipped"])
        self.assertEqual(final2.ended, 180.0)
        self.assertEqual(final2.usage_norm, {"total": 7})
        self.assertEqual(final2.diff_stat, {"files": 2, "paths": ["b.py", "c.py"]})

    def test_main_ignores_sighup_and_traps_sigterm_and_sigint(self):
        observed = {}

        def fake_run(self_run):
            observed["SIGHUP"] = signal.getsignal(signal.SIGHUP)
            observed["SIGTERM"] = signal.getsignal(signal.SIGTERM)
            observed["SIGINT"] = signal.getsignal(signal.SIGINT)

        with mock.patch.object(supervisor._Run, "run", fake_run):
            rc = supervisor.main(self.repo, "run-sig-1")

        self.assertEqual(rc, 0)
        self.assertEqual(observed["SIGHUP"], signal.SIG_IGN)
        self.assertIs(observed["SIGTERM"], supervisor._on_signal)
        self.assertIs(observed["SIGINT"], supervisor._on_signal)

    def _write_fake_script(self, name: str, body: str) -> Path:
        script = self.repo.parent / name
        script.write_text(f"#!{sys.executable}\n{body}")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    def test_stream_error_signal_only_matches_structured_errors(self):
        quota_ev = json.dumps({
            "type": "system", "subtype": "api_error", "retryAttempt": 1, "maxRetries": 10,
            "error": {"status": 429, "message": "429 exceeded_current_quota_error: You've reached your monthly usage limit for this billing cycle"},
        })
        auth_ev = json.dumps({
            "type": "system", "subtype": "api_error", "retryAttempt": 1, "maxRetries": 10,
            "error": {"status": 401, "message": "authentication_error: invalid api key"},
        })
        busy_ev = json.dumps({
            "type": "system", "subtype": "api_error", "retryAttempt": 1, "maxRetries": 10,
            "error": {"status": 503, "message": "503 overloaded_error: Service temporarily unavailable"},
        })
        assistant_ev = json.dumps({
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": 'Saw "api_error": 429 exceeded_current_quota_error You\'ve reached your monthly usage limit'}]},
        })
        tool_result_ev = json.dumps({
            "type": "user",
            "message": {"role": "user", "content": [{"type": "tool_result", "content": 'api_error 429 exceeded_current_quota_error You\'ve reached your monthly usage limit'}]},
        })
        self.assertEqual(executors.stream_error_signal("claude-kimi", quota_ev), "quota")
        self.assertEqual(executors.stream_error_signal("claude-kimi", auth_ev), "auth")
        self.assertIsNone(executors.stream_error_signal("claude-kimi", busy_ev))
        self.assertIsNone(executors.stream_error_signal("claude-kimi", assistant_ev))
        self.assertIsNone(executors.stream_error_signal("claude-kimi", tool_result_ev))

        retry_429 = json.dumps({
            "type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10,
            "retry_delay_ms": 35054, "error_status": 429, "error": "rate_limit",
            "session_id": "9ac252da-baae-4d9e-90ee-2cc9a5602685",
        })
        retry_401 = json.dumps({"type": "system", "subtype": "api_retry", "error_status": 401, "error": "authentication_error"})
        retry_403 = json.dumps({"type": "system", "subtype": "api_retry", "error_status": 403, "error": "permission_error"})
        retry_503 = json.dumps({"type": "system", "subtype": "api_retry", "error_status": 503, "error": "overloaded"})
        retry_529 = json.dumps({"type": "system", "subtype": "api_retry", "error_status": 529, "error": "overloaded_error"})
        self.assertEqual(executors.stream_error_signal("claude-kimi", retry_429), "quota")
        self.assertEqual(executors.stream_error_signal("claude-kimi", retry_401), "auth")
        self.assertEqual(executors.stream_error_signal("claude-kimi", retry_403), "auth")
        self.assertIsNone(executors.stream_error_signal("claude-kimi", retry_503))
        self.assertIsNone(executors.stream_error_signal("claude-kimi", retry_529))

    def test_streaming_api_error_quota_aborts_early_and_pauses_quota(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\n'
            '[accounts]\nenabled = ["claude", "claude-kimi"]\n'
            '[profiles.kimi]\n'
            'base_url = "https://api.kimi.com/coding/"\n'
            'key_env = "KIMI_API_KEY"\n'
            'key_as = "ANTHROPIC_API_KEY"\n'
            'model = "kimi-for-coding"\n'
        )
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-kimi-quota")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-kimi-quota"))
        brief = state.state_dir(self.repo) / "briefs" / "run-kimi-quota.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")

        fake = self._write_fake_script("fake_kimi_quota.py", """
import json, time
print(json.dumps({"type": "system", "subtype": "init", "session_id": "kimi-sess-1", "model": "kimi-for-coding"}), flush=True)
print(json.dumps({
    "type": "system", "subtype": "api_error", "retryAttempt": 1, "maxRetries": 10,
    "error": {"status": 429, "message": "429 exceeded_current_quota_error: You've reached your monthly usage limit for this billing cycle"},
}), flush=True)
time.sleep(60)
""")
        rec = state.RunRecord(
            run_id="run-kimi-quota", item_id="item-kimi-quota", executor="claude-kimi", model="kimi-for-coding",
            account="claude-kimi", cls="small", worktree=str(wt), branch=worktree.branch_for("run-kimi-quota"),
            base_sha=base_sha, brief_path=str(brief), started=time.time(), effort="default",
        )
        state.save_run(self.repo, rec)

        t0 = time.monotonic()
        with mock.patch.dict(os.environ, {
            "AP_EXECUTOR_CLAUDE": str(fake),
            "KIMI_API_KEY": "sk-kim-test",
            "AP_POLL_S": "0.05",
        }):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-kimi-quota", poll_s=0.05)
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 10.0)
        self.assertEqual((done.state, done.outcome, done.stop_reason), ("exited", "quota", "quota"))
        self.assertEqual(done.session_id, "kimi-sess-1")

        book = quota.QuotaBook(self.repo, cfg.quota)
        self.assertEqual(book.status("claude-kimi", time.time(), groups=("code",)), "paused")
        rows = [json.loads(ln) for ln in (state.state_dir(self.repo) / "runs.jsonl").read_text().splitlines() if ln.strip()]
        end_row = next(r for r in rows if r["event"] == "end" and r["run_id"] == "run-kimi-quota")
        self.assertEqual(end_row.get("quota_window"), "monthly:code")
        self.assertIsNotNone(end_row.get("paused_until"))

    def test_streaming_api_error_transient_503_does_not_abort_early(self):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-claude-503")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-claude-503"))
        brief = state.state_dir(self.repo) / "briefs" / "run-claude-503.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")

        fake = self._write_fake_script("fake_claude_503.py", """
import json, time
print(json.dumps({"type": "system", "subtype": "init", "session_id": "claude-sess-503", "model": "sonnet"}), flush=True)
print(json.dumps({
    "type": "system", "subtype": "api_error", "retryAttempt": 1, "maxRetries": 10,
    "error": {"status": 503, "message": "503 overloaded_error: Service temporarily unavailable"},
}), flush=True)
time.sleep(0.3)
print(json.dumps({
    "type": "assistant", "session_id": "claude-sess-503",
    "message": {"role": "assistant", "content": [{"type": "text", "text": "Discussing api_error: 429 exceeded_current_quota_error You've reached your monthly usage limit"}]},
}), flush=True)
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
    "result": "recovered after retry", "session_id": "claude-sess-503",
    "usage": {"input_tokens": 50, "output_tokens": 10},
}), flush=True)
""")
        rec = state.RunRecord(
            run_id="run-claude-503", item_id="item-claude-503", executor="claude", model="sonnet",
            account="claude", cls="small", worktree=str(wt), branch=worktree.branch_for("run-claude-503"),
            base_sha=base_sha, brief_path=str(brief), started=time.time(), effort="default",
        )
        state.save_run(self.repo, rec)

        with mock.patch.dict(os.environ, {
            "AP_EXECUTOR_CLAUDE": str(fake),
            "AP_POLL_S": "0.05",
        }):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-claude-503", poll_s=0.05)

        self.assertEqual((done.state, done.outcome, done.stop_reason, done.exit_code), ("exited", "ok", "completed", 0))
        self.assertEqual(done.report, "recovered after retry")
        book = quota.QuotaBook(self.repo, cfg.quota)
        self.assertEqual(book.status("claude", time.time()), "open")

    def test_streaming_api_retry_rate_limit_aborts_early_and_pauses_quota(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\n'
            '[accounts]\nenabled = ["claude", "claude-kimi"]\n'
            '[profiles.kimi]\n'
            'base_url = "https://api.kimi.com/coding/"\n'
            'key_env = "KIMI_API_KEY"\n'
            'key_as = "ANTHROPIC_API_KEY"\n'
            'model = "kimi-for-coding"\n'
        )
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-kimi-retry")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-kimi-retry"))
        brief = state.state_dir(self.repo) / "briefs" / "run-kimi-retry.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")

        fake = self._write_fake_script("fake_kimi_api_retry.py", """
import json, time
print(json.dumps({
    "type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10,
    "retry_delay_ms": 35054, "error_status": 429, "error": "rate_limit",
    "session_id": "9ac252da-baae-4d9e-90ee-2cc9a5602685",
    "uuid": "5ce512d4-65e0-4ec6-ae41-ddaaada83b13",
    "written_at": "2026-12-09T03:57:10.234Z",
}), flush=True)
time.sleep(60)
""")
        rec = state.RunRecord(
            run_id="run-kimi-retry", item_id="item-kimi-retry", executor="claude-kimi", model="kimi-for-coding",
            account="claude-kimi", cls="small", worktree=str(wt), branch=worktree.branch_for("run-kimi-retry"),
            base_sha=base_sha, brief_path=str(brief), started=time.time(), effort="default",
        )
        state.save_run(self.repo, rec)

        t0 = time.monotonic()
        with mock.patch.dict(os.environ, {
            "AP_EXECUTOR_CLAUDE": str(fake),
            "KIMI_API_KEY": "sk-kim-test",
            "AP_POLL_S": "0.05",
        }):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-kimi-retry", poll_s=0.05)
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 10.0)
        self.assertEqual((done.state, done.outcome, done.stop_reason), ("exited", "quota", "quota"))
        self.assertEqual(done.session_id, "9ac252da-baae-4d9e-90ee-2cc9a5602685")

        book = quota.QuotaBook(self.repo, cfg.quota)
        self.assertEqual(book.status("claude-kimi", time.time(), groups=("code",)), "paused")
        rows = [json.loads(ln) for ln in (state.state_dir(self.repo) / "runs.jsonl").read_text().splitlines() if ln.strip()]
        end_row = next(r for r in rows if r["event"] == "end" and r["run_id"] == "run-kimi-retry")
        self.assertIsNotNone(end_row.get("quota_window"))
        self.assertIsNotNone(end_row.get("paused_until"))

    def test_ceiling_exceeded_snapshots_worktree_and_writes_stub_report(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate_written = ["gen/*"]\n'
            '[accounts]\nenabled = ["claude"]\n'
            '[limits]\ntokens_small = 100\n'
        )
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-ceil-1")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-ceil-1"))
        brief = state.state_dir(self.repo) / "briefs" / "run-ceil-1.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")

        fake = self._write_fake_script("fake_ceiling.py", """
import json, pathlib, time
pathlib.Path("partial.txt").write_text("partial work\\n")
pathlib.Path("gen").mkdir(exist_ok=True)
pathlib.Path("gen/out.bin").write_text("ignored\\n")
print(json.dumps({
    "type": "assistant",
    "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}],
                "usage": {"input_tokens": 150, "output_tokens": 10}},
}), flush=True)
time.sleep(60)
""")
        rec = state.RunRecord(
            run_id="run-ceil-1", item_id="item-ceil-1", executor="claude", model="sonnet",
            account="claude", cls="small", worktree=str(wt), branch=worktree.branch_for("run-ceil-1"),
            base_sha=base_sha, brief_path=str(brief), started=time.time(), effort="default",
        )
        state.save_run(self.repo, rec)

        with mock.patch.dict(os.environ, {
            "AP_EXECUTOR_CLAUDE": str(fake),
            "AP_POLL_S": "0.05",
        }):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-ceil-1", poll_s=0.05)

        self.assertEqual((done.state, done.outcome, done.stop_reason), ("exited", "ceiling_exceeded", "ceiling_exceeded"))
        self.assertIsNotNone(done.snapshot)
        self.assertEqual((done.diff_stat or {}).get("paths"), ["partial.txt"])
        self.assertIn("STATUS: ceiling_exceeded", done.report or "")
        self.assertIn("partial.txt", done.report or "")


class _SimulatedCrash(BaseException):
    """Test-only abrupt supervisor crash without running fail()."""


class StopCauseMatrixTests(HermeticTestCase):
    """Table-driven verification of every stop cause against every tree state."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate_written = ["gen/*"]\n'
            '[accounts]\nenabled = ["claude"]\n'
            '[limits]\ntokens_small = 100\n'
        )
        self._orig_signals = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(self._restore_signals)
        self.fake_exec = self._write_fake_executor()

    def _restore_signals(self):
        for sig, handler in self._orig_signals.items():
            signal.signal(sig, handler)

    def _write_fake_executor(self) -> Path:
        script = self.repo.parent / "fake_stop_matrix.py"
        script.write_text(f"#!{sys.executable}\n" + """
import json, os, pathlib, time

tree = os.environ.get("TEST_TREE", "clean")
stream = os.environ.get("TEST_STREAM", "usage")
ready = os.environ.get("TEST_READY", "")

if tree == "dirty":
    pathlib.Path("README.md").write_text("changed tracked\\n")
    pathlib.Path("new_file.txt").write_text("new file\\n")
elif tree == "excluded_only":
    pathlib.Path("gen").mkdir(exist_ok=True)
    pathlib.Path("gen/out.bin").write_text("generated\\n")

print(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-matrix", "model": "sonnet"}), flush=True)
if stream == "usage":
    print(json.dumps({
        "type": "assistant", "session_id": "sess-matrix",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}],
                    "usage": {"input_tokens": 40, "output_tokens": 10}},
    }), flush=True)
elif stream == "no_usage_progress":
    print(json.dumps({
        "type": "assistant", "session_id": "sess-matrix",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}]},
    }), flush=True)
elif stream == "ceiling":
    print(json.dumps({
        "type": "assistant", "session_id": "sess-matrix",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}],
                    "usage": {"input_tokens": 150, "output_tokens": 10}},
    }), flush=True)
elif stream == "report_ceiling":
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
        "result": "worker own report", "session_id": "sess-matrix",
        "usage": {"input_tokens": 150, "output_tokens": 10},
    }), flush=True)
elif stream == "report_linger":
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
        "result": "worker own report", "session_id": "sess-matrix",
        "usage": {"input_tokens": 40, "output_tokens": 10},
    }), flush=True)

if ready:
    pathlib.Path(ready).write_text("ready\\n")
time.sleep(60)
""")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    def _run_wait(self, run_id: str) -> dict:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--repo", str(self.repo), "wait", run_id, "--poll", "0.01"])
        self.assertEqual(rc, 0, f"ap wait failed for {run_id}: stderr={err.getvalue()} stdout={out.getvalue()}")
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def _prepare_run(self, run_id: str, started: float = 1000.0):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, run_id)
        branch = worktree.branch_for(run_id)
        self.addCleanup(worktree.remove, self.repo, wt, branch)
        brief = state.state_dir(self.repo) / "briefs" / f"{run_id}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")
        rec = state.RunRecord(
            run_id=run_id, item_id=f"item-{run_id}", executor="claude", model="sonnet",
            account="claude", cls="small", worktree=str(wt), branch=branch,
            base_sha=base_sha, brief_path=str(brief), started=started, deadline=0.0,
            effort="default", supervisor_pid=os.getpid(),
            supervisor_fingerprint=state.pid_fingerprint(os.getpid()),
        )
        state.save_run(self.repo, rec)
        return wt, base_sha, branch

    def _drive_cause(self, run_id: str, cause: str, tree: str, *, stream_override: str | None = None):
        wt, base_sha, branch = self._prepare_run(run_id)
        ready = self.repo.parent / f"{run_id}.ready"
        stream_map = {
            "timeout": "usage",
            "runaway": "none",
            "ceiling_exceeded": "ceiling",
            "sigterm": "usage",
            "orphan": "usage",
        }
        stream = stream_override or stream_map[cause]
        min_events = 1 if stream == "none" else 2
        t0 = 1000.0
        state_box = {"now": t0, "hb_written": False, "signalled": False}
        run_ref: list[supervisor._Run] = []

        def fake_now():
            r = run_ref[0] if run_ref else None
            if r is not None and hasattr(r, "lines") and ready.exists() and r.lines.events_seen >= min_events:
                if cause == "timeout":
                    state_box["now"] = t0 + 901.0  # past small class deadline (900s)
                elif cause == "runaway":
                    state_box["now"] = t0 + 601.0  # past small no-usage guard (600s), before deadline (900s)
                elif cause == "sigterm":
                    state_box["now"] = t0 + 12.0
                    if not state_box["signalled"]:
                        state_box["signalled"] = True
                        raise SystemExit(128 + signal.SIGTERM)
                elif cause == "orphan":
                    if not state_box["hb_written"]:
                        state_box["now"] = t0 + 10.0  # trigger heartbeat persistence
                        if (state.load_run(self.repo, run_id).usage_norm is not None) or stream == "none":
                            state_box["hb_written"] = True
                            raise _SimulatedCrash()
                    else:
                        raise _SimulatedCrash()
            return state_box["now"]

        clock = SimpleNamespace(now=fake_now, sleep=lambda _: None)
        run = supervisor._Run(self.repo, run_id, clock=clock)
        run_ref.append(run)

        env = {
            "AP_EXECUTOR_CLAUDE": str(self.fake_exec),
            "AP_POLL_S": "0.01",
            "AP_HEARTBEAT_S": "1.0",
            "TEST_TREE": tree,
            "TEST_STREAM": stream,
            "TEST_READY": str(ready),
        }
        with mock.patch.dict(os.environ, env):
            if cause == "sigterm":
                try:
                    run.run()
                except SystemExit:
                    with redirect_stderr(StringIO()):
                        run.fail()
            elif cause == "orphan":
                try:
                    run.run()
                except _SimulatedCrash:
                    pass
                # Ensure no leaked child or unclosed pipe after settle_orphan kills it.
                if run.proc is not None:
                    proc, reader = run.proc, run.reader

                    def _cleanup_proc(p=proc, r=reader):
                        if p.poll() is None:
                            supervisor._kill_group(p, p.pid)
                        else:
                            p.wait()
                        if r is not None:
                            r.join(2)
                        if p.stdout and not p.stdout.closed:
                            p.stdout.close()

                    self.addCleanup(_cleanup_proc)
                # Mark supervisor fingerprint stale/mismatched so `ap wait` recovers as orphan.
                live = state.load_run(self.repo, run_id)
                fp = dict(state.pid_fingerprint(os.getpid()) or {})
                fp["start_us"] = [v + 1 for v in (fp.get("start_us") or [1])]
                fp["command"] = "dead-supervisor"
                live.supervisor_fingerprint = fp
                state.save_run(self.repo, live)
            else:
                run.run()
        return wt, base_sha, branch

    def test_stop_causes_matrix_with_fake_executor_and_fake_clock(self):
        causes = [
            ("timeout", "timeout", "timeout", 50),
            ("runaway", "runaway", "runaway", None),
            ("ceiling_exceeded", "ceiling_exceeded", "ceiling_exceeded", 160),
            ("sigterm", "supervisor_error", None, 50),
            ("orphan", "orphaned", None, 50),
        ]
        trees = ("clean", "dirty", "excluded_only")
        for cause, expected_status, expected_stop_reason, expected_total in causes:
            for tree in trees:
                run_id = f"run-mat-{cause}-{tree}"
                with self.subTest(cause=cause, tree=tree):
                    wt, base_sha, branch = self._drive_cause(run_id, cause, tree)
                    payload = self._run_wait(run_id)

                    self.assertEqual(payload["status"], expected_status)
                    if expected_stop_reason is not None:
                        self.assertEqual(payload.get("stop_reason"), expected_stop_reason)

                    if expected_total is None:
                        self.assertIsNone(payload["tokens"], f"{cause}/{tree} tokens should be null, got {payload['tokens']!r}")
                    else:
                        self.assertIsInstance(payload["tokens"], dict)
                        self.assertEqual(payload["tokens"]["total"], expected_total)

                    self.assertIsInstance(payload.get("report"), str, f"{cause}/{tree} missing report")
                    self.assertTrue(payload["report"].startswith("STATUS:"), payload["report"])

                    self.assertIn("snapshot", payload)
                    if tree == "dirty":
                        snap = payload["snapshot"]
                        self.assertIsInstance(snap, str)
                        self.assertNotIn("snapshot_absent", payload)
                        self.assertEqual(git(self.repo, "rev-parse", branch), snap)
                        diff_paths = sorted(git(self.repo, "diff", "--name-only", base_sha, snap).splitlines())
                        self.assertEqual(diff_paths, ["README.md", "new_file.txt"])
                        shutil.rmtree(wt)
                        self.assertFalse(wt.exists())
                        self.assertEqual(git(self.repo, "rev-parse", branch), snap)
                        self.assertEqual(
                            sorted(git(self.repo, "diff", "--name-only", base_sha, snap).splitlines()),
                            ["README.md", "new_file.txt"],
                        )
                    elif tree == "clean":
                        self.assertIsNone(payload["snapshot"])
                        self.assertEqual(payload.get("snapshot_absent"), "clean")
                    elif tree == "excluded_only":
                        self.assertIsNone(payload["snapshot"])
                        self.assertEqual(payload.get("snapshot_absent"), "excluded_only")

    def test_worker_report_preserved_and_no_usage_is_null(self):
        # Worker wrote its own report before ceiling_exceeded and SIGTERM: report is preserved.
        for cause, stream in (("ceiling_exceeded", "report_ceiling"), ("sigterm", "report_linger")):
            run_id = f"run-rep-{cause}"
            with self.subTest(report_cause=cause):
                self._drive_cause(run_id, cause, "clean", stream_override=stream)
                payload = self._run_wait(run_id)
                self.assertEqual(payload.get("report"), "worker own report")

        # No usage seen on timeout, SIGTERM, and orphan yields tokens=None (never a measured zero).
        for cause, stream in (("timeout", "no_usage_progress"), ("sigterm", "none"), ("orphan", "none")):
            run_id = f"run-nousage-{cause}"
            with self.subTest(no_usage_cause=cause):
                self._drive_cause(run_id, cause, "clean", stream_override=stream)
                payload = self._run_wait(run_id)
                self.assertIsNone(payload["tokens"], f"{cause} without usage returned {payload['tokens']!r}")

    def _drive_main(self, run_id: str, trigger):
        """Run `supervisor.main` against the fake worker; once it is streaming, call `trigger()`."""
        self._prepare_run(run_id)
        ready, fired, run_ref = self.repo.parent / f"{run_id}.ready", [], []
        real_run = supervisor._Run

        def fake_now():
            r = run_ref[0] if run_ref else None
            if not fired and r is not None and getattr(r, "lines", None) is not None and ready.exists() and r.lines.events_seen >= 2:
                fired.append(True)
                trigger()
            return 1000.0 + (12.0 if fired else 0.0)

        def make_run(repo, rid):
            run_ref.append(real_run(repo, rid, clock=SimpleNamespace(now=fake_now, sleep=lambda _: time.sleep(0.01))))
            return run_ref[0]

        env = {"AP_EXECUTOR_CLAUDE": str(self.fake_exec), "AP_POLL_S": "0.01", "TEST_TREE": "clean",
               "TEST_STREAM": "usage", "TEST_READY": str(ready)}
        with mock.patch.dict(os.environ, env), mock.patch.object(supervisor, "_Run", make_run), redirect_stderr(StringIO()):
            rc = supervisor.main(self.repo, run_id)
        self.assertEqual(rc, 1)
        self.assertTrue(fired, "trigger never fired")
        if run_ref[0].proc is not None: self.assertIsNotNone(run_ref[0].proc.poll(), "worker survived the supervisor")
        return state.load_run(self.repo, run_id)

    def test_sigterm_and_sigint_record_stop_reason_interrupted(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            run_id = f"run-int-{sig.name.lower()}"
            with self.subTest(signal=sig.name):
                rec = self._drive_main(run_id, lambda s=sig: os.kill(os.getpid(), s))
                self.assertEqual((rec.state, rec.outcome, rec.stop_reason), ("failed", "supervisor_error", "interrupted"))
                payload = self._run_wait(run_id)
                self.assertEqual(payload["status"], "supervisor_error")
                self.assertEqual(payload.get("stop_reason"), "interrupted")
                log = (state.state_dir(self.repo) / "runs.jsonl").read_text().splitlines()
                end = [e for e in map(json.loads, log) if e.get("run_id") == run_id and e.get("event") == "end"]
                self.assertEqual([e.get("cause") for e in end], ["environment"])

    def test_unrelated_supervisor_exception_leaves_stop_reason_unset(self):
        def boom(): raise RuntimeError("boom")
        def other_exit(): raise SystemExit(3)
        for name, trigger in (("runtime_error", boom), ("other_exit", other_exit)):
            run_id = f"run-int-{name.replace('_', '-')}"
            with self.subTest(trigger=name):
                rec = self._drive_main(run_id, trigger)
                self.assertEqual((rec.state, rec.outcome), ("failed", "supervisor_error"))
                self.assertIsNone(rec.stop_reason)
                self.assertNotIn("stop_reason", self._run_wait(run_id))

    def test_snapshot_failure_settles_leaves_worktree_and_records_note(self):
        for cause in ("timeout", "sigterm", "orphan"):
            run_id = f"run-snapfail-{cause}"
            with self.subTest(cause=cause):
                with mock.patch.object(worktree, "snapshot", side_effect=RuntimeError("snapshot boom")):
                    wt, _base_sha, _branch = self._drive_cause(run_id, cause, "dirty")
                    payload = self._run_wait(run_id)

                self.assertIsNone(payload["snapshot"])
                self.assertEqual(payload.get("snapshot_absent"), "failed")
                self.assertTrue(wt.is_dir(), "worktree was removed after snapshot failure")
                self.assertEqual((wt / "new_file.txt").read_text(), "new file\n")
                settled = state.load_run(self.repo, run_id)
                self.assertNotIn(settled.state, state.LIVENESS_STATES)
                self.assertTrue(
                    any("snapshot" in n.lower() and "fail" in n.lower() for n in (settled.notes or [])),
                    settled.notes,
                )


class RunEventsTests(HermeticTestCase):
    """Worker-written `.ap-run/events.jsonl` ingestion, validation, limits, and isolation."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\n'
            'never_send = [".env", "secrets/"]\n'
            'gate_written = ["gen/*"]\n'
            '[accounts]\nenabled = ["claude"]\n'
            '[limits]\ntokens_small = 100\n'
        )
        self._orig_signals = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(self._restore_signals)

    def _restore_signals(self):
        for sig, handler in self._orig_signals.items():
            signal.signal(sig, handler)

    def _write_fake_script(self, name: str, body: str) -> Path:
        script = self.repo.parent / name
        script.write_text(f"#!{sys.executable}\n{body}")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    def _run_wait(self, run_id: str) -> dict:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--repo", str(self.repo), "wait", run_id, "--poll", "0.01"])
        self.assertEqual(rc, 0, f"ap wait failed for {run_id}: {err.getvalue()}")
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def _prepare_run(self, run_id: str, *, for_spawn: bool = False):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, run_id)
        branch = worktree.branch_for(run_id)
        self.addCleanup(worktree.remove, self.repo, wt, branch)
        brief = state.state_dir(self.repo) / "briefs" / f"{run_id}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")
        rec = state.RunRecord(
            run_id=run_id, item_id=f"item-{run_id}", executor="claude", model="sonnet",
            account="claude", cls="small", worktree=str(wt), branch=branch,
            base_sha=base_sha, brief_path=str(brief), started=time.time(), effort="default",
            **({} if for_spawn else {
                "supervisor_pid": os.getpid(),
                "supervisor_fingerprint": state.pid_fingerprint(os.getpid()),
            }),
        )
        state.save_run(self.repo, rec)
        return rec, wt, base_sha, branch

    def test_worker_env_exclusion_scope_non_authority_and_report_truncation(self):
        rec, wt, base_sha, branch = self._prepare_run("run-ev-ok", for_spawn=True)
        env_seen = self.repo.parent / "seen_env.txt"
        fake = self._write_fake_script("fake_ev_ok.py", f"""
import json, os, pathlib
ev_path = os.environ.get("AP_RUN_EVENTS", "")
pathlib.Path({str(env_seen)!r}).write_text(ev_path)
p = pathlib.Path(ev_path)
p.parent.mkdir(parents=True, exist_ok=True)
e1 = {{"category": "blocker", "summary": "missing spec", "blocking": True}}
e2 = {{"category": "scope", "summary": "need gen output", "blocking": False, "paths": ["gen/out.bin"]}}
p.write_text("\\n".join([json.dumps(e1), json.dumps(e1), json.dumps(e2)]) + "\\n")
pathlib.Path("gen").mkdir(exist_ok=True)
pathlib.Path("gen/out.bin").write_text("excluded\\n")
pathlib.Path("work.txt").write_text("real work\\n")
print(json.dumps({{
    "type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
    "result": "X" * 5000, "session_id": "sess-ev-1",
    "usage": {{"input_tokens": 20, "output_tokens": 10}},
}}), flush=True)
""")
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_CLAUDE": str(fake), "AP_POLL_S": "0.05"}):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-ev-ok", poll_s=0.05)

        seen = env_seen.read_text()
        self.assertTrue(os.path.isabs(seen))
        self.assertEqual(seen, os.path.abspath(wt / ".ap-run" / "events.jsonl"))
        # Worker events never alter outcome; scope event never stages excluded paths.
        self.assertEqual(done.outcome, "ok")
        self.assertEqual((done.diff_stat or {}).get("paths"), ["work.txt"])
        self.assertEqual((done.excluded or {}).get("paths"), ["gen/out.bin"])
        committed = git(self.repo, "diff", "--name-only", base_sha, done.snapshot).splitlines()
        self.assertEqual(committed, ["work.txt"])
        self.assertFalse(any(p.startswith(".ap-run") for p in committed))
        self.assertEqual(done.events, [
            {"category": "blocker", "summary": "missing spec", "blocking": True},
            {"category": "scope", "summary": "need gen output", "blocking": False, "paths": ["gen/out.bin"]},
        ])
        self.assertEqual(done.events_rejected, 0)

        # Persisted events survive both report truncation and worktree removal.
        shutil.rmtree(wt)
        payload = self._run_wait("run-ev-ok")
        self.assertTrue(payload.get("report_truncated"))
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["events"], done.events)
        self.assertEqual(payload["events_rejected"], 0)
        self.assertTrue(payload["blocked"])

    def test_events_captured_on_timeout_ceiling_interruption_and_orphan(self):
        fake = self._write_fake_script("fake_ev_stop.py", """
import json, os, pathlib, time
cause = os.environ["TEST_CAUSE"]
ready = os.environ["TEST_READY"]
p = pathlib.Path(os.environ["AP_RUN_EVENTS"])
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps({"category": "blocker", "summary": f"hit wall on {cause}", "blocking": True}) + "\\n")
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s1", "model": "sonnet"}), flush=True)
usage = {"input_tokens": 150, "output_tokens": 10} if cause == "ceiling" else {"input_tokens": 30, "output_tokens": 10}
print(json.dumps({
    "type": "assistant", "session_id": "s1",
    "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}], "usage": usage},
}), flush=True)
pathlib.Path(ready).write_text("ready\\n")
time.sleep(60)
""")
        for cause, expected_status in (
            ("timeout", "timeout"),
            ("ceiling", "ceiling_exceeded"),
            ("sigterm", "supervisor_error"),
            ("orphan", "orphaned"),
        ):
            run_id = f"run-ev-{cause}"
            with self.subTest(cause=cause):
                _rec, wt, _base, _branch = self._prepare_run(run_id)
                ready = self.repo.parent / f"{run_id}.ready"
                t0 = 1000.0
                box = {"now": t0, "done": False}
                run_ref: list[supervisor._Run] = []

                def fake_now(c=cause, r_path=ready, b=box, ref=run_ref, rid=run_id):
                    r = ref[0] if ref else None
                    if r is not None and hasattr(r, "lines") and r_path.exists() and r.lines.events_seen >= 2:
                        if c == "timeout":
                            b["now"] = t0 + 901.0
                        elif c == "sigterm" and not b["done"]:
                            b["now"] = t0 + 10.0
                            b["done"] = True
                            raise SystemExit(128 + signal.SIGTERM)
                        elif c == "orphan":
                            raise _SimulatedCrash()
                    return b["now"]

                run = supervisor._Run(self.repo, run_id, clock=SimpleNamespace(now=fake_now, sleep=lambda _: None))
                run_ref.append(run)
                env = {
                    "AP_EXECUTOR_CLAUDE": str(fake),
                    "AP_POLL_S": "0.01",
                    "TEST_CAUSE": cause,
                    "TEST_READY": str(ready),
                }
                with mock.patch.dict(os.environ, env):
                    if cause == "sigterm":
                        try:
                            run.run()
                        except SystemExit:
                            with redirect_stderr(StringIO()):
                                run.fail()
                    elif cause == "orphan":
                        try:
                            run.run()
                        except _SimulatedCrash:
                            pass
                        if run.proc is not None:
                            proc, reader = run.proc, run.reader

                            def _cleanup(p=proc, r=reader):
                                if p.poll() is None:
                                    supervisor._kill_group(p, p.pid)
                                else:
                                    p.wait()
                                if r is not None:
                                    r.join(2)
                                if p.stdout and not p.stdout.closed:
                                    p.stdout.close()

                            self.addCleanup(_cleanup)
                        live = state.load_run(self.repo, run_id)
                        fp = dict(state.pid_fingerprint(os.getpid()) or {})
                        fp["start_us"] = [v + 1 for v in (fp.get("start_us") or [1])]
                        fp["command"] = "dead-supervisor"
                        live.supervisor_fingerprint = fp
                        state.save_run(self.repo, live)
                    else:
                        run.run()

                payload = self._run_wait(run_id)
                self.assertEqual(payload["status"], expected_status)
                self.assertEqual(payload["events"], [
                    {"category": "blocker", "summary": f"hit wall on {cause}", "blocking": True},
                ])
                self.assertEqual(payload["events_rejected"], 0)
                self.assertTrue(payload["blocked"])
                self.assertIsNone(payload["snapshot"])
                self.assertEqual(payload.get("snapshot_absent"), "clean")
                self.assertEqual(payload["diff_stat"]["files"], 0)

    def test_validation_rejects_malformed_paths_limits_and_symlinks(self):
        cfg = load_config(self.repo)
        wt, _base = worktree.create(self.repo, cfg, "run-ev-val")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-ev-val"))
        ev_file = wt / ".ap-run" / "events.jsonl"
        ev_file.parent.mkdir()

        valid_a = {"category": "note", "summary": "first note", "blocking": False}
        valid_b = {"category": "scope", "summary": "need helper", "blocking": False, "paths": ["src/helper.py"]}
        bad_lines = [
            "not json at all",
            json.dumps(["array", "not", "object"]),
            json.dumps({"category": "blocker", "summary": "missing blocking"}),
            json.dumps({"category": "blocker", "summary": "extra", "blocking": True, "outcome": "ok"}),
            json.dumps({"category": "unknown", "summary": "bad cat", "blocking": True}),
            json.dumps({"category": "blocker", "summary": "bad bool", "blocking": "true"}),
            json.dumps({"category": "blocker", "summary": "int bool", "blocking": 1}),
            json.dumps({"category": "blocker", "summary": "line1\nline2", "blocking": True}),
            json.dumps({"category": "blocker", "summary": "x" * 201, "blocking": True}),
            json.dumps({"category": "blocker", "summary": "   ", "blocking": True}),
            json.dumps({"category": "scope", "summary": "str paths", "blocking": True, "paths": "a.py"}),
            json.dumps({"category": "scope", "summary": "too many", "blocking": True, "paths": [f"f{i}.py" for i in range(21)]}),
            json.dumps({"category": "scope", "summary": "abs path", "blocking": True, "paths": ["/etc/passwd"]}),
            json.dumps({"category": "scope", "summary": "traversal", "blocking": True, "paths": ["../outside.py"]}),
            json.dumps({"category": "scope", "summary": "inner traversal", "blocking": True, "paths": ["a/../b.py"]}),
            json.dumps({"category": "scope", "summary": "never_send file", "blocking": True, "paths": [".env"]}),
            json.dumps({"category": "scope", "summary": "never_send dot-slash", "blocking": True, "paths": ["./.env"]}),
            json.dumps({"category": "scope", "summary": "never_send dir", "blocking": True, "paths": ["secrets/api.key"]}),
            json.dumps({"category": "scope", "summary": "never_send dir bare", "blocking": True, "paths": ["secrets"]}),
            json.dumps({"category": "scope", "summary": "mixed with never_send", "blocking": True, "paths": ["ok.py", "secrets/a"]}),
        ]
        ev_file.write_text("\n".join([
            json.dumps(valid_a),
            json.dumps(valid_a),  # consecutive duplicate collapses without rejection
            *bad_lines,
            json.dumps(valid_b),
            json.dumps(valid_a),  # non-consecutive repeat preserved
        ]) + "\n")

        events, rejected, _ = supervisor.read_run_events(wt, never_send=cfg.never_send)
        self.assertEqual(events, [valid_a, valid_b, valid_a])
        self.assertEqual(rejected, len(bad_lines))
        self.assertFalse(any(e.get("blocking") for e in events))

        # 50-event cap: 55 valid events -> 50 accepted, 5 dropped and counted.
        ev_file.write_text("\n".join(
            json.dumps({"category": "note", "summary": f"msg {i}", "blocking": False}) for i in range(55)
        ) + "\n")
        events_50, rej_50, _ = supervisor.read_run_events(wt, never_send=cfg.never_send)
        self.assertEqual(len(events_50), 50)
        self.assertEqual(rej_50, 5)

        # 64 KB cap: file > 64 KB drops everything beyond 64 KB and counts it.
        big_paths = [f"dir/{'p' * 180}_{j}.py" for j in range(15)]
        line_3k = json.dumps({"category": "scope", "summary": "big", "blocking": False, "paths": big_paths})
        ev_file.write_text("\n".join([line_3k] * 30) + "\n")  # ~90 KB
        self.assertGreater(ev_file.stat().st_size, 64 * 1024)
        events_64k, rej_64k, _ = supervisor.read_run_events(wt, never_send=cfg.never_send)
        self.assertGreater(len(events_64k), 0)
        self.assertLess(len(events_64k), 30)
        self.assertGreaterEqual(rej_64k, 1)

        # Symlink file rejected as a whole.
        outside = self.repo.parent / "outside_events.jsonl"
        outside.write_text(json.dumps(valid_a) + "\n")
        ev_file.unlink()
        ev_file.symlink_to(outside)
        events_symf, rej_symf, _ = supervisor.read_run_events(wt, never_send=cfg.never_send)
        self.assertEqual(events_symf, [])
        self.assertGreaterEqual(rej_symf, 1)

        # FIFO rejected without hanging.
        ev_file.unlink()
        os.mkfifo(ev_file)
        events_fifo, rej_fifo, _ = supervisor.read_run_events(wt, never_send=cfg.never_send)
        self.assertEqual(events_fifo, [])
        self.assertGreaterEqual(rej_fifo, 1)

        # Symlink `.ap-run` directory rejected as a whole.
        outside_dir = self.repo.parent / "outside_ap_run"
        outside_dir.mkdir()
        (outside_dir / "events.jsonl").write_text(json.dumps(valid_a) + "\n")
        shutil.rmtree(wt / ".ap-run")
        (wt / ".ap-run").symlink_to(outside_dir)
        events_symd, rej_symd, _ = supervisor.read_run_events(wt, never_send=cfg.never_send)
        self.assertEqual(events_symd, [])
        self.assertGreaterEqual(rej_symd, 1)

    def test_legacy_worker_and_legacy_record_have_empty_events(self):
        rec, wt, _base, _branch = self._prepare_run("run-legacy-worker", for_spawn=True)
        fake = self._write_fake_script("fake_legacy.py", """
import json
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
    "result": "done", "session_id": "sess-leg", "usage": {"input_tokens": 10, "output_tokens": 5},
}), flush=True)
""")
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_CLAUDE": str(fake), "AP_POLL_S": "0.05"}):
            supervisor.spawn(self.repo, rec)
            done = supervisor.wait(self.repo, "run-legacy-worker", poll_s=0.05)

        self.assertEqual(done.outcome, "ok")
        self.assertEqual(done.events, [])
        self.assertEqual(done.events_rejected, 0)
        payload = self._run_wait("run-legacy-worker")
        self.assertEqual(payload["events"], [])
        self.assertEqual(payload["events_rejected"], 0)
        self.assertFalse(payload["blocked"])

        # Legacy on-disk run JSON missing `events` and `events_rejected` keys.
        raw_path = state.runs_dir(self.repo) / "run-legacy-disk.json"
        raw_path.write_text(json.dumps({
            "run_id": "run-legacy-disk", "item_id": "item-leg", "executor": "claude",
            "model": "sonnet", "state": "exited", "outcome": "ok", "started": 1.0, "ended": 2.0,
        }))
        payload_disk = self._run_wait("run-legacy-disk")
        self.assertEqual(payload_disk["events"], [])
        self.assertEqual(payload_disk["events_rejected"], 0)
        self.assertFalse(payload_disk["blocked"])

    def test_concurrent_runs_see_only_their_own_events(self):
        rec_a, _wt_a, _base_a, _br_a = self._prepare_run("run-conc-a", for_spawn=True)
        rec_b, _wt_b, _base_b, _br_b = self._prepare_run("run-conc-b", for_spawn=True)
        fake = self._write_fake_script("fake_conc.py", """
import json, os, pathlib, time
rid = os.environ["AP_RUN_ID"]
p = pathlib.Path(os.environ["AP_RUN_EVENTS"])
p.parent.mkdir(parents=True, exist_ok=True)
ev = ({"category": "blocker", "summary": f"from {rid}", "blocking": True}
      if rid.endswith("-a") else
      {"category": "note", "summary": f"from {rid}", "blocking": False})
p.write_text(json.dumps(ev) + "\\n")
time.sleep(0.15)
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
    "result": f"done {rid}", "session_id": f"sess-{rid}", "usage": {"input_tokens": 10, "output_tokens": 5},
}), flush=True)
""")
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_CLAUDE": str(fake), "AP_POLL_S": "0.05"}):
            supervisor.spawn(self.repo, rec_a)
            supervisor.spawn(self.repo, rec_b)
            supervisor.wait(self.repo, "run-conc-a", poll_s=0.05)
            supervisor.wait(self.repo, "run-conc-b", poll_s=0.05)

        pa = self._run_wait("run-conc-a")
        pb = self._run_wait("run-conc-b")
        self.assertEqual(pa["events"], [{"category": "blocker", "summary": "from run-conc-a", "blocking": True}])
        self.assertTrue(pa["blocked"])
        self.assertEqual(pb["events"], [{"category": "note", "summary": "from run-conc-b", "blocking": False}])
        self.assertFalse(pb["blocked"])

    def test_worker_committed_run_meta_never_reaches_snapshot_in_sparse_or_wall_mode(self):
        fake = self._write_fake_script("fake_ev_commit.py", """
import json, os, pathlib, subprocess
p = pathlib.Path(os.environ["AP_RUN_EVENTS"])
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps({"category": "blocker", "summary": "committed by worker", "blocking": True}) + "\\n")
pathlib.Path("work.txt").write_text("real work\\n")
ident = ["-c", "user.name=w", "-c", "user.email=w@example.com", "-c", "commit.gpgsign=false"]
status = subprocess.run(["git", "status", "--porcelain=v1", "--untracked-files=all"], capture_output=True, text=True).stdout
pathlib.Path(os.environ["TEST_STATUS"]).write_text(status)
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "add", "-f", "--", ".ap-run/events.jsonl"], check=True)
subprocess.run(["git", *ident, "commit", "-qm", "worker commit"], check=True)
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
    "result": "done", "session_id": "sess-commit", "usage": {"input_tokens": 10, "output_tokens": 5},
}), flush=True)
""")
        for mode in ("sparse", "wall"):
            with self.subTest(mode=mode):
                (self.repo / ".agent-pipeline.toml").write_text(
                    f'[project]\ntrunk = "trunk"\nnever_send_mode = "{mode}"\n'
                    'never_send = [".env", "secrets/"]\n'
                    '[accounts]\nenabled = ["claude"]\n'
                )
                run_id = f"run-ev-commit-{mode}"
                rec, wt, base_sha, branch = self._prepare_run(run_id, for_spawn=True)
                status_file = self.repo.parent / f"{run_id}.status"
                env = {"AP_EXECUTOR_CLAUDE": str(fake), "AP_POLL_S": "0.05", "TEST_STATUS": str(status_file)}
                with mock.patch.dict(os.environ, env):
                    supervisor.spawn(self.repo, rec)
                    done = supervisor.wait(self.repo, run_id, poll_s=0.05)

                self.assertEqual(done.outcome, "ok")
                tip = git(self.repo, "rev-parse", branch)
                for ref in (tip, done.snapshot):
                    self.assertIsNotNone(ref)
                    committed = git(self.repo, "diff", "--name-only", base_sha, ref).splitlines()
                    self.assertEqual(committed, ["work.txt"])
                    self.assertEqual(git(self.repo, "ls-tree", "-r", "--name-only", ref, "--", ".ap-run"), "")
                self.assertEqual(done.events, [{"category": "blocker", "summary": "committed by worker", "blocking": True}])
                self.assertEqual((done.diff_stat or {}).get("paths"), ["work.txt"])
                self.assertNotIn(".ap-run", status_file.read_text())

    def test_wall_return_is_none_when_only_run_meta_was_committed(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\nnever_send_mode = "wall"\nnever_send = [".env", "secrets/"]\n'
        )
        (self.repo / "secrets").mkdir(exist_ok=True)
        (self.repo / "secrets" / "k.txt").write_text("withheld\n")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
            "commit", "-qm", "seed withheld")
        cfg = load_config(self.repo)
        wt, base = worktree.create(self.repo, cfg, "run-wall-meta")
        branch = worktree.branch_for("run-wall-meta")
        self.addCleanup(worktree.remove, self.repo, wt, branch)
        (wt / ".ap-run").mkdir()
        (wt / ".ap-run" / "events.jsonl").write_text('{"category": "note", "summary": "n", "blocking": false}\n')
        git(wt, "add", "-f", "--", ".ap-run/events.jsonl")
        git(wt, "-c", "user.name=w", "-c", "user.email=w@example.com", "-c", "commit.gpgsign=false", "commit", "-qm", "meta only")
        wall = worktree._wall_of(self.repo, wt)
        self.assertIsNotNone(wall)
        self.assertNotEqual(git(wt, "rev-parse", "HEAD"), wall[2])
        self.assertIsNone(worktree._wall_return(self.repo, wt, wall, "ap: snapshot run-wall-meta"))
        # snapshot() must not leak the wall-local commit it makes while removing run metadata.
        self.assertIsNone(worktree.snapshot(wt, "ap: snapshot run-wall-meta", repo=self.repo))
        self.assertFalse(worktree._branch_exists(self.repo, branch))
        self.assertEqual(worktree.diff_stat(wt, base, repo=self.repo)["files"], 0)

    def test_wall_snapshot_with_real_change_returns_task_branch_commit(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\nnever_send_mode = "wall"\nnever_send = [".env", "secrets/"]\n'
        )
        (self.repo / "secrets").mkdir(exist_ok=True)
        (self.repo / "secrets" / "k.txt").write_text("withheld\n")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
            "commit", "-qm", "seed withheld")
        cfg = load_config(self.repo)
        wt, base = worktree.create(self.repo, cfg, "run-wall-real")
        branch = worktree.branch_for("run-wall-real")
        self.addCleanup(worktree.remove, self.repo, wt, branch)
        (wt / ".ap-run").mkdir()
        (wt / ".ap-run" / "events.jsonl").write_text('{"category": "note", "summary": "n", "blocking": false}\n')
        (wt / "work.txt").write_text("real\n")
        snap = worktree.snapshot(wt, "ap: snapshot run-wall-real", repo=self.repo)
        self.assertEqual(snap, git(self.repo, "rev-parse", branch))
        self.assertEqual(git(self.repo, "diff", "--name-only", base, snap).splitlines(), ["work.txt"])

    def test_summary_with_control_characters_is_rejected(self):
        cfg = load_config(self.repo)
        wt, _base = worktree.create(self.repo, cfg, "run-ev-ctrl")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-ev-ctrl"))
        ev_file = wt / ".ap-run" / "events.jsonl"
        ev_file.parent.mkdir()
        ok = {"category": "note", "summary": "plain text, unicode ok: é", "blocking": False}
        bad = [
            {"category": "blocker", "summary": "\x1b[31mred alert\x1b[0m", "blocking": True},
            {"category": "blocker", "summary": "tab\there", "blocking": True},
            {"category": "blocker", "summary": "bell\x07", "blocking": True},
            {"category": "blocker", "summary": "del\x7f", "blocking": True},
            {"category": "blocker", "summary": "nul\x00", "blocking": True},
        ]
        ev_file.write_text("\n".join(json.dumps(e) for e in [ok, *bad]) + "\n")
        events, rejected, _ = supervisor.read_run_events(wt, never_send=cfg.never_send)
        self.assertEqual(events, [ok])
        self.assertEqual(rejected, len(bad))


class SilenceDeclarationTests(HermeticTestCase):
    """AP-944: one bounded `silence` event moves only the no-usage runaway horizon."""

    T0, STEP = 1000.0, 30.0  # small class: runaway guard 600s, deadline 900s

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\nnever_send = [".env"]\n'
            '[accounts]\nenabled = ["claude"]\n'
            '[limits]\ntokens_small = 100\n'
        )
        self._orig_signals = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in self._orig_signals.items()])
        self.fake = self.repo.parent / "fake_silence.py"
        self.fake.write_text(f"#!{sys.executable}\n" + """
import json, os, pathlib, time
p = pathlib.Path(os.environ["AP_RUN_EVENTS"])
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text("".join(line + "\\n" for line in json.loads(os.environ["TEST_EVENTS"])))
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s-sil", "model": "sonnet"}), flush=True)
pathlib.Path(os.environ["TEST_READY"]).write_text("ready\\n")
go = pathlib.Path(os.environ["TEST_GO"])
for _ in range(6000):
    if go.exists():
        print(json.dumps({
            "type": "assistant", "session_id": "s-sil",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "built"}],
                        "usage": {"input_tokens": 150, "output_tokens": 10}},
        }), flush=True)
        break
    time.sleep(0.01)
time.sleep(60)
""")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)

    @staticmethod
    def _silence(seconds, summary="full build sweep", **extra):
        return {"category": "silence", "summary": summary, "blocking": False, "seconds": seconds, **extra}

    def _drive(self, run_id: str, events: list, *, go_at: float | None = None):
        """Run the real watch loop with a stepping fake clock; return (record, time of the stopping check)."""
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, run_id)
        branch = worktree.branch_for(run_id)
        self.addCleanup(worktree.remove, self.repo, wt, branch)
        brief = state.state_dir(self.repo) / "briefs" / f"{run_id}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")
        state.save_run(self.repo, state.RunRecord(
            run_id=run_id, item_id=f"item-{run_id}", executor="claude", model="sonnet", account="claude",
            cls="small", worktree=str(wt), branch=branch, base_sha=base_sha, brief_path=str(brief),
            started=self.T0, deadline=0.0, effort="default", supervisor_pid=os.getpid(),
            supervisor_fingerprint=state.pid_fingerprint(os.getpid()),
        ))
        ready, go = self.repo.parent / f"{run_id}.ready", self.repo.parent / f"{run_id}.go"
        box, ref, times = {"now": self.T0}, [], []

        def fake_now():
            r = ref[0] if ref else None
            if r is not None and hasattr(r, "lines") and ready.exists():
                if go_at is not None and box["now"] >= go_at:
                    go.touch()
                    if not r.lines.progress()[3]:  # hold the clock until the usage line is parsed
                        times.append(box["now"]); return box["now"]
                box["now"] += self.STEP
                times.append(box["now"])
            return box["now"]

        run = supervisor._Run(self.repo, run_id, clock=SimpleNamespace(now=fake_now, sleep=lambda _: None))
        ref.append(run)
        env = {"AP_EXECUTOR_CLAUDE": str(self.fake), "AP_POLL_S": "0.002", "AP_HEARTBEAT_S": "1.0",
               "TEST_EVENTS": json.dumps([e if isinstance(e, str) else json.dumps(e) for e in events]),
               "TEST_READY": str(ready), "TEST_GO": str(go)}
        with mock.patch.dict(os.environ, env):
            run.run()
        # times[-1] is _finish's own clock read; times[-2] is the loop check that stopped the run.
        return state.load_run(self.repo, run_id), times[-2]

    def _run_wait(self, run_id: str) -> dict:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--repo", str(self.repo), "wait", run_id, "--poll", "0.01"])
        self.assertEqual(rc, 0, err.getvalue())
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def _runaway_notes(self, rec):
        return [n for n in rec.notes or () if n.startswith("runaway:")]

    def test_absent_declaration_runaway_fires_at_usual_time(self):
        rec, stop_at = self._drive("run-sil-absent", [{"category": "note", "summary": "starting", "blocking": False}])
        self.assertEqual(rec.stop_reason, "runaway")
        self.assertEqual(rec.outcome, "runaway")
        self.assertEqual(stop_at, self.T0 + 600)
        self.assertEqual(self._runaway_notes(rec), ["runaway: no usage after 10m"])

    def test_valid_declaration_moves_runaway_to_declared_horizon(self):
        rec, stop_at = self._drive("run-sil-valid", [self._silence(750)])
        declared_at = self.T0 + self.STEP  # first heartbeat after the event was written
        self.assertEqual(rec.stop_reason, "runaway")
        self.assertEqual(stop_at, declared_at + 750)  # not at T0 + 600, not before the horizon
        [note] = self._runaway_notes(rec)
        self.assertTrue(note.startswith("runaway: no usage after "), note)
        self.assertIn("full build sweep", note)
        payload = self._run_wait("run-sil-valid")
        self.assertEqual(payload["stop_reason"], "runaway")
        self.assertEqual(payload["events"], [self._silence(750)])
        self.assertEqual(payload["events"][0]["summary"], "full build sweep")
        self.assertEqual(payload["events_rejected"], 0)
        self.assertFalse(payload["blocked"])

    def test_expired_declaration_fires_guard_right_after(self):
        rec, stop_at = self._drive("run-sil-expired", [self._silence(30, "quick lint")])
        self.assertEqual(rec.stop_reason, "runaway")
        self.assertEqual(stop_at, self.T0 + self.STEP + 30)
        [note] = self._runaway_notes(rec)
        self.assertIn("quick lint", note)

    def test_second_declaration_ignored_and_counted(self):
        rec, stop_at = self._drive("run-sil-second", [self._silence(750), self._silence(50, "sneaky second")])
        self.assertEqual(rec.stop_reason, "runaway")
        self.assertEqual(stop_at, self.T0 + self.STEP + 750)
        self.assertNotIn("sneaky", self._runaway_notes(rec)[0])
        self.assertEqual(rec.events, [self._silence(750)])
        self.assertEqual(rec.events_rejected, 1)

    def test_invalid_declarations_rejected_and_counted(self):
        bad = [
            self._silence(0), self._silence(-5), self._silence("10"), self._silence(True),
            self._silence(86401), self._silence(10.0), self._silence(10, blocking=True),
            self._silence(10, summary=""), self._silence(10, summary="x" * 201),
            {"category": "silence", "summary": "missing seconds", "blocking": False},
            {"category": "note", "summary": "seconds on note", "blocking": False, "seconds": 10},
            {"category": "blocker", "summary": "seconds on blocker", "blocking": True, "seconds": 10},
        ]
        rec, stop_at = self._drive("run-sil-invalid", bad)
        self.assertEqual(rec.stop_reason, "runaway")
        self.assertEqual(stop_at, self.T0 + 600)
        self.assertEqual(self._runaway_notes(rec), ["runaway: no usage after 10m"])
        self.assertEqual(rec.events, [])
        self.assertEqual(rec.events_rejected, len(bad))
        # Boundaries 1 and 86400 are accepted by the reader.
        wt = Path(rec.worktree)
        (wt / ".ap-run" / "events.jsonl").write_text(
            json.dumps(self._silence(1)) + "\n" + json.dumps(self._silence(86400, "later")) + "\n")
        self.assertEqual(supervisor.read_run_events(wt, never_send=[".env"]), ([self._silence(1)], 1, [{"line": 2, "reason": "duplicate_silence"}]))
        (wt / ".ap-run" / "events.jsonl").write_text(json.dumps(self._silence(86400)) + "\n")
        self.assertEqual(supervisor.read_run_events(wt, never_send=[".env"]), ([self._silence(86400)], 0, []))

    def test_declaration_longer_than_deadline_is_capped_at_deadline(self):
        rec, stop_at = self._drive("run-sil-deadline", [self._silence(86400)])
        self.assertEqual(rec.stop_reason, "timeout")
        self.assertEqual(rec.outcome, "timeout")
        self.assertEqual(stop_at, self.T0 + 900)
        self.assertEqual(self._runaway_notes(rec), [])

    def test_ceiling_exceeded_during_declared_silence_still_stops(self):
        rec, stop_at = self._drive("run-sil-ceiling", [self._silence(750)], go_at=self.T0 + 3 * self.STEP)
        self.assertEqual(rec.stop_reason, "ceiling_exceeded")
        self.assertEqual(rec.outcome, "ceiling_exceeded")
        self.assertIn(stop_at, (self.T0 + 3 * self.STEP, self.T0 + 4 * self.STEP))  # reader thread may land a tick early; both are before declared_at + 750
        self.assertTrue(any(n.startswith("ceiling_warning:") for n in rec.notes or ()), rec.notes)
        self.assertEqual(self._runaway_notes(rec), [])


class RunStatusTests(HermeticTestCase):
    """AP-949: the supervisor's own clock and token meter, written atomically to `.ap-run/status.json`."""

    T0, STEP = 1000.0, 30.0  # small class: runaway guard 600s, deadline 900s
    KEYS = {"schema", "updated_at", "elapsed_s", "deadline_s", "ceiling", "warning", "no_signal_s", "silence"}

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\nnever_send = [".env"]\n'
            '[accounts]\nenabled = ["claude"]\n'
            '[limits]\ntokens_small = 1000\n'
        )
        self._orig_signals = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in self._orig_signals.items()])
        self.fake = self.repo.parent / "fake_status.py"
        self.fake.write_text(f"#!{sys.executable}\n" + """
import json, os, pathlib, time
status = pathlib.Path(os.environ["AP_RUN_STATUS"])
pathlib.Path(os.environ["TEST_SEEN"]).write_text(json.dumps({"path": str(status), "status": json.loads(status.read_text())}))
if os.environ.get("TEST_EVENTS"):
    pathlib.Path(os.environ["AP_RUN_EVENTS"]).write_text(os.environ["TEST_EVENTS"] + "\\n")
if os.environ.get("TEST_TAMPER"):
    status.write_text(os.environ["TEST_TAMPER"])
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s-st", "model": "sonnet"}), flush=True)
pathlib.Path(os.environ["TEST_READY"]).write_text("ready\\n")
go = pathlib.Path(os.environ["TEST_GO"])
for _ in range(6000):
    if go.exists():
        print(json.dumps({
            "type": "assistant", "session_id": "s-st",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "built"}],
                        "usage": {"input_tokens": int(os.environ["TEST_USED"]), "output_tokens": 0}},
        }), flush=True)
        break
    time.sleep(0.01)
time.sleep(60)
""")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)

    def _drive(self, run_id: str, *, go_at: float | None = None, tokens: int = 0, events: str = "", tamper: str = ""):
        """Run the real watch loop with a stepping fake clock; return (record, seen-at-spawn, heartbeat statuses, final status)."""
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, run_id)
        branch = worktree.branch_for(run_id)
        self.addCleanup(worktree.remove, self.repo, wt, branch)
        brief = state.state_dir(self.repo) / "briefs" / f"{run_id}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")
        state.save_run(self.repo, state.RunRecord(
            run_id=run_id, item_id=f"item-{run_id}", executor="claude", model="sonnet", account="claude",
            cls="small", worktree=str(wt), branch=branch, base_sha=base_sha, brief_path=str(brief),
            started=self.T0, deadline=self.T0 + 900, effort="default", supervisor_pid=os.getpid(),
            supervisor_fingerprint=state.pid_fingerprint(os.getpid()),
        ))
        ready, go, seen = (self.repo.parent / f"{run_id}.{s}" for s in ("ready", "go", "seen"))
        status_path = wt / ".ap-run" / "status.json"
        box, ref, beats = {"now": self.T0}, [], []

        def fake_now():
            r = ref[0] if ref else None
            if r is not None and hasattr(r, "lines") and ready.exists():
                with suppress(FileNotFoundError):
                    cur = json.loads(status_path.read_text())
                    if not beats or beats[-1] != cur: beats.append(cur)
                if go_at is not None and box["now"] >= go_at:
                    go.touch()
                    if not r.lines.progress()[3]:
                        return box["now"]
                box["now"] += self.STEP
            return box["now"]

        run = supervisor._Run(self.repo, run_id, clock=SimpleNamespace(now=fake_now, sleep=lambda _: None))
        ref.append(run)
        env = {"AP_EXECUTOR_CLAUDE": str(self.fake), "AP_POLL_S": "0.002", "AP_HEARTBEAT_S": "1.0",
               "TEST_READY": str(ready), "TEST_GO": str(go), "TEST_SEEN": str(seen), "TEST_USED": str(tokens),
               "TEST_EVENTS": events, "TEST_TAMPER": tamper, "AP_RUN_STATUS": "/inherited/elsewhere.json"}
        with mock.patch.dict(os.environ, env):
            run.run()
        return state.load_run(self.repo, run_id), json.loads(seen.read_text()), beats, json.loads(status_path.read_text())

    def _status(self, **kw):
        base = dict(now=1300.0, started=1000.0, deadline=1900.0, ceiling=100.0, source="fixed", used=None,
                    no_signal_s=600, silence_at=None)
        return supervisor.run_status(**{**base, **kw})

    def test_spawn_heartbeat_and_stop_writes_carry_supervisor_clock(self):
        rec, seen, beats, final = self._drive("run-st-clock")
        wt = Path(rec.worktree)
        self.assertEqual(seen["path"], os.path.abspath(wt / ".ap-run" / "status.json"))
        spawn = seen["status"]
        self.assertEqual(set(spawn), self.KEYS)
        self.assertEqual(spawn, {"schema": 1, "updated_at": self.T0, "elapsed_s": 0.0, "deadline_s": 900.0,
                                 "ceiling": {"limit": 1000.0, "used": None, "fraction": None, "source": "fixed",
                                             "ceiling_used": None, "ceiling_basis": "fresh+0.1*cache_read"},
                                 "warning": False, "no_signal_s": 600, "silence": None})
        # Heartbeats rewrite the file from the fake clock while the worker runs.
        self.assertGreater(len(beats), 3)
        for st in beats[1:]:
            self.assertEqual(set(st), self.KEYS)
            self.assertEqual(st["elapsed_s"], st["updated_at"] - self.T0)
            self.assertEqual(st["deadline_s"], self.T0 + 900 - st["updated_at"])
        self.assertEqual(rec.stop_reason, "runaway")
        # The stop write uses _finish's clock read: one step after the runaway check at T0 + 600.
        self.assertEqual(final["updated_at"], self.T0 + 630)
        self.assertEqual(final["elapsed_s"], 630.0)
        self.assertEqual(final["deadline_s"], 270.0)
        self.assertEqual(final["ceiling"], {"limit": 1000.0, "used": None, "fraction": None, "source": "fixed",
                                            "ceiling_used": None, "ceiling_basis": "fresh+0.1*cache_read"})
        self.assertFalse(final["warning"])
        # No temporary file is left behind beside status.json.
        self.assertEqual(sorted(p.name for p in (wt / ".ap-run").iterdir()), ["status.json"])

    def test_deadline_s_never_negative_and_no_wait_timeout_key(self):
        st = self._status(now=5000.0)
        self.assertEqual(st["deadline_s"], 0.0)
        self.assertEqual(st["elapsed_s"], 4000.0)
        self.assertEqual(set(st), self.KEYS)
        self.assertNotIn("timeout", json.dumps(st))

    def test_class_ceiling_override_from_limits_shown_with_source(self):
        rec, seen, beats, final = self._drive("run-st-override", go_at=self.T0 + 3 * self.STEP, tokens=850)
        self.assertEqual(seen["status"]["ceiling"]["limit"], 1000.0)
        self.assertEqual(seen["status"]["ceiling"]["source"], "fixed")
        self.assertEqual(rec.stop_reason, "timeout")
        self.assertEqual(final["ceiling"], {"limit": 1000.0, "used": 850.0, "fraction": 0.85, "source": "fixed",
                                            "ceiling_used": 850, "ceiling_basis": "fresh+0.1*cache_read"})
        self.assertTrue(final["warning"])
        self.assertTrue(any(n.startswith("ceiling_warning:") for n in rec.notes or ()), rec.notes)
        used_beats = [b for b in beats if b["ceiling"]["used"] is not None]
        self.assertTrue(used_beats)
        self.assertTrue(all(b["warning"] and b["ceiling"]["used"] == 850.0 for b in used_beats))
        self.assertTrue(all(b["ceiling"]["used"] is None and not b["warning"] for b in beats if b not in used_beats))

    def test_disabled_ceiling_has_null_limit_and_no_warning(self):
        with mock.patch.object(supervisor, "run_ceiling", return_value=(None, "fixed")):
            rec, seen, _beats, final = self._drive("run-st-disabled", go_at=self.T0 + 3 * self.STEP, tokens=5000)
        self.assertEqual(seen["status"]["ceiling"], {"limit": None, "used": None, "fraction": None, "source": "fixed",
                                                       "ceiling_used": None, "ceiling_basis": "fresh+0.1*cache_read"})
        self.assertEqual(final["ceiling"], {"limit": None, "used": 5000.0, "fraction": None, "source": "fixed",
                                            "ceiling_used": 5000, "ceiling_basis": "fresh+0.1*cache_read"})
        self.assertFalse(final["warning"])
        self.assertEqual(rec.stop_reason, "timeout")

    def test_usage_absent_and_zero_usage_are_null(self):
        for used in (None, 0, 0.0):
            st = self._status(used=used)
            self.assertIsNone(st["ceiling"]["used"])
            self.assertIsNone(st["ceiling"]["fraction"])
            self.assertFalse(st["warning"])
        self.assertIsNone(self._status(no_signal_s=0)["no_signal_s"])

    def test_warning_boundary_matches_ceiling_warning_note(self):
        self.assertFalse(self._status(used=79.9)["warning"])
        self.assertTrue(self._status(used=80.0)["warning"])
        self.assertTrue(self._status(used=80)["warning"])
        self.assertAlmostEqual(self._status(used=80.0)["ceiling"]["fraction"], 0.8)
        self.assertFalse(self._status(used=79.9, ceiling=None)["warning"])

    def test_silence_is_declared_expiry_epoch(self):
        rec, _seen, beats, final = self._drive(
            "run-st-silence", events=json.dumps({"category": "silence", "summary": "sweep", "blocking": False, "seconds": 120}))
        declared = [b["silence"] for b in beats if b["silence"] is not None]
        self.assertTrue(declared)
        self.assertEqual(set(declared), {self.T0 + self.STEP + 120})
        self.assertEqual(final["silence"], self.T0 + self.STEP + 120)
        self.assertEqual(rec.stop_reason, "runaway")
        self.assertEqual(self._status(silence_at=1234.0)["silence"], 1234.0)

    def test_status_file_replaced_atomically_under_concurrent_reads(self):
        wt = self.repo.parent / "wt-atomic"
        (wt / ".ap-run").mkdir(parents=True)
        path = wt / ".ap-run" / "status.json"
        supervisor.write_run_status(wt, self._status())
        stop, bad, reads = threading.Event(), [], [0]

        def reader():
            while not stop.is_set():
                try: data = path.read_text()
                except FileNotFoundError: bad.append("missing"); continue
                try: json.loads(data); reads[0] += 1
                except ValueError: bad.append(data)

        t = threading.Thread(target=reader); t.start()
        try:
            for i in range(200):
                supervisor.write_run_status(wt, self._status(now=1000.0 + i, used=float(i) * 1000 + 1,
                                                            ceiling=1e9, source="fixed" + "x" * (i % 50)))
        finally:
            stop.set(); t.join()
        self.assertEqual(bad, [])
        self.assertGreater(reads[0], 0)
        self.assertEqual(json.loads(path.read_text())["updated_at"], 1199.0)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["status.json"])

    def test_write_refuses_symlinked_run_meta_dir(self):
        wt, target = self.repo.parent / "wt-link", self.repo.parent / "elsewhere"
        wt.mkdir(); target.mkdir()
        (wt / ".ap-run").symlink_to(target)
        with self.assertRaises(OSError):
            supervisor.write_run_status(wt, self._status())
        self.assertEqual(list(target.iterdir()), [])

    def test_worker_overwrite_changes_nothing_about_record_or_next_write(self):
        tamper = json.dumps({"schema": 1, "deadline_s": 999999, "warning": False, "ceiling": {"limit": None}})
        rec, seen, beats, final = self._drive("run-st-tamper", tamper=tamper)
        clean, _s, clean_beats, clean_final = self._drive("run-st-untampered")
        # The worker's overwrite is visible only until the next heartbeat replaces it with the supervisor's view.
        self.assertEqual(beats[0], json.loads(tamper))
        self.assertNotIn(json.loads(tamper), beats[1:])
        self.assertEqual(beats[1:], clean_beats[1:])
        self.assertEqual(final, clean_final)
        self.assertEqual((rec.deadline, rec.stop_reason, rec.outcome, rec.notes),
                         (clean.deadline, clean.stop_reason, clean.outcome, clean.notes))
        self.assertEqual(final["deadline_s"], 270.0)

    def test_status_env_exported_beside_events_and_inherited_value_removed(self):
        cfg = load_config(self.repo)
        spec = executors.spec_for("claude", cfg)
        with mock.patch.dict(os.environ, {"AP_RUN_STATUS": "/inherited/status.json", "AP_RUN_EVENTS": "/inherited/e"}):
            env, _ = supervisor.executor_env(spec, cfg, "run-x", state.state_dir(self.repo))
            self.assertNotIn("AP_RUN_STATUS", env)
            self.assertNotIn("AP_RUN_EVENTS", env)
            wt = self.repo.parent / "wt-env"
            env, _ = supervisor.executor_env(spec, cfg, "run-x", state.state_dir(self.repo), worktree_path=wt)
        self.assertEqual(env["AP_RUN_STATUS"], os.path.abspath(wt / ".ap-run" / "status.json"))
        self.assertEqual(Path(env["AP_RUN_STATUS"]).parent, Path(env["AP_RUN_EVENTS"]).parent)
