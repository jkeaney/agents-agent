"""Qwen token totals from its own usage log when a run ends before the result event (AP-929).

Qwen reports usage only in its final result event, so a run killed at its time limit has no
stream usage. Its per-request log (`AP_QWEN_USAGE_DIR/token-usage-*.jsonl`, hermetic here)
carries the session's totals; the supervisor falls back to them when the stream gave nothing.
No real Qwen call: every run uses tests/fakes/fake_executor.py."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from agent_pipeline import state, supervisor, worktree
from agent_pipeline.config import load_config
from agent_pipeline.scoring.tokens import qwen_log_requests, qwen_log_usage
from tests.helpers import HermeticTestCase, copy_repo

FAKE_EXEC = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"
SESSION = "fake-session"  # the session id the fake executor reports
MONTH = datetime.now().strftime("%Y-%m")


def _log_lines(records) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


class QwenLogUsageTests(HermeticTestCase):
    """The log reader itself: session totals, skipped records, and empty-over-zero."""

    def setUp(self):
        super().setUp()
        self.usage_dir = Path(os.environ["AP_QWEN_USAGE_DIR"])
        self.usage_dir.mkdir(parents=True, exist_ok=True)

    def _write(self, month, records):
        (self.usage_dir / f"token-usage-{month}.jsonl").write_text(_log_lines(records))

    def test_sums_only_records_for_the_session(self):
        self._write(MONTH, [
            {"sessionId": SESSION, "inputTokens": 100, "outputTokens": 20, "cachedTokens": 30},
            {"sessionId": "other-session", "inputTokens": 999, "outputTokens": 999, "cachedTokens": 999},
            {"sessionId": SESSION, "inputTokens": 50, "outputTokens": 5, "cachedTokens": 0},
        ])
        self.assertEqual(qwen_log_usage(SESSION),
                         {"input": 150, "output": 25, "cache_read": 30, "total": 205})
        self.assertEqual(qwen_log_requests(SESSION), 2)

    def test_malformed_and_partial_records_are_skipped(self):
        (self.usage_dir / f"token-usage-{MONTH}.jsonl").write_text(
            "not json\n"
            + json.dumps({"sessionId": SESSION, "inputTokens": 10}) + "\n"
            + json.dumps({"sessionId": SESSION, "inputTokens": 7, "outputTokens": 3, "cachedTokens": 0}) + "\n")
        self.assertEqual(qwen_log_usage(SESSION),
                         {"input": 7, "output": 3, "cache_read": 0, "total": 10})
        self.assertEqual(qwen_log_requests(SESSION), 2)

    def test_records_outside_the_two_newest_logs_are_ignored(self):
        for month in ("2026-08", "2026-09", "2026-10"):
            self._write(month, [{"sessionId": SESSION, "inputTokens": 1, "outputTokens": 1, "cachedTokens": 0}])
        # the two newest files by name are 2026-09 and 2026-10; 2026-08 is outside the window
        (self.usage_dir / "token-usage-2026-08.jsonl").unlink()
        self._write("2026-07", [{"sessionId": SESSION, "inputTokens": 90, "outputTokens": 9, "cachedTokens": 0}])
        self.assertEqual(qwen_log_usage(SESSION), {"input": 2, "output": 2, "cache_read": 0, "total": 4})

    def test_missing_unreadable_or_foreign_log_leaves_tokens_none_never_zero(self):
        self.assertIsNone(qwen_log_usage(SESSION))  # empty log directory
        self.assertIsNone(qwen_log_usage(SESSION, usage_dir=self.usage_dir / "missing"))
        self.assertIsNone(qwen_log_usage(None))
        self.assertIsNone(qwen_log_usage(""))
        self._write(MONTH, [{"sessionId": SESSION, "inputTokens": 1, "outputTokens": 1, "cachedTokens": 0}])
        log = self.usage_dir / f"token-usage-{MONTH}.jsonl"
        log.chmod(0o000)
        self.addCleanup(log.chmod, 0o644)  # let the temp dir clean up
        self.assertIsNone(qwen_log_usage(SESSION))
        log.chmod(0o644)
        self._write(MONTH, [{"sessionId": "other-session", "inputTokens": 5, "outputTokens": 5, "cachedTokens": 0}])
        self.assertIsNone(qwen_log_usage(SESSION))


class QwenKilledRunTests(HermeticTestCase):
    """End-to-end through the supervisor: a fake qwen worker, a fake usage log, no real CLI."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self.usage_dir = Path(os.environ["AP_QWEN_USAGE_DIR"])

    def _write_log(self, records):
        self.usage_dir.mkdir(parents=True, exist_ok=True)
        (self.usage_dir / f"token-usage-{MONTH}.jsonl").write_text(_log_lines(records))

    def _run_qwen(self, run_id, mode, deadline=0.0):
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, run_id)
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for(run_id))
        brief = state.state_dir(self.repo) / "briefs" / f"{run_id}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")
        rec = state.RunRecord(
            run_id=run_id, item_id=f"item-{run_id}", executor="qwen", model="qwen4-max",
            account="qwen", cls="small", worktree=str(wt), branch=worktree.branch_for(run_id),
            base_sha=base_sha, brief_path=str(brief), started=time.time(), deadline=deadline,
            effort="default",
        )
        state.save_run(self.repo, rec)
        with mock.patch.dict(os.environ, {
            "AP_EXECUTOR_QWEN": str(FAKE_EXEC), "FAKE_EXECUTOR": "qwen", "FAKE_MODE": mode,
            "AP_POLL_S": "0.05",
        }):
            supervisor.spawn(self.repo, rec)
            return supervisor.wait(self.repo, run_id, poll_s=0.05)

    def test_timed_out_run_records_token_total_from_the_usage_log(self):
        self._write_log([
            {"sessionId": SESSION, "inputTokens": 100, "outputTokens": 20, "cachedTokens": 30},
            {"sessionId": "other-session", "inputTokens": 999, "outputTokens": 999, "cachedTokens": 999},
            {"sessionId": SESSION, "inputTokens": 50, "outputTokens": 5, "cachedTokens": 0},
        ])
        # a run killed at its limit has streamed events for a while: the deadline must leave
        # the fake worker time to boot and report its session, as a real worker would
        done = self._run_qwen("run-qwen-timeout-1", "hang", deadline=time.time() + 2.0)

        self.assertEqual((done.state, done.outcome, done.stop_reason), ("exited", "timeout", "timeout"))
        self.assertEqual(done.session_id, SESSION)
        self.assertIsNotNone(done.usage_norm)
        self.assertEqual(done.usage_norm["total"], 205)
        self.assertEqual(done.usage_norm["input"], 150)
        self.assertEqual(done.usage_norm["output"], 25)
        self.assertEqual(done.usage_norm["cache_read"], 30)
        self.assertEqual(done.usage_norm["requests"], 2)
        rows = [json.loads(ln) for ln in
                (state.state_dir(self.repo) / "runs.jsonl").read_text().splitlines() if ln.strip()]
        attempt = next(r for r in rows if r["event"] == "attempt" and r["run_id"] == "run-qwen-timeout-1")
        self.assertEqual(attempt["tokens"]["total"], 205)

    def test_timed_out_run_without_a_readable_log_keeps_tokens_empty(self):
        done = self._run_qwen("run-qwen-timeout-2", "hang", deadline=time.time() + 0.3)

        self.assertEqual((done.state, done.stop_reason), ("exited", "timeout"))
        self.assertIsNotNone(done.usage_norm)
        self.assertIsNone(done.usage_norm["total"])
        self.assertIsNone(done.usage_norm["input"])
        self.assertIsNone(done.usage_norm["output"])

    def test_completed_run_still_prefers_the_result_event_usage(self):
        self._write_log([
            {"sessionId": SESSION, "inputTokens": 900, "outputTokens": 90, "cachedTokens": 9},
        ])
        done = self._run_qwen("run-qwen-noop-1", "noop")

        self.assertEqual((done.state, done.outcome, done.stop_reason), ("exited", "ok", "completed"))
        self.assertEqual(done.usage, {"input_tokens": 100, "output_tokens": 5,
                                      "cache_read_input_tokens": 0, "total_tokens": 105})
        self.assertEqual(done.usage_norm["total"], 105)
        self.assertEqual(done.usage_norm["input"], 100)
        self.assertEqual(done.usage_norm["output"], 5)


if __name__ == "__main__":
    unittest.main()
