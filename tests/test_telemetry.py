"""Tests for host-aware orchestrator telemetry (`agent_pipeline.telemetry`)."""
import json
import os
import re
import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline import telemetry
from agent_pipeline.state import append_log
from tests.helpers import HermeticTestCase, copy_repo


def _jsonl(path: Path, records: list[dict | str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TelemetryTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name), name="repo")

    def test_empty_repo_returns_zeros_and_no_warnings(self):
        out = telemetry.summarize(self.repo)
        self.assertEqual(out, {
            "orchestrator_tokens": 0, "orchestrator_cache_read_tokens": 0,
            "worker_tokens": 0, "subagent_tokens": 0, "tokens_per_landing": None,
            "double_read_count": 0, "rework_loops": 0, "warnings": [],
        })

    def test_claude_session_scoping_subagents_double_reads_and_rework(self):
        # Write two sessions in transcript_dir: stale older one and active session.
        stale = _jsonl(self.transcript_dir / "old-session.jsonl", [
            {"type": "assistant", "message": {"id": "old", "usage": {"input_tokens": 99999}}},
        ])
        os.utime(stale, (100.0, 100.0))

        sid = "sess-active"
        active = _jsonl(self.transcript_dir / f"{sid}.jsonl", [
            "not valid json",
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 100, "output_tokens": 20},
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": str(self.repo / "src/a.py")}},
                    {"type": "tool_use", "name": "Grep", "input": {"path": "src/b.py"}},
                    {"type": "tool_use", "name": "Glob", "input": {"pattern": "src/*.py"}},
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": "src/c.py"}},
                    {"type": "tool_use", "name": "Write", "input": {"file_path": "src/d.py"}},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "ap reject run-1"}},
                ],
            }},
            # Duplicate message id with larger output_tokens (streaming chunk) -> keeps max, not sum.
            {"type": "assistant", "timestamp": "2026-12-01T10:00:01Z", "message": {
                "id": "m1", "usage": {"input_tokens": 100, "output_tokens": 50},
                "content": [],
            }},
            # Second turn reading src/a.py again -> repeated read across turns.
            {"type": "assistant", "timestamp": "2026-12-01T10:01:00Z", "message": {
                "id": "m2", "usage": {"input_tokens": 30, "cache_read_input_tokens": 20},
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "src/a.py"}},
                ],
            }},
            # Sidechain message in main session -> subagent_tokens.
            {"type": "assistant", "isSidechain": True, "timestamp": "2026-12-01T10:02:00Z", "message": {
                "id": "sub1", "usage": {"input_tokens": 40, "output_tokens": 10},
                "content": [],
            }},
        ])
        os.utime(active, (200.0, 200.0))

        # Subagent transcript under <session>/subagents/*.jsonl
        _jsonl(self.transcript_dir / sid / "subagents" / "worker.jsonl", [
            {"type": "assistant", "sessionId": sid, "timestamp": "2026-12-01T10:03:00Z", "message": {
                "id": "sub2", "usage": {"input_tokens": 50, "cache_creation_input_tokens": 25},
                "content": [],
            }},
        ])

        # runs.jsonl: one historical rework BEFORE session start (ignored), plus current-session events.
        sess_ts = telemetry._parse_ts("2026-12-01T10:00:00Z")
        append_log(self.repo, {"ts": 1000.0, "event": "rejected", "run_id": "run-old-history"})
        append_log(self.repo, {"ts": sess_ts, "event": "landed", "run_id": "run-0",
                               "diff_stat": {"paths": ["src/a.py", "src/c.py"]}})
        append_log(self.repo, {"ts": sess_ts + 1, "event": "rejected", "run_id": "run-1"})
        append_log(self.repo, {"ts": sess_ts + 2, "event": "attempt", "run_id": "run-2", "attempt": 2})

        with mock.patch.dict(os.environ, {"CLAUDE_SESSION_ID": sid}):
            out = telemetry.summarize(self.repo)

        # m1(150) + m2(50) = 200; sub1(50) + sub2(75) = 125
        self.assertEqual(out["orchestrator_tokens"], 200)
        self.assertEqual(out["subagent_tokens"], 125)
        self.assertEqual(out["tokens_per_landing"], 325.0)
        # worker_overlap_files = {src/a.py, src/c.py} (2) + repeated turn read of src/a.py (1) = 3
        self.assertEqual(out["double_read_count"], 3)
        self.assertEqual(out["rework_loops"], 2)
        self.assertEqual(len(out["warnings"]), 3)
        self.assertIn("2 files", out["warnings"][0])
        self.assertIn("repeated reads", out["warnings"][1])
        self.assertIn("High rework loop count: 2", out["warnings"][2])

    def test_ap_transcript_override_for_claude(self):
        tr = _jsonl(self.repo / "custom.jsonl", [
            {"type": "assistant", "message": {"id": "x1", "usage": {"input_tokens": 77, "output_tokens": 3}}},
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            out = telemetry.summarize(self.repo)
        self.assertEqual(out["orchestrator_tokens"], 80)

    def test_codex_reader_and_session_discovery(self):
        codex_home = self.state_home / "codex-home"
        sess = _jsonl(codex_home / "sessions" / "2026" / "12" / "rollout.jsonl", [
            {"type": "session_meta", "payload": {"cwd": str(self.repo)}},
            {"type": "event_msg", "timestamp": "2026-12-01T10:00:00Z", "payload": {
                "type": "token_count", "info": {"total_token_usage": {"total_tokens": 300}},
            }},
            {"type": "event_msg", "timestamp": "2026-12-01T10:01:00Z", "isSidechain": True, "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"total_tokens": 400}, "last_token_usage": {"total_tokens": 45}},
            }},
            {"type": "response_item", "payload": {
                "type": "function_call", "name": "read_file",
                "arguments": json.dumps({"file_path": "lib/mod.py"}),
            }},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "ap reject r-1"}},
        ])
        append_log(self.repo, {"ts": telemetry._parse_ts("2026-12-01T10:00:30Z"), "event": "landed", "run_id": "r-0", "changed_files": ["lib/mod.py"]})

        # Direct READERS["codex"] test
        log_info = telemetry._read_runs_log((self.repo.resolve(),), None)
        tracker = telemetry._Tracker((self.repo.resolve(),), log_info)
        self.assertTrue(telemetry.READERS["codex"]((self.repo.resolve(),), sess, None, tracker))
        self.assertEqual(tracker.orchestrator_tokens, 300)
        self.assertEqual(tracker.subagent_tokens, 45)
        self.assertEqual(tracker.bash_rejects, 1)
        self.assertEqual(tracker.worker_overlap_files, {"lib/mod.py"})

        # End-to-end summarize() with $AP_TRANSCRIPT
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(sess)}):
            out = telemetry.summarize(self.repo)
        self.assertEqual(out["orchestrator_tokens"], 300)
        self.assertEqual(out["subagent_tokens"], 45)
        self.assertEqual(out["double_read_count"], 1)
        self.assertEqual(out["rework_loops"], 1)

    def test_qwen_reader_handles_session_filter_subagents_and_since(self):
        qwen_dir = self.state_home / "qwen"
        tr = _jsonl(qwen_dir / "qwen-session.jsonl", [
            "bad json {",
            {"sessionId": "other", "inputTokens": 9999, "timestamp": "2026-12-01T12:00:00Z"},
            {"sessionId": "q1", "inputTokens": 10, "outputTokens": 5, "timestamp": "2026-12-01T08:00:00Z"},
            {"sessionId": "q1", "inputTokens": 100, "outputTokens": 20, "cachedTokens": 5,
             "timestamp": "2026-12-01T12:00:00Z"},
            {"sessionId": "q1", "source": "subagent", "totalTokens": 60,
             "timestamp": "2026-12-01T12:05:00Z"},
        ])
        log_info = telemetry._read_runs_log((self.repo.resolve(),), None)
        tracker = telemetry._Tracker((self.repo.resolve(),), log_info)
        since_ts = telemetry._parse_ts("2026-12-01T10:00:00Z")
        self.assertTrue(telemetry.READERS["qwen"]((self.repo.resolve(),), tr, since_ts, tracker))
        # Usage-log records sum inputTokens + outputTokens + cachedTokens: 100 + 20 + 5.
        self.assertEqual(tracker.orchestrator_tokens, 125)
        self.assertEqual(tracker.subagent_tokens, 60)

        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            out = telemetry.summarize(self.repo, since="2026-12-01T10:00:00Z")
        self.assertEqual(out["orchestrator_tokens"], 125)
        self.assertEqual(out["subagent_tokens"], 60)

    def test_rework_event_and_resumed_claude_session_scoping(self):
        sid = "sess-resumed"
        tr = _jsonl(self.transcript_dir / f"{sid}.jsonl", [
            # Copied message from an earlier sessionId should be excluded from both tokens and session start.
            {"type": "assistant", "sessionId": "sess-prior", "timestamp": "2026-12-01T08:00:00Z",
             "message": {"id": "old1", "usage": {"input_tokens": 5000}, "content": []}},
            {"type": "assistant", "sessionId": sid, "timestamp": "2026-12-01T12:00:00Z",
             "message": {"id": "cur1", "usage": {"input_tokens": 100, "output_tokens": 20},
                         "content": [{"type": "tool_use", "name": "Bash",
                                      "input": {"command": "ap record F31.20 --outcome rework --cause model"}}]}},
        ])
        # Landing before current session start (09:00) must be ignored; current session landing + rework counted.
        append_log(self.repo, {"ts": telemetry._parse_ts("2026-12-01T09:00:00Z"), "event": "landed", "run_id": "run-old"})
        append_log(self.repo, {"ts": telemetry._parse_ts("2026-12-01T12:01:00Z"), "event": "rework", "outcome": "rework", "run_id": "run-1"})
        append_log(self.repo, {"ts": telemetry._parse_ts("2026-12-01T12:02:00Z"), "event": "attempt", "run_id": "run-2", "attempt": 2, "prev_run": "run-1"})
        append_log(self.repo, {"ts": telemetry._parse_ts("2026-12-01T12:03:00Z"), "event": "landed", "run_id": "run-2"})

        with mock.patch.dict(os.environ, {"CLAUDE_SESSION_ID": sid}):
            out = telemetry.summarize(self.repo)
        self.assertEqual(out["orchestrator_tokens"], 120)
        self.assertEqual(out["tokens_per_landing"], 120.0)
        self.assertEqual(out["rework_loops"], 1)

    def test_norm_path_handles_unresolvable_tilde_tokens_and_expands_home(self):
        aliases = (self.repo.resolve(),)
        for token in ("~nonexistent/foo.py", "~34.3", "~0.5"):
            norm, in_wt = telemetry._norm_path(token, aliases, [])
            self.assertEqual(norm, token)
            self.assertFalse(in_wt)

        norm, in_wt = telemetry._norm_path("~/foo.py", aliases, [])
        self.assertEqual(norm, (Path.home() / "foo.py").as_posix())
        self.assertFalse(in_wt)

    def test_summarize_ignores_unresolvable_tilde_tokens_in_tool_calls(self):
        tr = _jsonl(self.repo / "tilde-tokens.jsonl", [
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 60, "output_tokens": 15},
                "content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "echo ~34.3 ~0.5 ~nonexistent_user/file.txt"}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "~nonexistent_user/file.txt"}},
                    {"type": "tool_use", "name": "Grep", "input": {"path": "~nonexistent_user/dir", "pattern": "~34.3"}},
                ],
            }},
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            out = telemetry.summarize(self.repo)
        self.assertEqual(out["orchestrator_tokens"], 75)
        self.assertEqual(out["subagent_tokens"], 0)
        self.assertEqual(out["double_read_count"], 0)

    def test_orchestrator_cache_read_tokens_deduplicated_and_host_aware(self):
        # Claude: streaming chunks for same message id keep max cache_read_input_tokens;
        # sidechain cache_read is excluded from orchestrator_cache_read_tokens.
        claude_tr = _jsonl(self.repo / "claude-cache.jsonl", [
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 400},
                "content": [],
            }},
            {"type": "assistant", "timestamp": "2026-12-01T10:00:01Z", "message": {
                "id": "m1", "usage": {"input_tokens": 100, "output_tokens": 30, "cache_read_input_tokens": 500},
                "content": [],
            }},
            {"type": "assistant", "timestamp": "2026-12-01T10:01:00Z", "message": {
                "id": "m2", "usage": {"input_tokens": 20, "output_tokens": 10, "cache_read_input_tokens": 250},
                "content": [],
            }},
            {"type": "assistant", "isSidechain": True, "timestamp": "2026-12-01T10:02:00Z", "message": {
                "id": "sub1", "usage": {"input_tokens": 10, "cache_read_input_tokens": 999},
                "content": [],
            }},
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(claude_tr)}):
            out = telemetry.summarize(self.repo)
        # m1(100+30+500=630) + m2(20+10+250=280) = 910; cache_read = 500 + 250 = 750
        self.assertEqual(out["orchestrator_tokens"], 910)
        self.assertEqual(out["orchestrator_cache_read_tokens"], 750)
        self.assertEqual(out["subagent_tokens"], 1009)

        # Codex: cached_input_tokens from total_token_usage and turn.completed (non-sidechain only).
        codex_tr = _jsonl(self.repo / "codex-cache.jsonl", [
            {"type": "session_meta", "payload": {"cwd": str(self.repo)}},
            {"type": "event_msg", "timestamp": "2026-12-01T10:00:00Z", "payload": {
                "type": "token_count", "info": {"total_token_usage": {"total_tokens": 800, "cached_input_tokens": 600}},
            }},
            {"type": "event_msg", "timestamp": "2026-12-01T10:01:00Z", "isSidechain": True, "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"total_tokens": 900}, "last_token_usage": {"total_tokens": 50, "cached_input_tokens": 40}},
            }},
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(codex_tr)}):
            codex_out = telemetry.summarize(self.repo)
        self.assertEqual(codex_out["orchestrator_tokens"], 800)
        self.assertEqual(codex_out["orchestrator_cache_read_tokens"], 600)

        # Qwen: cachedTokens and msg.usage.cache_read_input_tokens (non-sidechain, respects since).
        qwen_tr = _jsonl(self.repo / "qwen-cache.jsonl", [
            {"sessionId": "q1", "inputTokens": 50, "cachedTokens": 30, "timestamp": "2026-12-01T08:00:00Z"},
            {"sessionId": "q1", "inputTokens": 100, "outputTokens": 20, "cachedTokens": 80, "timestamp": "2026-12-01T12:00:00Z"},
            {"sessionId": "q1", "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 45}}, "timestamp": "2026-12-01T12:01:00Z"},
            {"sessionId": "q1", "source": "subagent", "inputTokens": 20, "cachedTokens": 15, "timestamp": "2026-12-01T12:02:00Z"},
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(qwen_tr)}):
            qwen_out = telemetry.summarize(self.repo, since="2026-12-01T10:00:00Z")
        # Usage-log record (100 + 20 + 80 cached) + (10 + 45) = 255.
        self.assertEqual(qwen_out["orchestrator_tokens"], 255)
        self.assertEqual(qwen_out["orchestrator_cache_read_tokens"], 125)

    def test_worker_tokens_windowed_and_deduplicated_by_run_id(self):
        tr = _jsonl(self.repo / "worker-sess.jsonl", [
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 100, "output_tokens": 25}, "content": [],
            }},
        ])
        t0 = telemetry._parse_ts("2026-12-01T10:00:00Z")
        # Before session window -> excluded.
        append_log(self.repo, {
            "ts": t0 - 60, "event": "end", "run_id": "run-old",
            "usage_norm": {"input": 1000, "output": 500, "total": 1500},
        })
        # Same run_id appears on both attempt and end -> takes max (1200), not sum (2200).
        append_log(self.repo, {
            "ts": t0 + 10, "event": "attempt", "run_id": "run-1",
            "tokens": {"input": 800, "output": 200, "total": 1000},
        })
        append_log(self.repo, {
            "ts": t0 + 20, "event": "end", "run_id": "run-1",
            "usage_norm": {"input": 900, "output": 300, "total": 1200},
        })
        # Separate run_id without explicit total -> sums input + output + cache_read + cache_write (350).
        append_log(self.repo, {
            "ts": t0 + 30, "event": "end", "run_id": "run-2",
            "usage_norm": {"input": 100, "output": 50, "cache_read": 150, "cache_write": 50},
        })
        # Separate run_id with raw usage dict only -> sums _USAGE_KEYS (220).
        append_log(self.repo, {
            "ts": t0 + 40, "event": "end", "run_id": "run-3",
            "usage": {"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 70},
        })

        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            out = telemetry.summarize(self.repo)
        # 1200 + 350 + 220 = 1770
        self.assertEqual(out["worker_tokens"], 1770)
        self.assertEqual(out["orchestrator_tokens"], 125)
        self.assertEqual(out["orchestrator_cache_read_tokens"], 0)

    def test_pre_worker_read_not_flagged_as_green_worker_overlap(self):
        tr = _jsonl(self.repo / "pre-worker.jsonl", [
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 50},
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "foo.py"}},
                ],
            }},
        ])
        append_log(self.repo, {
            "ts": telemetry._parse_ts("2026-12-01T10:01:00Z"),
            "event": "landed", "run_id": "run-1", "changed_files": ["foo.py"],
        })
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            out = telemetry.summarize(self.repo)
        self.assertEqual(out["double_read_count"], 0)
        self.assertEqual(out["warnings"], [])

    def test_post_worker_read_flagged_with_filename_in_warning(self):
        tr = _jsonl(self.repo / "post-worker.jsonl", [
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 20}, "content": [],
            }},
            {"type": "assistant", "timestamp": "2026-12-01T10:02:00Z", "message": {
                "id": "m2", "usage": {"input_tokens": 50},
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "foo.py"}},
                ],
            }},
        ])
        append_log(self.repo, {
            "ts": telemetry._parse_ts("2026-12-01T10:01:00Z"),
            "event": "landed", "run_id": "run-1", "changed_files": ["foo.py"],
        })
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            out = telemetry.summarize(self.repo)
        self.assertEqual(out["double_read_count"], 1)
        self.assertEqual(len(out["warnings"]), 1)
        self.assertIn("1 file already covered by green worker diff", out["warnings"][0])
        self.assertIn("foo.py", out["warnings"][0])

    def test_repeated_reads_and_worker_overlap_include_sample_filenames_and_truncation(self):
        files = [f"mod_{i}.py" for i in range(6)]
        tr = _jsonl(self.repo / "repeated-sample.jsonl", [
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 40},
                "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": f}} for f in files],
            }},
            {"type": "assistant", "timestamp": "2026-12-01T10:02:00Z", "message": {
                "id": "m2", "usage": {"input_tokens": 40},
                "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": f}} for f in files],
            }},
        ])
        append_log(self.repo, {
            "ts": telemetry._parse_ts("2026-12-01T10:01:00Z"),
            "event": "landed", "run_id": "run-1", "changed_files": files,
        })
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            out = telemetry.summarize(self.repo)
        # 6 worker overlap files (from m2 at 10:02 >= 10:01) + 6 repeated reads across m1 & m2 = 12
        self.assertEqual(out["double_read_count"], 12)
        self.assertEqual(len(out["warnings"]), 2)
        self.assertIn("mod_0.py, mod_1.py, mod_2.py, mod_3.py, mod_4.py, +1 more", out["warnings"][0])
        self.assertIn(
            "6 repeated reads: mod_0.py (2x), mod_1.py (2x), mod_2.py (2x), mod_3.py (2x), mod_4.py (2x), +1 more",
            out["warnings"][1],
        )

    def test_polling_and_non_repo_paths_do_not_inflate_double_read_count(self):
        # Create a real repo file and a real repo subdirectory so we can verify
        # directory reads and `ap` commands mentioning real files are ignored.
        (self.repo / "src").mkdir(parents=True, exist_ok=True)
        (self.repo / "src" / "real.py").write_text("x = 1\n", encoding="utf-8")

        def _turn(mid: str, ts: str) -> dict:
            return {
                "type": "assistant", "timestamp": ts,
                "message": {
                    "id": mid, "usage": {"input_tokens": 20},
                    "content": [
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "/private/tmp/claude-123/tasks/b1.output"}},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "/usr/local/bin/ap"}},
                        {"type": "tool_use", "name": "Grep", "input": {"path": "."}},
                        {"type": "tool_use", "name": "Grep", "input": {"path": str(self.repo)}},
                        {"type": "tool_use", "name": "Grep", "input": {"path": "src"}},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": ".git/agent-pipeline/runs/r1.json"}},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": str(self.repo / ".git/agent-pipeline/runs/r1.json")}},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": ".git"}},
                        {"type": "tool_use", "name": "Bash", "input": {"command": "ap status --repo " + str(self.repo) + " src/real.py"}},
                        {"type": "tool_use", "name": "Bash", "input": {"command": "/usr/local/bin/ap wait r1 src/real.py"}},
                        {"type": "tool_use", "name": "Bash", "input": {"command": "ap stats"}},
                    ],
                },
            }

        tr = _jsonl(self.repo / "polling-non-repo.jsonl", [
            _turn("m1", "2026-12-01T10:00:00Z"),
            _turn("m2", "2026-12-01T10:01:00Z"),
            _turn("m3", "2026-12-01T10:02:00Z"),
            # Still detect bash_rejects on `ap reject` even though path extraction is skipped.
            {
                "type": "assistant", "timestamp": "2026-12-01T10:03:00Z",
                "message": {
                    "id": "m4", "usage": {"input_tokens": 10},
                    "content": [
                        {"type": "tool_use", "name": "Bash", "input": {"command": "ap reject run-1 src/real.py"}},
                    ],
                },
            },
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            out = telemetry.summarize(self.repo)
        self.assertEqual(out["double_read_count"], 0)
        self.assertEqual(out["rework_loops"], 1)
        self.assertEqual(out["warnings"], [])

    def test_repeated_repo_reads_sorted_by_count_descending_with_counts(self):
        # foo.py read in 4 turns (3 repeats), bar.h in 2 turns (1 repeat), baz.py in 3 turns (2 repeats)
        # -> total repeated reads = 3 + 2 + 1 = 6; order: foo.py (4x), baz.py (3x), bar.h (2x)
        tr = _jsonl(self.repo / "repeated-sorted.jsonl", [
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 10},
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "bar.h"}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "baz.py"}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": str(self.repo / "foo.py")}},
                ],
            }},
            {"type": "assistant", "timestamp": "2026-12-01T10:01:00Z", "message": {
                "id": "m2", "usage": {"input_tokens": 10},
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "bar.h"}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "baz.py"}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "foo.py"}},
                ],
            }},
            {"type": "assistant", "timestamp": "2026-12-01T10:02:00Z", "message": {
                "id": "m3", "usage": {"input_tokens": 10},
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "baz.py"}},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "foo.py"}},
                ],
            }},
            {"type": "assistant", "timestamp": "2026-12-01T10:03:00Z", "message": {
                "id": "m4", "usage": {"input_tokens": 10},
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "foo.py"}},
                ],
            }},
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            out = telemetry.summarize(self.repo)
        self.assertEqual(out["double_read_count"], 6)
        self.assertEqual(len(out["warnings"]), 1)
        self.assertEqual(
            out["warnings"][0],
            "Orchestrator re-read files across turns (6 repeated reads: foo.py (4x), baz.py (3x), bar.h (2x))",
        )

    def test_summarize_detail_separates_roles_with_cache_and_remaining_per_landed_builder(self):
        sid = "sess-roles"
        tr = _jsonl(self.transcript_dir / f"{sid}.jsonl", [
            # Parent orchestrator turn 1
            {"type": "assistant", "sessionId": sid, "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 850},
                "content": [],
            }},
            # Inline sidechain turn (subagent)
            {"type": "assistant", "sessionId": sid, "isSidechain": True, "timestamp": "2026-12-01T10:01:00Z", "message": {
                "id": "sub-inline", "usage": {"input_tokens": 40, "output_tokens": 10, "cache_read_input_tokens": 150},
                "content": [],
            }},
            # Duplicate subagent message id echoed in main transcript AND subagents/ file -> counted once in subagent only
            {"type": "assistant", "sessionId": sid, "isSidechain": True, "timestamp": "2026-12-01T10:02:00Z", "message": {
                "id": "sub-dup", "usage": {"input_tokens": 20, "output_tokens": 10, "cache_read_input_tokens": 70},
                "content": [],
            }},
        ])
        _jsonl(self.transcript_dir / sid / "subagents" / "agent-1.jsonl", [
            {"type": "assistant", "sessionId": sid, "timestamp": "2026-12-01T10:02:00Z", "message": {
                "id": "sub-dup", "usage": {"input_tokens": 20, "output_tokens": 10, "cache_read_input_tokens": 70},
                "content": [],
            }},
            {"type": "assistant", "sessionId": sid, "timestamp": "2026-12-01T10:03:00Z", "message": {
                "id": "sub-nested", "usage": {"input_tokens": 30, "output_tokens": 20, "cache_read_input_tokens": 250},
                "content": [],
            }},
        ])

        t0 = telemetry._parse_ts("2026-12-01T10:00:00Z")
        # Mixed providers + retries:
        # Attempt 1 (Codex raw usage, rework): total=1100, cache_read=700, remaining=400
        append_log(self.repo, {
            "ts": t0 + 10, "event": "attempt", "run_id": "b-1", "item_id": "AP-1", "attempt": 1,
            "outcome": "rework", "usage": {"input_tokens": 1000, "cached_input_tokens": 700, "output_tokens": 100},
        })
        # Attempt 2 (Claude usage_norm, landed + duplicate landed event): total=6500, cache_read=5000, remaining=1500
        append_log(self.repo, {
            "ts": t0 + 20, "event": "attempt", "run_id": "b-2", "item_id": "AP-1", "attempt": 2, "prev_run": "b-1",
            "outcome": "landed",
            "usage_norm": {"input": 1000, "output": 200, "cache_read": 5000, "cache_write": 300, "total": 6500},
        })
        append_log(self.repo, {
            "ts": t0 + 21, "event": "landed", "run_id": "b-2", "item_id": "AP-1", "outcome": "landed",
        })
        # Second landed builder (Agy usage): total=400, cache_read=150, remaining=250
        append_log(self.repo, {
            "ts": t0 + 30, "event": "attempt", "run_id": "b-3", "item_id": "AP-2", "outcome": "landed",
            "usage": {"input_tokens": 200, "output_tokens": 50, "cache_read_tokens": 150, "total_tokens": 400},
        })
        # Review run (Qwen usage-log-shaped usage, abandoned): total=600, cache_read=250, remaining=350
        append_log(self.repo, {
            "ts": t0 + 40, "event": "attempt", "run_id": "rv-1", "item_id": "AP-2-review", "outcome": "abandoned",
            "usage": {"inputTokens": 300, "outputTokens": 50, "cachedTokens": 250},
        })
        # Separate reviewer cost event attached to builder run_id: total=200, cache_read=150, remaining=50
        append_log(self.repo, {
            "ts": t0 + 45, "event": "cost", "run_id": "b-3", "role": "reviewer",
            "tokens": {"input": 40, "output": 10, "cache_read": 150, "total": 200},
        })

        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            summary, detail = telemetry.summarize_detail(self.repo)

        # Disjoint role totals:
        # orchestrator: 1000 (cache=850, rem=150)
        # subagent: 200 + 100 + 300 = 600 (cache=150+70+250=470, rem=130)
        # builder: 1100 + 6500 + 400 = 8000 (cache=700+5000+150=5850, rem=2150)
        # review: 600 + 200 = 800 (cache=250+150=400, rem=400)
        # landed_builders: 2 (b-2 deduplicated + b-3; b-1 reworked; rv-1 is review)
        self.assertEqual(detail["landed_builders"], 2)
        roles = detail["roles"]
        self.assertEqual(roles["orchestrator"]["total"], 1000)
        self.assertEqual(roles["orchestrator"]["cache_read"], 850)
        self.assertEqual(roles["orchestrator"]["remaining"], 150)
        self.assertEqual(roles["orchestrator"]["per_landed_builder"]["total"], 500.0)
        self.assertEqual(roles["orchestrator"]["per_landed_builder"]["cache_read"], 425.0)
        self.assertEqual(roles["orchestrator"]["per_landed_builder"]["remaining"], 75.0)

        self.assertEqual(roles["subagent"]["total"], 600)
        self.assertEqual(roles["subagent"]["cache_read"], 470)
        self.assertEqual(roles["subagent"]["remaining"], 130)
        self.assertEqual(roles["subagent"]["per_landed_builder"]["total"], 300.0)
        self.assertEqual(roles["subagent"]["per_landed_builder"]["cache_read"], 235.0)
        self.assertEqual(roles["subagent"]["per_landed_builder"]["remaining"], 65.0)

        self.assertEqual(roles["builder"]["total"], 8000)
        self.assertEqual(roles["builder"]["cache_read"], 5850)
        self.assertEqual(roles["builder"]["remaining"], 2150)
        self.assertEqual(roles["builder"]["per_landed_builder"]["total"], 4000.0)
        self.assertEqual(roles["builder"]["per_landed_builder"]["cache_read"], 2925.0)
        self.assertEqual(roles["builder"]["per_landed_builder"]["remaining"], 1075.0)

        self.assertEqual(roles["review"]["total"], 800)
        self.assertEqual(roles["review"]["cache_read"], 400)
        self.assertEqual(roles["review"]["remaining"], 400)
        self.assertEqual(roles["review"]["per_landed_builder"]["total"], 400.0)
        self.assertEqual(roles["review"]["per_landed_builder"]["cache_read"], 200.0)
        self.assertEqual(roles["review"]["per_landed_builder"]["remaining"], 200.0)

        # Totals reconcile strictly from the four disjoint roles
        totals = detail["totals"]
        self.assertEqual(totals["total"], 10400)
        self.assertEqual(totals["cache_read"], 7570)
        self.assertEqual(totals["remaining"], 2830)
        self.assertEqual(totals["cache_read"] + totals["remaining"], totals["total"])
        self.assertEqual(totals["per_landed_builder"]["total"], 5200.0)
        self.assertEqual(totals["per_landed_builder"]["cache_read"], 3785.0)
        self.assertEqual(totals["per_landed_builder"]["remaining"], 1415.0)

        # Legacy ratio is reproducible from (orchestrator + subagent) / landed_builders and labeled
        self.assertEqual(summary["tokens_per_landing"], 800.0)
        legacy = detail["legacy_tokens_per_landing"]
        self.assertEqual(legacy["value"], 800.0)
        self.assertEqual(legacy["roles"], ["orchestrator", "subagent"])
        self.assertIn("legacy", legacy["label"].lower())

    def test_boundary_timestamps_reconcile_multi_event_runs_and_transcripts(self):
        t0_iso = "2026-12-01T10:00:00Z"
        t0 = telemetry._parse_ts(t0_iso)
        tr = _jsonl(self.repo / "boundary.jsonl", [
            # Before boundary -> excluded
            {"type": "assistant", "timestamp": "2026-12-01T09:59:59Z", "message": {
                "id": "m-old", "usage": {"input_tokens": 900, "cache_read_input_tokens": 100}, "content": [],
            }},
            # Exactly at boundary -> included
            {"type": "assistant", "timestamp": t0_iso, "message": {
                "id": "m-eq", "usage": {"input_tokens": 100, "cache_read_input_tokens": 300}, "content": [],
            }},
        ])
        # Old run completely before boundary -> excluded
        append_log(self.repo, {
            "ts": t0 - 10, "event": "attempt", "run_id": "b-old", "item_id": "AP-0", "outcome": "landed",
            "tokens": {"input": 500, "output": 500, "cache_read": 0, "total": 1000},
        })
        # Builder run straddling boundary: attempt before t0 (with tokens), landed AT t0 (no tokens) -> included with tokens!
        append_log(self.repo, {
            "ts": t0 - 5, "event": "attempt", "run_id": "b-straddle", "item_id": "AP-1",
            "tokens": {"input": 200, "output": 50, "cache_read": 750, "total": 1000},
        })
        append_log(self.repo, {
            "ts": t0, "event": "landed", "run_id": "b-straddle", "item_id": "AP-1", "outcome": "landed",
        })
        # Review run straddling boundary: attempt before t0 (with item_id & tokens), outcome AT t0 (without item_id) -> stays review!
        append_log(self.repo, {
            "ts": t0 - 3, "event": "attempt", "run_id": "rv-straddle", "item_id": "AP-1-review",
            "tokens": {"input": 100, "output": 50, "cache_read": 350, "total": 500},
        })
        append_log(self.repo, {
            "ts": t0, "event": "outcome", "run_id": "rv-straddle", "outcome": "abandoned",
        })

        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            summary, detail = telemetry.summarize_detail(self.repo, since=t0_iso)

        self.assertEqual(detail["landed_builders"], 1)
        self.assertEqual(detail["roles"]["orchestrator"]["total"], 400)
        self.assertEqual(detail["roles"]["orchestrator"]["cache_read"], 300)
        self.assertEqual(detail["roles"]["orchestrator"]["remaining"], 100)
        self.assertEqual(detail["roles"]["builder"]["total"], 1000)
        self.assertEqual(detail["roles"]["builder"]["cache_read"], 750)
        self.assertEqual(detail["roles"]["builder"]["remaining"], 250)
        self.assertEqual(detail["roles"]["review"]["total"], 500)
        self.assertEqual(detail["roles"]["review"]["cache_read"], 350)
        self.assertEqual(detail["roles"]["review"]["remaining"], 150)
        self.assertEqual(summary["tokens_per_landing"], 400.0)

    def test_zero_landings_yields_null_ratios_and_review_never_counts_as_landing(self):
        t0 = telemetry._parse_ts("2026-12-01T10:00:00Z")
        tr = _jsonl(self.repo / "zero-land.jsonl", [
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 100, "cache_read_input_tokens": 400}, "content": [],
            }},
        ])
        append_log(self.repo, {
            "ts": t0 + 1, "event": "attempt", "run_id": "b-rework", "item_id": "AP-1", "outcome": "rework",
            "tokens": {"input": 200, "output": 100, "cache_read": 700, "total": 1000},
        })
        # Even if a review run has a landed event/outcome, it is never a landed builder.
        append_log(self.repo, {
            "ts": t0 + 2, "event": "landed", "run_id": "rv-1", "item_id": "AP-1-review", "outcome": "landed",
            "tokens": {"input": 50, "output": 50, "cache_read": 100, "total": 200},
        })

        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            summary, detail = telemetry.summarize_detail(self.repo)

        self.assertEqual(detail["landed_builders"], 0)
        self.assertIsNone(summary["tokens_per_landing"])
        self.assertIsNone(detail["legacy_tokens_per_landing"]["value"])
        self.assertEqual(detail["roles"]["builder"]["total"], 1000)
        self.assertEqual(detail["roles"]["review"]["total"], 200)
        for role in (*detail["roles"].values(), detail["totals"]):
            self.assertEqual(role["per_landed_builder"], {
                "total": None, "cache_read": None, "remaining": None, "measured_cost_usd": None,
            })

    def test_missing_breakdown_stays_unknown_never_zero(self):
        t0 = telemetry._parse_ts("2026-12-01T10:00:00Z")
        tr = _jsonl(self.repo / "missing-breakdown.jsonl", [
            # No cache_read_input_tokens -> missing breakdown
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 100, "output_tokens": 50}, "content": [],
            }},
            # Subagent with explicit 0 cache_read -> KNOWN breakdown (cache_read=0, remaining=80)
            {"type": "assistant", "isSidechain": True, "timestamp": "2026-12-01T10:01:00Z", "message": {
                "id": "s1", "usage": {"input_tokens": 60, "output_tokens": 20, "cache_read_input_tokens": 0}, "content": [],
            }},
        ])
        # Mixed builder role: one run with cache_read, one run with total-only (missing breakdown)
        append_log(self.repo, {
            "ts": t0 + 10, "event": "attempt", "run_id": "b-1", "item_id": "AP-1", "outcome": "landed",
            "tokens": {"input": 100, "output": 50, "cache_read": 350, "total": 500},
        })
        append_log(self.repo, {
            "ts": t0 + 20, "event": "attempt", "run_id": "b-2", "item_id": "AP-2", "outcome": "landed",
            "tokens": {"input": 200, "output": 100, "cache_read": None, "total": 300},
        })
        # Review role has complete breakdown -> stays known!
        append_log(self.repo, {
            "ts": t0 + 30, "event": "attempt", "run_id": "rv-1", "item_id": "AP-2-review", "outcome": "abandoned",
            "tokens": {"input": 50, "output": 50, "cache_read": 100, "total": 200},
        })

        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            _, detail = telemetry.summarize_detail(self.repo)

        roles = detail["roles"]
        # Orchestrator: missing breakdown -> None, never 0
        self.assertEqual(roles["orchestrator"]["total"], 150)
        self.assertIsNone(roles["orchestrator"]["cache_read"])
        self.assertIsNone(roles["orchestrator"]["remaining"])
        self.assertEqual(roles["orchestrator"]["per_landed_builder"]["total"], 75.0)
        self.assertIsNone(roles["orchestrator"]["per_landed_builder"]["cache_read"])
        self.assertIsNone(roles["orchestrator"]["per_landed_builder"]["remaining"])

        # Subagent: explicit 0 cache_read -> known (0, 80)
        self.assertEqual(roles["subagent"]["total"], 80)
        self.assertEqual(roles["subagent"]["cache_read"], 0)
        self.assertEqual(roles["subagent"]["remaining"], 80)

        # Builder: partial missing breakdown -> stays unknown (None), never treats missing as 0
        self.assertEqual(roles["builder"]["total"], 800)
        self.assertIsNone(roles["builder"]["cache_read"])
        self.assertIsNone(roles["builder"]["remaining"])
        self.assertIsNone(detail["worker_cache_read_tokens"])

        # Review: complete breakdown -> stays known
        self.assertEqual(roles["review"]["total"], 200)
        self.assertEqual(roles["review"]["cache_read"], 100)
        self.assertEqual(roles["review"]["remaining"], 100)

        # Totals: total is known, breakdown is None because orchestrator & builder are incomplete
        self.assertEqual(detail["totals"]["total"], 1230)
        self.assertIsNone(detail["totals"]["cache_read"])
        self.assertIsNone(detail["totals"]["remaining"])

    def test_measured_dollars_distinguished_from_token_volume_and_estimates(self):
        t0 = telemetry._parse_ts("2026-12-01T10:00:00Z")
        tr = _jsonl(self.repo / "dollars.jsonl", [
            {"type": "assistant", "timestamp": "2026-12-01T10:00:00Z", "message": {
                "id": "m1", "usage": {"input_tokens": 100, "cache_read_input_tokens": 400}, "content": [],
            }},
        ])
        # Builder run with ONLY cost_est (estimate from list price) and tokens -> NOT measured dollars!
        append_log(self.repo, {
            "ts": t0 + 10, "event": "attempt", "run_id": "b-est", "item_id": "AP-1", "outcome": "landed",
            "tokens": {"input": 1000, "output": 500, "cache_read": 500, "total": 2000},
            "cost_est": 0.42,
        })
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            _, detail_est = telemetry.summarize_detail(self.repo)

        self.assertEqual(detail_est["roles"]["builder"]["total"], 2000)
        self.assertIsNone(detail_est["roles"]["builder"]["measured_cost_usd"])
        self.assertIsNone(detail_est["roles"]["builder"]["per_landed_builder"]["measured_cost_usd"])
        self.assertIsNone(detail_est["totals"]["measured_cost_usd"])

        # Fresh repo with explicit measured cost_usd on builder and review (no orchestrator transcript)
        repo2 = copy_repo(self.repo.parent, name="repo-usd")
        append_log(repo2, {
            "ts": t0 + 10, "event": "attempt", "run_id": "b-1", "item_id": "AP-1", "outcome": "landed",
            "tokens": {"input": 1000, "output": 500, "cache_read": 500, "total": 2000},
            "cost_usd": 1.25,
        })
        append_log(repo2, {
            "ts": t0 + 20, "event": "attempt", "run_id": "b-2", "item_id": "AP-2", "outcome": "landed",
            "tokens": {"input": 500, "output": 500, "cache_read": 0, "total": 1000},
            "cost_usd": 0.75,
        })
        append_log(repo2, {
            "ts": t0 + 30, "event": "attempt", "run_id": "rv-1", "item_id": "AP-2-review", "outcome": "abandoned",
            "tokens": {"input": 200, "output": 100, "cache_read": 100, "total": 400},
            "cost_usd": 0.20,
        })
        _, detail_usd = telemetry.summarize_detail(repo2)
        self.assertEqual(detail_usd["roles"]["builder"]["measured_cost_usd"], 2.0)
        self.assertEqual(detail_usd["roles"]["builder"]["per_landed_builder"]["measured_cost_usd"], 1.0)
        self.assertEqual(detail_usd["roles"]["review"]["measured_cost_usd"], 0.2)
        self.assertEqual(detail_usd["roles"]["review"]["per_landed_builder"]["measured_cost_usd"], 0.1)
        self.assertEqual(detail_usd["totals"]["measured_cost_usd"], 2.2)
        self.assertEqual(detail_usd["totals"]["per_landed_builder"]["measured_cost_usd"], 1.1)

    def test_codex_and_qwen_subagent_cache_reads_and_missing_breakdown(self):
        codex_tr = _jsonl(self.repo / "codex-sub.jsonl", [
            {"type": "session_meta", "payload": {"cwd": str(self.repo)}},
            {"type": "event_msg", "timestamp": "2026-12-01T10:00:00Z", "payload": {
                "type": "token_count", "info": {"total_token_usage": {"total_tokens": 800, "cached_input_tokens": 600}},
            }},
            {"type": "event_msg", "timestamp": "2026-12-01T10:01:00Z", "isSidechain": True, "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"total_tokens": 900}, "last_token_usage": {"total_tokens": 50, "cached_input_tokens": 40}},
            }},
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(codex_tr)}):
            _, codex_detail = telemetry.summarize_detail(self.repo)
        self.assertEqual(codex_detail["roles"]["orchestrator"]["total"], 800)
        self.assertEqual(codex_detail["roles"]["orchestrator"]["cache_read"], 600)
        self.assertEqual(codex_detail["roles"]["orchestrator"]["remaining"], 200)
        self.assertEqual(codex_detail["roles"]["subagent"]["total"], 50)
        self.assertEqual(codex_detail["roles"]["subagent"]["cache_read"], 40)
        self.assertEqual(codex_detail["roles"]["subagent"]["remaining"], 10)

        # Codex with since filter: sidechain sharing parent total_token_usage is still counted separately.
        codex_since = _jsonl(self.repo / "codex-since.jsonl", [
            {"type": "session_meta", "payload": {"cwd": str(self.repo)}},
            {"type": "event_msg", "timestamp": "2026-12-01T10:00:00Z", "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"total_tokens": 500}, "last_token_usage": {"total_tokens": 120, "cached_input_tokens": 90}},
            }},
            {"type": "event_msg", "timestamp": "2026-12-01T10:01:00Z", "isSidechain": True, "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"total_tokens": 500}, "last_token_usage": {"total_tokens": 40, "cached_input_tokens": 25}},
            }},
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(codex_since)}):
            _, cs_detail = telemetry.summarize_detail(self.repo, since="2026-12-01T10:00:00Z")
        self.assertEqual(cs_detail["roles"]["orchestrator"]["total"], 120)
        self.assertEqual(cs_detail["roles"]["orchestrator"]["cache_read"], 90)
        self.assertEqual(cs_detail["roles"]["orchestrator"]["remaining"], 30)
        self.assertEqual(cs_detail["roles"]["subagent"]["total"], 40)
        self.assertEqual(cs_detail["roles"]["subagent"]["cache_read"], 25)
        self.assertEqual(cs_detail["roles"]["subagent"]["remaining"], 15)

        qwen_tr = _jsonl(self.repo / "qwen-sub.jsonl", [
            {"sessionId": "q1", "inputTokens": 100, "outputTokens": 20, "cachedTokens": 80, "timestamp": "2026-12-01T12:00:00Z"},
            {"sessionId": "q1", "source": "subagent", "inputTokens": 20, "cachedTokens": 15, "timestamp": "2026-12-01T12:02:00Z"},
            {"sessionId": "q1", "source": "subagent", "totalTokens": 60, "timestamp": "2026-12-01T12:03:00Z"},
        ])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(qwen_tr)}):
            _, qwen_detail = telemetry.summarize_detail(self.repo)
        self.assertEqual(qwen_detail["roles"]["orchestrator"]["total"], 200)
        self.assertEqual(qwen_detail["roles"]["orchestrator"]["cache_read"], 80)
        self.assertEqual(qwen_detail["roles"]["orchestrator"]["remaining"], 120)
        # Second subagent turn lacked cachedTokens -> subagent breakdown stays unknown
        self.assertEqual(qwen_detail["roles"]["subagent"]["total"], 95)
        self.assertIsNone(qwen_detail["roles"]["subagent"]["cache_read"])
        self.assertIsNone(qwen_detail["roles"]["subagent"]["remaining"])

    def test_cost_events_with_tokens_and_outcome_reviewer_tokens_are_review_not_builder(self):
        # scoring/log.py ledger_runs counts a cost event carrying tokens (no role) and
        # `reviewer_tokens` on an outcome as reviewer costs; telemetry must agree.
        t0 = telemetry._parse_ts("2026-12-01T10:00:00Z")
        append_log(self.repo, {
            "ts": t0 + 10, "event": "attempt", "run_id": "b-1", "item_id": "AP-1", "outcome": "landed",
            "tokens": {"input": 100, "output": 50, "cache_read": 350, "total": 500}, "cost_usd": 0.5,
        })
        append_log(self.repo, {
            "ts": t0 + 20, "event": "cost", "run_id": "b-1",
            "tokens": {"input": 4000, "output": 1000, "cache_read": 5000, "total": 10000}, "cost_usd": 0.9,
        })
        append_log(self.repo, {
            "ts": t0 + 30, "event": "outcome", "run_id": "b-1", "outcome": "landed",
            "reviewer_tokens": {"input": 200, "output": 100, "cache_read": 700, "total": 1000},
            "reviewer_model": "gpt-5",
        })
        from agent_pipeline.scoring.log import ledger_runs, read_log
        self.assertEqual(len(ledger_runs(read_log(self.repo))["b-1"]["reviewer_costs"]), 2)

        _, detail = telemetry.summarize_detail(self.repo)
        roles = detail["roles"]
        self.assertEqual(detail["landed_builders"], 1)
        self.assertEqual(roles["builder"]["total"], 500)
        self.assertEqual(roles["builder"]["cache_read"], 350)
        self.assertEqual(roles["builder"]["remaining"], 150)
        self.assertEqual(roles["builder"]["measured_cost_usd"], 0.5)
        self.assertEqual(detail["worker_cache_read_tokens"], 350)
        self.assertEqual(roles["review"]["total"], 11000)
        self.assertEqual(roles["review"]["cache_read"], 5700)
        self.assertEqual(roles["review"]["remaining"], 5300)
        # The outcome's reviewer tokens carry no measured dollars -> review USD unknown.
        self.assertIsNone(roles["review"]["measured_cost_usd"])
        self.assertEqual(detail["totals"]["total"], 11500)

    def test_unmeasured_runs_keep_breakdown_and_ratios_unknown_never_zero(self):
        self.assertEqual(telemetry.run_usage_detail({}), (0, None, None))
        self.assertEqual(telemetry.run_usage_detail({"tokens": {"input": None}}), (0, None, None))
        t0 = telemetry._parse_ts("2026-12-01T10:00:00Z")
        # Landed builder with no token record at all.
        append_log(self.repo, {"ts": t0 + 10, "event": "attempt", "run_id": "b-1", "item_id": "AP-1", "outcome": "landed"})
        _, detail = telemetry.summarize_detail(self.repo)
        builder, totals = detail["roles"]["builder"], detail["totals"]
        self.assertEqual(detail["landed_builders"], 1)
        self.assertEqual(builder["unmeasured_runs"], 1)
        self.assertIsNone(builder["cache_read"])
        self.assertIsNone(builder["remaining"])
        self.assertIsNone(detail["worker_cache_read_tokens"])
        self.assertEqual(builder["per_landed_builder"], {
            "total": None, "cache_read": None, "remaining": None, "measured_cost_usd": None,
        })
        self.assertEqual(totals["unmeasured_runs"], 1)
        self.assertIsNone(totals["cache_read"])
        self.assertIsNone(totals["remaining"])
        self.assertIsNone(totals["per_landed_builder"]["total"])
        # Roles with no activity stay a true, known zero.
        self.assertEqual(detail["roles"]["review"]["cache_read"], 0)
        self.assertEqual(detail["roles"]["review"]["unmeasured_runs"], 0)

    def test_qwen_usage_log_shape_sums_input_output_and_cached(self):
        # Usage-log records (camelCase) follow scoring.tokens.qwen_log_usage: cachedTokens is added, thoughts are not.
        self.assertEqual(telemetry.run_usage_detail({"usage": {"inputTokens": 300, "outputTokens": 50, "cachedTokens": 250}}),
                         (600, 250, 350))
        self.assertEqual(telemetry.run_usage_detail({"usage": {"inputTokens": 300, "outputTokens": 50,
                                                               "cachedTokens": 250, "thoughtsTokens": 20}}),
                         (600, 250, 350))


