import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from agent_pipeline import usage
from agent_pipeline.usage import Reading
from agent_pipeline.config import QuotaCfg
from agent_pipeline.quota import QuotaBook

FIXTURE = Path(__file__).parent / "fixtures/usage/qwen-token-usage.jsonl"


class QwenReaderTests(unittest.TestCase):
    def test_month_totals_limit_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            month = datetime.now().strftime("%Y-%m")
            (Path(directory) / f"token-usage-{month}.jsonl").write_text(FIXTURE.read_text())
            with mock.patch.dict(os.environ, {"AP_QWEN_USAGE_DIR": directory}):
                usage.load_builtin()
                self.assertEqual(usage.read("qwen", "qwen", context={}),
                                 [Reading("monthly", None, None, "qwen usage log", True,
                                          tokens=870, requests=3)])

    def test_other_month_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            month = datetime.now().strftime("%Y-%m")
            path = Path(directory) / f"token-usage-{month}.jsonl"
            path.write_text(FIXTURE.read_text() +
                            '{"localDate":"2000-01-01","inputTokens":999,"outputTokens":0,"cachedTokens":0}\n')
            (Path(directory) / "token-usage-2000-01.jsonl").write_text(FIXTURE.read_text())
            with mock.patch.dict(os.environ, {"AP_QWEN_USAGE_DIR": directory}):
                usage.load_builtin()
                self.assertEqual(usage.read("qwen", "qwen", context={})[0].requests, 3)
                self.assertEqual(usage.read("qwen", "qwen", context={})[0].tokens, 870)

    def test_malformed_line_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            month = datetime.now().strftime("%Y-%m")
            (Path(directory) / f"token-usage-{month}.jsonl").write_text(
                FIXTURE.read_text() + 'not json\n{"inputTokens": "bad"}\n')
            with mock.patch.dict(os.environ, {"AP_QWEN_USAGE_DIR": directory}):
                usage.load_builtin()
                self.assertEqual(usage.read("qwen", "qwen", context={})[0].requests, 3)
                self.assertEqual(usage.read("qwen", "qwen", context={})[0].tokens, 870)

    def test_no_log_no_reading(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.dict(os.environ, {"AP_QWEN_USAGE_DIR": directory}):
                usage.load_builtin()
                self.assertIsNone(usage.read("qwen", "qwen", context={}))
                os.environ["AP_QWEN_USAGE_DIR"] = str(Path(directory) / "missing")
                self.assertIsNone(usage.read("qwen", "qwen", context={}))

    def test_no_share_estimate_anywhere(self):
        root = Path(__file__).resolve().parents[1] / "agent_pipeline"
        self.assertFalse([str(path) for path in root.rglob("*.py")
                          if "_snap_" + "qwen" in path.read_text()])
        usage.load_builtin()
        self.assertEqual(usage.windows_for("qwen"), ["monthly"])

    def test_reader_without_shares_preserves_quota_windows_and_refusal(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"AP_STATE_HOME": directory}), \
                mock.patch.dict(usage._readers), mock.patch.dict(usage._windows), \
                mock.patch.dict(usage._shares):
            usage.register("fake", lambda account, *, context: [],
                           windows=["monthly"], shares=False)
            book = QuotaBook(Path(directory), {"account": QuotaCfg(windows=["5h"])})
            with mock.patch.object(book, "_reader_kind", return_value="fake"):
                self.assertEqual([w.name for w in book.windows("account")], ["5h"])
                book.mark_hit("account", now=1000, reset_at=2000)
                self.assertEqual(book.status("account", 1000), "paused")
                fallback = QuotaBook(Path(directory))
                with mock.patch.object(fallback, "_reader_kind", return_value="fake"):
                    self.assertEqual([w.name for w in fallback.windows("other")],
                                     ["5h", "weekly"])


