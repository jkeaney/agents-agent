import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline.usage import Reading, has_reader, load_builtin, windows_for
from tests.helpers import HermeticTestCase

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "usage"


class CodexReaderTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        self.codex_home = Path(tempfile.mkdtemp(prefix="ap-codex-home-"))
        self.addCleanup(shutil.rmtree, self.codex_home, ignore_errors=True)

    def _put_rollout(self, rel_dir: str, name: str, content: str, mtime: float | None = None) -> Path:
        target_dir = self.codex_home / "sessions" / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / name
        path.write_text(content)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def test_reads_both_windows_from_server(self):
        from agent_pipeline.usage import codex

        lines = (FIXTURES / "codex-ratelimits.jsonl").read_text().splitlines()

        def fake_rpc(*, keep_env=(), timeout=codex.CODEX_PROBE_TIMEOUT_S):
            return codex._parse_rpc_lines(lines)

        readings = codex.read_codex_usage("codex", context={"now": 1764440000.0}, _rpc=fake_rpc)
        self.assertEqual(
            readings,
            [
                Reading("5h", 0.0, 1764450000.0, "codex app-server", False),
                Reading("weekly", 0.93, 1764968400.0, "codex app-server", False),
            ],
        )

    def test_registers_codex_with_windows(self):
        load_builtin()
        self.assertTrue(has_reader("codex"))
        self.assertEqual(windows_for("codex"), ["5h", "weekly"])

    def test_server_failure_falls_back_to_session_file(self):
        from agent_pipeline.usage import codex

        self._put_rollout(
            "2026/11/28",
            "rollout-old.jsonl",
            json.dumps({
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {"used_percent": 99.0, "window_minutes": 300, "resets_at": 1764450000},
                    },
                },
            }) + "\n",
            mtime=1000.0,
        )
        self._put_rollout(
            "2026/11/29",
            "rollout-new.jsonl",
            (FIXTURES / "codex-rollout.jsonl").read_text(),
            mtime=2000.0,
        )

        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            readings = codex.read_codex_usage(
                "codex",
                context={"now": 1764440000.0},
                _rpc=lambda **kw: None,
            )

        self.assertEqual(
            readings,
            [
                Reading("5h", 0.25, 1764450000.0, "codex session file", True),
                Reading("weekly", 0.80, 1764968400.0, "codex session file", True),
            ],
        )

    def test_passed_reset_reads_zero(self):
        from agent_pipeline.usage import codex

        self._put_rollout(
            "2026/11/29",
            "rollout-passed.jsonl",
            (FIXTURES / "codex-rollout.jsonl").read_text(),
        )
        # 5h resets_at is 1764450000 (passed at now=1764500000), weekly is 1764968400 (future).
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            readings = codex.read_codex_usage(
                "codex",
                context={"now": 1764500000.0},
                _rpc=lambda **kw: None,
            )

        self.assertEqual(
            readings,
            [
                Reading("5h", 0.0, None, "codex session file", True),
                Reading("weekly", 0.80, 1764968400.0, "codex session file", True),
            ],
        )

    def test_window_names_from_minutes(self):
        from agent_pipeline.usage import codex

        payload = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": None},
                    "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": None},
                }
            }
        }
        self.assertEqual(
            [r.window for r in codex._readings_from_server(payload)],
            ["5h", "weekly"],
        )
        self.assertEqual(codex._window_name(300), "5h")
        self.assertEqual(codex._window_name(10080), "weekly")
        self.assertEqual(codex._window_name(43200), "monthly")
        self.assertEqual(codex._window_name(50000), "monthly")
        self.assertEqual(codex._window_name(60), "60m")
        self.assertIsNone(codex._window_name(None))
        self.assertIsNone(codex._window_name(0))
        self.assertIsNone(codex._window_name(True))

        # Out-of-range usedPercent and null window are skipped/dropped.
        bad_payload = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {"usedPercent": 105, "windowDurationMins": 300, "resetsAt": None},
                    "secondary": None,
                }
            }
        }
        self.assertEqual(codex._readings_from_server(bad_payload), [])

    def test_probe_off_in_tests(self):
        from agent_pipeline.usage import codex

        self.assertEqual(os.environ.get("AP_CODEX_USAGE_PROBE"), "off")
        with mock.patch("subprocess.Popen") as popen:
            self.assertIsNone(codex._rpc())
            popen.assert_not_called()

    def test_missing_or_unreadable_session_files_return_empty(self):
        from agent_pipeline.usage import codex

        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            self.assertEqual(
                codex.read_codex_usage("codex", context={"now": 1000.0}, _rpc=lambda **kw: None),
                [],
            )

        self._put_rollout("2026/11/29", "rollout-bad.jsonl", "{not json\n\n")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            self.assertEqual(
                codex.read_codex_usage("codex", context={"now": 1000.0}, _rpc=lambda **kw: None),
                [],
            )

    def test_real_transport_env_scrub_and_error_fallback(self):
        from agent_pipeline.usage import codex

        fake_bin = Path(tempfile.mkdtemp(prefix="ap-fake-codex-"))
        self.addCleanup(shutil.rmtree, fake_bin, ignore_errors=True)
        fake_codex = fake_bin / "codex-fake.py"
        env_dump = fake_bin / "env.json"
        fake_codex.write_text(
            f"import json, os, sys\n"
            f"if sys.argv[1:] != ['app-server']: sys.exit(2)\n"
            f"with open({str(env_dump)!r}, 'w') as f: json.dump(dict(os.environ), f)\n"
            f"for line in sys.stdin:\n"
            f"    msg = json.loads(line)\n"
            f"    if msg.get('method') == 'initialize':\n"
            f"        print(json.dumps({{'jsonrpc': '2.0', 'id': msg['id'], 'result': {{}}}}), flush=True)\n"
            f"    elif msg.get('method') == 'account/rateLimits/read':\n"
            f"        print(json.dumps({{'jsonrpc': '2.0', 'id': msg['id'], 'result': {{'rateLimitsByLimitId': {{'codex': {{'primary': {{'usedPercent': 15, 'windowDurationMins': 300, 'resetsAt': 2000}}, 'secondary': None}}}}}}}}), flush=True)\n"
            f"        break\n"
        )
        wrapper = fake_bin / "codex"
        wrapper.write_text(f"#!/bin/sh\nexec {sys.executable!r} {str(fake_codex)!r} \"$@\"\n")
        wrapper.chmod(0o755)

        with mock.patch.dict(os.environ, {
            "AP_CODEX_USAGE_PROBE": "on",
            "AP_EXECUTOR_CODEX": str(wrapper),
            "OPENAI_API_KEY": "secret-should-be-scrubbed",
        }):
            readings = codex.read_codex_usage("codex", context={"now": 1000.0})

        self.assertEqual(
            readings,
            [Reading("5h", 0.15, 2000.0, "codex app-server", False)],
        )
        seen_env = json.loads(env_dump.read_text())
        self.assertNotIn("OPENAI_API_KEY", seen_env)

    def test_real_transport_failures_fall_back(self):
        from agent_pipeline.usage import codex

        self._put_rollout(
            "2026/11/29",
            "rollout-fallback.jsonl",
            (FIXTURES / "codex-rollout.jsonl").read_text(),
        )
        fake_bin = Path(tempfile.mkdtemp(prefix="ap-fake-codex-err-"))
        self.addCleanup(shutil.rmtree, fake_bin, ignore_errors=True)
        script = fake_bin / "codex-err.py"
        wrapper = fake_bin / "codex"
        wrapper.write_text(f"#!/bin/sh\nexec {sys.executable!r} {str(script)!r} \"$@\"\n")
        wrapper.chmod(0o755)

        cases = [
            "import sys; sys.exit(1)\n",
            "print('not json', flush=True)\n",
            "import json; print(json.dumps({'jsonrpc': '2.0', 'id': 2, 'error': {'code': -1, 'message': 'fail'}}), flush=True)\n",
            "import time; time.sleep(2)\n",
        ]
        for body in cases:
            script.write_text(body)
            with mock.patch.dict(os.environ, {
                "AP_CODEX_USAGE_PROBE": "on",
                "AP_EXECUTOR_CODEX": str(wrapper),
                "CODEX_HOME": str(self.codex_home),
            }):
                self.assertIsNone(codex._rpc(timeout=0.1))
                readings = codex.read_codex_usage(
                    "codex",
                    context={"now": 1764440000.0},
                    _rpc=lambda **kw: codex._rpc(timeout=0.1, **kw),
                )
                self.assertEqual(len(readings), 2)
                self.assertEqual(readings[0].source, "codex session file")
                self.assertTrue(readings[0].estimate)

    def test_additional_window_slots_and_limit_ids(self):
        from agent_pipeline.usage import codex

        payload = {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 2000},
                    "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": 3000},
                    "tertiary": {"usedPercent": 50, "windowDurationMins": 43200, "resetsAt": 4000},
                    "dailySlot": {"usedPercent": 30, "windowDurationMins": 1440, "resetsAt": 2500},
                    "credits": {"hasCredits": False, "unlimited": False},
                },
                "Codex-Spark": {
                    "primary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 2100},
                },
                "bad:pool": {
                    "primary": {"usedPercent": 90, "windowDurationMins": 300, "resetsAt": 2200},
                },
                "has space": {
                    "primary": {"usedPercent": 90, "windowDurationMins": 300, "resetsAt": 2200},
                },
                "not-a-dict": "ignored",
            }
        }
        readings = codex._readings_from_server(payload)
        self.assertEqual(
            readings,
            [
                Reading("5h", 0.1, 2000.0, "codex app-server", False),
                Reading("weekly", 0.2, 3000.0, "codex app-server", False),
                Reading("1440m", 0.3, 2500.0, "codex app-server", False),
                Reading("monthly", 0.5, 4000.0, "codex app-server", False),
                Reading("5h:codex-spark", 0.4, 2100.0, "codex app-server", False),
            ],
        )

        # Session fallback also picks up additional window slots.
        self._put_rollout(
            "2026/11/29",
            "rollout-extra.jsonl",
            json.dumps({
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {"used_percent": 10.0, "window_minutes": 300, "resets_at": 2000},
                        "monthly": {"used_percent": 65.0, "window_minutes": 43200, "resets_at": 5000},
                    },
                },
            }) + "\n",
        )
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}):
            fallback = codex.read_codex_usage("codex", context={"now": 1000.0}, _rpc=lambda **kw: None)
        self.assertEqual(
            fallback,
            [
                Reading("5h", 0.1, 2000.0, "codex session file", True),
                Reading("monthly", 0.65, 5000.0, "codex session file", True),
            ],
        )