def _turn(mid: str, ts: str, calls: list[tuple[str, dict]], tokens: int = 10) -> dict:
    return {"type": "assistant", "timestamp": ts, "message": {
        "id": mid, "usage": {"input_tokens": tokens},
        "content": [{"type": "tool_use", "name": n, "input": i} for n, i in calls]}}


class OverheadSplitTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name), name="repo")

    def _detail(self, records, toml=None):
        if toml is not None:
            (self.repo / ".agent-pipeline.toml").write_text(toml, encoding="utf-8")
        tr = _jsonl(self.repo / "overhead.jsonl", records)
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(tr)}):
            return telemetry.summarize_detail(self.repo)

    def _read(self, mid, ts, *paths):
        return _turn(mid, ts, [("Read", {"file_path": p}) for p in paths])

    def test_same_file_read_in_three_turns(self):
        summary, d = self._detail([self._read(f"m{i}", f"2026-12-01T10:0{i}:00Z", "a.py") for i in range(3)])
        self.assertEqual(d["repeat_reads"], [{"path": "a.py", "reads": 3}])
        self.assertEqual(d["repeat_read_count"], 2)
        self.assertEqual(d["worker_overlap"], {"files": 0, "paths": [], "withheld": 0})
        self.assertEqual(summary["double_read_count"], 2)
        self.assertEqual(d["double_read_count_label"], "repeat_read_count + worker_overlap.files")

    def test_ties_on_reads_order_by_path(self):
        _, d = self._detail([self._read(f"m{i}", f"2026-12-01T10:0{i}:00Z", "z.py", "b.py", "m.py") for i in range(2)])
        self.assertEqual([r["path"] for r in d["repeat_reads"]], ["b.py", "m.py", "z.py"])
        self.assertEqual(d["repeat_read_count"], 3)

    def test_polling_only_turn(self):
        recs = [
            _turn("p1", "2026-12-01T10:00:00Z", [("Bash", {"command": "ap wait r1"}), ("Bash", {"command": "sleep 5"})]),
            _turn("p2", "2026-12-01T10:01:00Z", [("Bash", {"command": "/usr/local/bin/ap status --json"})]),
            _turn("p3", "2026-12-01T10:02:00Z", [("Bash", {"command": "ap status"}), ("Read", {"file_path": "x.py"})]),
        ]
        _, d = self._detail(recs)
        self.assertEqual(d["polling"], {"turns": 2, "commands": {"ap wait": 1, "ap status": 1, "sleep": 1}})

    def test_aa_polling_turns_and_mixed_old_new(self):
        recs = [
            _turn("a1", "2026-12-01T10:00:00Z", [("Bash", {"command": "aa wait r1"}), ("Bash", {"command": "/usr/local/bin/aa status --json"})]),
            _turn("a2", "2026-12-01T10:01:00Z", [("Bash", {"command": "ap wait r1"}), ("Bash", {"command": "/opt/x/aa wait r2"}), ("Bash", {"command": "sleep 5"})]),
            _turn("a3", "2026-12-01T10:02:00Z", [("Bash", {"command": "aa status"}), ("Read", {"file_path": "x.py"})]),
            _turn("a4", "2026-12-01T10:03:00Z", [("Bash", {"command": "aa stats"})]),
        ]
        _, d = self._detail(recs)
        self.assertEqual(d["polling"], {"turns": 2, "commands": {
            "ap wait": 1, "ap status": 0, "sleep": 1, "aa wait": 2, "aa status": 1}})

    def test_aa_commands_do_not_inflate_double_reads(self):
        (self.repo / "src").mkdir(parents=True, exist_ok=True)
        (self.repo / "src" / "real.py").write_text("x = 1\n", encoding="utf-8")
        recs = [_turn(f"d{i}", f"2026-12-01T10:0{i}:00Z", [
            ("Bash", {"command": "aa status --repo . src/real.py"}),
            ("Bash", {"command": "/usr/local/bin/aa wait r1 src/real.py"})]) for i in range(3)]
        _, d = self._detail(recs)
        self.assertEqual(d["repeat_read_count"], 0)

    def test_two_gate_commands_in_one_turn(self):
        gate = {"command": "true"}
        _, d = self._detail([_turn("g1", "2026-12-01T10:00:00Z", [("Bash", gate), ("Bash", gate)], tokens=70),
                             _turn("o1", "2026-12-01T10:01:00Z", [("Read", {"file_path": "a.py"})], tokens=5)])
        self.assertEqual(d["gate_watch"], {"turns": 1, "tokens": 70, "mixed_turns": 0})

    def test_mixed_turn_adds_no_tokens(self):
        _, d = self._detail([_turn("g1", "2026-12-01T10:00:00Z", [("Bash", {"command": "true"}), ("Read", {"file_path": "a.py"})], tokens=70)])
        self.assertEqual(d["gate_watch"], {"turns": 0, "tokens": None, "mixed_turns": 1})

    def test_no_gate_configured(self):
        _, d = self._detail([_turn("g1", "2026-12-01T10:00:00Z", [("Bash", {"command": "true"})])],
                            toml='[project]\ntrunk = "trunk"\n')
        self.assertEqual(d["gate_watch"], {"turns": 0, "tokens": None, "mixed_turns": 0})

    def test_withheld_path_never_listed_but_counted(self):
        toml = '[project]\ntrunk = "trunk"\ngate = "true"\nnever_send = ["secret/"]\n'
        recs = [self._read(f"m{i}", f"2026-12-01T10:0{i}:00Z", "secret/k.txt", "pub.py") for i in range(2)]
        summary, d = self._detail(recs, toml=toml)
        self.assertEqual(d["repeat_reads"], [{"path": "pub.py", "reads": 2}])
        self.assertEqual(d["repeat_reads_withheld"], 1)
        self.assertEqual(d["repeat_read_count"], 2)
        self.assertNotIn("secret", json.dumps(d))
        self.assertEqual(summary["double_read_count"], 2)

    def test_withheld_worker_overlap_path(self):
        toml = '[project]\ntrunk = "trunk"\ngate = "true"\nnever_send = ["secret/"]\n'
        append_log(self.repo, {"ts": telemetry._parse_ts("2026-12-01T10:00:30Z"), "event": "landed",
                               "run_id": "r1", "changed_files": ["secret/k.txt", "pub.py"]})
        _, d = self._detail([_turn("m0", "2026-12-01T10:00:00Z", [("Bash", {"command": "ap wait r1"})]),
                             self._read("m1", "2026-12-01T10:01:00Z", "secret/k.txt", "pub.py")], toml=toml)
        self.assertEqual(d["worker_overlap"], {"files": 2, "paths": ["pub.py"], "withheld": 1})


class DriverSessionTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name), name="repo")
        p = mock.patch.dict(os.environ, {"HOME": str(Path(tmp.name) / "home")})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("AP_TRANSCRIPT", None)

    def test_no_driver_detected(self):
        acct, session = telemetry.driver_session(self.repo)
        self.assertIsNone(acct)
        self.assertEqual(session, {"tokens": None, "cache_read": None, "source": "unavailable"})

    def test_claude_session_counts_this_session_only(self):
        _jsonl(self.transcript_dir / "s1.jsonl", [
            {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 30}}},
        ])
        acct, session = telemetry.driver_session(self.repo)
        self.assertEqual(acct, "claude")
        self.assertEqual(session["source"], "transcript")
        self.assertEqual(session["tokens"], 180)  # includes cache reads, as orchestrator_tokens does
        self.assertEqual(session["cache_read"], 30)


class ClaudeConfigDirTranscriptTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = copy_repo(self.tmp, name="repo")
        self.cfg = self.tmp / "claude-cfg"
        self.home = self.tmp / "home"
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(self.repo.resolve()))
        self.proj = self.cfg / "projects" / slug
        self.line = {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 30}}}
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.cfg), "AP_TRANSCRIPT_DIR": ""})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("AP_TRANSCRIPT", None)

    def test_find_session_and_driver_session_read_claude_config_dir(self):
        _jsonl(self.proj / "s1.jsonl", [self.line])
        aliases = (self.repo.resolve(),)
        self.assertEqual(telemetry._find_session("claude", aliases), self.proj / "s1.jsonl")
        acct, session = telemetry.driver_session(self.repo)
        self.assertEqual(acct, "claude")
        self.assertEqual(session["tokens"], 180)

    def test_blank_claude_config_dir_falls_back_to_home(self):
        _jsonl(self.proj / "s1.jsonl", [self.line])
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "  "}):
            self.assertIsNone(telemetry._find_session("claude", (self.repo.resolve(),)))

    def test_ap_transcript_dir_overrides_claude_config_dir(self):
        _jsonl(self.proj / "s1.jsonl", [self.line])
        other = self.tmp / "other"
        _jsonl(other / "s2.jsonl", [self.line])
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT_DIR": str(other)}):
            self.assertEqual(telemetry._find_session("claude", (self.repo.resolve(),)), other / "s2.jsonl")


class BashTokenFsErrorTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        (self.repo / "real.py").write_text("x = 1\n")
        self.tracker = telemetry._Tracker((self.repo,), {"green_files": {}, "worktrees": []})

    def _run(self, tok):
        self.tracker.record_tool("Bash", {"command": f"cat {tok}"}, "t1")
        return self.tracker.read_turns

    def test_long_token_with_slash_is_not_a_read(self):
        self.assertEqual(self._run("a/" + "x" * 5000), {})

    def test_nul_token_is_not_a_read(self):
        self.assertEqual(self._run("a/b\x00c.py"), {})

    def test_real_file_token_still_counted(self):
        self.assertIn("real.py", self._run("real.py"))