class QwenCalibrationTests(unittest.TestCase):
    def _write_log(self, directory: Path, month: str, entries: list[dict]) -> None:
        import json
        (directory / f"token-usage-{month}.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in entries)
        )

    def test_calibrated_weekly_reading_spans_month_boundary(self):
        from datetime import timezone
        from agent_pipeline import executors
        from agent_pipeline.quota import parse_reset, window_from_text
        from tests.helpers import make_repo

        # Refusal on 2026-12-03T12:00:00Z with "2 days and 5 hours" -> reset 2026-12-05T17:00:00Z
        # Week start = reset - 7d = 2026-11-28T17:00:00Z (spans Nov -> Dec boundary).
        now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        msg = "You've used up your weekly credits. Your credits are expected to reset in 2 days and 5 hours."
        sig = executors.classify("qwen", 1, msg, executors.ParsedResult(False, "", None, {}, 0))
        self.assertEqual(sig.kind, "quota")
        reset = parse_reset(sig.reset_at_text, now)
        self.assertIsNotNone(reset)

        with tempfile.TemporaryDirectory() as td:
            usage_dir = Path(td) / "qwen-usage"
            usage_dir.mkdir()
            state_dir = Path(td) / "state"
            state_dir.mkdir()
            repo = make_repo(Path(td) / "repo")

            # Nov: one entry before week_start (ignored), one inside week_start (counted)
            self._write_log(usage_dir, "2026-11", [
                {"timestamp": "2026-11-28T16:59:59Z", "inputTokens": 9000, "outputTokens": 0, "cachedTokens": 0},
                {"timestamp": "2026-11-28T17:00:00Z", "inputTokens": 400, "outputTokens": 100, "cachedTokens": 0},
            ])
            # Dec: 500 tokens before refusal -> calibrated limit = 500 + 500 = 1000
            self._write_log(usage_dir, "2026-12", [
                {"timestamp": "2026-12-01T10:00:00Z", "inputTokens": 300, "outputTokens": 100, "cachedTokens": 100},
            ])

            with mock.patch.dict(os.environ, {
                "AP_QWEN_USAGE_DIR": str(usage_dir),
                "AP_STATE_HOME": str(state_dir),
            }):
                usage.load_builtin()
                book = QuotaBook(repo)
                book.mark_hit("qwen", now=now, reset_at=reset, window=window_from_text(msg))
                # No state written inside the git tree
                self.assertFalse((repo / ".git" / "agent-pipeline" / "quota.json").exists())

                readings = usage.read("qwen", "qwen", context={"now": now, "book": book})
                weekly = next(r for r in readings if r.window == "weekly")
                self.assertAlmostEqual(weekly.used, 1.0)
                self.assertEqual(weekly.resets_at, reset)
                self.assertTrue(weekly.estimate)
                self.assertEqual(weekly.source, "qwen estimate (calibrated 2026-12-03)")

                # Next week after reset: 250 tokens out of 1000 -> 0.25
                later = reset + 3600
                self._write_log(usage_dir, "2026-12", [
                    {"timestamp": "2026-12-01T10:00:00Z", "inputTokens": 300, "outputTokens": 100, "cachedTokens": 100},
                    {"timestamp": "2026-12-05T17:30:00Z", "inputTokens": 200, "outputTokens": 50, "cachedTokens": 0},
                ])
                readings2 = usage.read("qwen", "qwen", context={"now": later, "book": book})
                weekly2 = next(r for r in readings2 if r.window == "weekly")
                self.assertAlmostEqual(weekly2.used, 0.25)
                self.assertEqual(weekly2.resets_at, reset + 7 * 86400)
                self.assertTrue(weekly2.estimate)
                self.assertEqual(weekly2.source, "qwen estimate (calibrated 2026-12-03)")

    def test_recalibrated_on_new_refusal(self):
        from datetime import timezone
        from tests.helpers import make_repo

        t1 = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        r1 = t1 + 2 * 86400
        t2 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        r2 = t2 + 2 * 86400

        with tempfile.TemporaryDirectory() as td:
            usage_dir = Path(td) / "qwen-usage"
            usage_dir.mkdir()
            state_dir = Path(td) / "state"
            state_dir.mkdir()
            repo = make_repo(Path(td) / "repo")

            self._write_log(usage_dir, "2026-11", [])
            self._write_log(usage_dir, "2026-12", [
                {"timestamp": "2026-12-01T10:00:00Z", "inputTokens": 1000, "outputTokens": 0, "cachedTokens": 0},
                {"timestamp": "2026-12-08T10:00:00Z", "inputTokens": 2000, "outputTokens": 0, "cachedTokens": 0},
            ])
            with mock.patch.dict(os.environ, {
                "AP_QWEN_USAGE_DIR": str(usage_dir),
                "AP_STATE_HOME": str(state_dir),
            }):
                usage.load_builtin()
                book = QuotaBook(repo)
                book.mark_hit("qwen", now=t1, reset_at=r1, window="weekly")
                self.assertEqual(book.qwen_calibration("qwen")["limit"], 1000)

                book.mark_hit("qwen", now=t2, reset_at=r2, window="weekly")
                self.assertEqual(book.qwen_calibration("qwen")["limit"], 2000)
                readings = usage.read("qwen", "qwen", context={"now": t2, "book": book})
                weekly = next(r for r in readings if r.window == "weekly")
                self.assertEqual(weekly.source, "qwen estimate (calibrated 2026-12-10)")

    def test_cross_month_refusal_fails_closed_when_in_range_log_unavailable(self):
        from datetime import timezone
        from agent_pipeline import status
        from agent_pipeline.config import load_config
        from tests.helpers import make_repo

        # Refusal on 2026-12-03T12:00:00Z -> week_start 2026-11-28T12:00:00Z (spans Nov -> Dec).
        now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        reset = now + 2 * 86400

        with tempfile.TemporaryDirectory() as td:
            usage_dir = Path(td) / "qwen-usage"
            usage_dir.mkdir()
            state_dir = Path(td) / "state"
            state_dir.mkdir()
            repo = make_repo(Path(td) / "repo")

            # Only December log exists; November log is missing.
            self._write_log(usage_dir, "2026-12", [
                {"timestamp": "2026-12-01T10:00:00Z", "inputTokens": 500, "outputTokens": 0, "cachedTokens": 0},
            ])
            with mock.patch.dict(os.environ, {
                "AP_QWEN_USAGE_DIR": str(usage_dir),
                "AP_STATE_HOME": str(state_dir),
            }):
                usage.load_builtin()
                cfg = load_config(repo)
                book = QuotaBook(repo, cfg.quota)
                book.mark_hit("qwen", now=now, reset_at=reset, window="weekly")
                self.assertIsNone(book.qwen_calibration("qwen"))

                readings = usage.read("qwen", "qwen", context={"now": now, "book": book})
                self.assertFalse(any(r.window == "weekly" for r in (readings or [])))

                st = status.status(repo, cfg, now)
                qwen_st = st["quota"]["qwen"]
                self.assertEqual(qwen_st["status"], "paused")
                weekly_w = next(w for w in qwen_st["windows"] if w["name"] == "weekly")
                self.assertIsNone(weekly_w["used_fraction"])
                self.assertIsNone(weekly_w["share"])
                self.assertIn("qwen:paused", status.format_compact(st))

            # Unreadable November log also fails closed.
            nov_log = usage_dir / "token-usage-2026-11.jsonl"
            self._write_log(usage_dir, "2026-11", [
                {"timestamp": "2026-11-29T10:00:00Z", "inputTokens": 500, "outputTokens": 0, "cachedTokens": 0},
            ])
            with mock.patch.dict(os.environ, {
                "AP_QWEN_USAGE_DIR": str(usage_dir),
                "AP_STATE_HOME": str(state_dir),
            }):
                with mock.patch("pathlib.Path.open", side_effect=[PermissionError("unreadable")]):
                    self.assertIsNone(usage.qwen.tokens_in_window(reset - 7 * 86400, now, directory=usage_dir))

