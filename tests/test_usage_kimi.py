import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent_pipeline.usage import Reading
from tests.helpers import HermeticTestCase, MINIMAL_TOML

FIXTURE = Path(__file__).parent / "fixtures" / "usage" / "kimi-usages.json"


class KimiReaderTests(HermeticTestCase):
    def test_config_accepts_kimi_in_fresh_process_without_loading_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / ".agent-pipeline.toml").write_text(MINIMAL_TOML + """
[profiles.kimi]
base_url = "https://example.test"
key_env = "KIMI_API_KEY"
key_as = "ANTHROPIC_AUTH_TOKEN"
model = "kimi-for-coding"
reader = "kimi"
""")
            script = """
import sys
from pathlib import Path
from agent_pipeline.config import load_config
assert 'agent_pipeline.usage.kimi' not in sys.modules
assert load_config(Path(sys.argv[1])).profiles['kimi'].reader == 'kimi'
assert 'agent_pipeline.usage.kimi' not in sys.modules
"""
            result = subprocess.run([sys.executable, "-c", script, str(repo)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_reads_three_windows(self):
        from agent_pipeline.usage.kimi import read_kimi_usage

        profile = SimpleNamespace(account="claude-kimi", base_url="https://example.test/coding/", key_env="TEST_KIMI_KEY", reader="kimi")
        context = {"config": SimpleNamespace(profiles={"kimi": profile})}
        with mock.patch.dict(os.environ, {"TEST_KIMI_KEY": "test-key", "AP_KIMI_USAGE_PROBE": "on"}):
            readings = read_kimi_usage("claude-kimi", context=context, _get=lambda *args, **kwargs: (200, FIXTURE.read_bytes()))
        reset = datetime(2026, 12, 21, tzinfo=timezone.utc).timestamp()
        five = datetime(2026, 11, 24, 5, tzinfo=timezone.utc).timestamp()
        self.assertEqual(readings, [Reading("5h", 0.0, five, "kimi /v1/usages", False),
                                    Reading("monthly", 0.86, reset, "kimi /v1/usages", False),
                                    Reading("monthly:code", 1.0, reset, "kimi /v1/usages", False)])

    def context(self, base_url="https://example.test/coding/"):
        profile = SimpleNamespace(account="claude-kimi", base_url=base_url,
                                  key_env="TEST_KIMI_KEY", reader="kimi")
        return {"config": SimpleNamespace(profiles={"kimi": profile})}

    def test_url_join(self):
        from agent_pipeline.usage.kimi import read_kimi_usage, KIMI_PROBE_TIMEOUT_S
        for base in ("https://example.test/coding", "https://example.test/coding/"):
            with self.subTest(base=base), mock.patch.dict(os.environ, {"TEST_KIMI_KEY": "secret", "AP_KIMI_USAGE_PROBE": "on"}):
                get = mock.Mock(return_value=(200, FIXTURE.read_bytes()))
                read_kimi_usage("claude-kimi", context=self.context(base), _get=get)
                get.assert_called_once_with("https://example.test/coding/v1/usages",
                                            headers={"User-Agent": "agent-pipeline", "Authorization": "Bearer secret"},
                                            timeout=KIMI_PROBE_TIMEOUT_S)

    def test_no_key_no_reading(self):
        from agent_pipeline.usage.kimi import read_kimi_usage
        with mock.patch.dict(os.environ, {"AP_KIMI_USAGE_PROBE": "on"}):
            os.environ.pop("TEST_KIMI_KEY", None)
            get = mock.Mock()
            self.assertEqual(read_kimi_usage("claude-kimi", context=self.context(), _get=get), [])
            get.assert_not_called()

    def test_key_never_logged(self):
        from urllib.error import HTTPError
        from agent_pipeline.usage.kimi import read_kimi_usage
        key = "secret-key-value"
        error = HTTPError(key, 401, key, {}, None)
        self.addCleanup(error.close)
        with mock.patch.dict(os.environ, {"TEST_KIMI_KEY": key, "AP_KIMI_USAGE_PROBE": "on"}):
            with self.assertLogs("agent_pipeline.usage.kimi", level="WARNING") as logs:
                result = read_kimi_usage("claude-kimi", context=self.context(),
                                        _get=mock.Mock(side_effect=error))
        self.assertEqual(result, [])
        self.assertNotIn(key, str(logs.output) + str(result))
        self.assertIn("HTTP 401", str(logs.output))

    def test_bad_status_no_reading(self):
        from agent_pipeline.usage.kimi import read_kimi_usage
        with mock.patch.dict(os.environ, {"TEST_KIMI_KEY": "secret", "AP_KIMI_USAGE_PROBE": "on"}):
            self.assertEqual(read_kimi_usage("claude-kimi", context=self.context(), _get=lambda *a, **kw: (503, b"secret")), [])

    def test_probe_off_in_tests(self):
        from agent_pipeline.usage.kimi import read_kimi_usage
        self.assertEqual(os.environ["AP_KIMI_USAGE_PROBE"], "off")
        get = mock.Mock()
        with mock.patch.dict(os.environ, {"TEST_KIMI_KEY": "secret"}):
            self.assertEqual(read_kimi_usage("claude-kimi", context=self.context(), _get=get), [])
        get.assert_not_called()

    def test_invalid_windows_and_json(self):
        import json
        from agent_pipeline.usage.kimi import read_kimi_usage
        payload = json.loads(FIXTURE.read_text())
        with mock.patch.dict(os.environ, {"TEST_KIMI_KEY": "secret", "AP_KIMI_USAGE_PROBE": "on"}):
            for bad in (b"{", b"[]"):
                self.assertEqual(read_kimi_usage("claude-kimi", context=self.context(), _get=lambda *a, **k: (200, bad)), [])
            for field, value in (("used_ratio", 1.01), ("used_ratio", -0.01), ("used_ratio", True), ("reset_time", None)):
                data = json.loads(json.dumps(payload))
                data["usages"]["limit_5h"][field] = value
                result = read_kimi_usage("claude-kimi", context=self.context(), _get=lambda *a, **k: (200, json.dumps(data)))
                self.assertEqual([r.window for r in result], ["monthly", "monthly:code"])
            del payload["usages"]["limit_month_code"]
            result = read_kimi_usage("claude-kimi", context=self.context(), _get=lambda *a, **k: (200, json.dumps(payload)))
            self.assertEqual([r.window for r in result], ["5h", "monthly"])

    def test_registration(self):
        from agent_pipeline.usage import load_builtin, has_reader, windows_for
        load_builtin()
        self.assertTrue(has_reader("kimi"))
        self.assertEqual(windows_for("kimi"), ["5h", "monthly", "monthly:code"])

    def test_dynamic_limit_windows(self):
        import json
        from agent_pipeline.usage.kimi import read_kimi_usage

        reset = "2026-12-21T00:00:00Z"
        reset_ts = datetime(2026, 12, 21, tzinfo=timezone.utc).timestamp()
        payload = {"usages": {
            "limit_5h": {"used_ratio": 0.1, "reset_time": reset},
            "limit_month_total": {"used_ratio": 0.2, "reset_time": reset},
            "limit_month_code": {"used_ratio": 0.3, "reset_time": reset},
            "limit_day_total": {"used_ratio": 0.4, "reset_time": reset},
            "limit_day_search": {"used_ratio": 0.5, "reset_time": reset},
            "limit_week": {"used_ratio": 0.6, "reset_time": reset},
            "limit_week_Code": {"used_ratio": 0.7, "reset_time": reset},
            "limit_24h": {"used_ratio": 0.8, "reset_time": reset},
            "limit_30d_pro-1": {"used_ratio": 0.9, "reset_time": reset},
            # Invalid or non-limit entries should be skipped safely.
            "limit_0h": {"used_ratio": 0.5, "reset_time": reset},
            "limit_unknown": {"used_ratio": 0.5, "reset_time": reset},
            "limit_week_bad:pool": {"used_ratio": 0.5, "reset_time": reset},
            "limit_week_": {"used_ratio": 0.5, "reset_time": reset},
            "other_5h": {"used_ratio": 0.5, "reset_time": reset},
        }}
        with mock.patch.dict(os.environ, {"TEST_KIMI_KEY": "secret", "AP_KIMI_USAGE_PROBE": "on"}):
            readings = read_kimi_usage(
                "claude-kimi",
                context=self.context(),
                _get=lambda *a, **k: (200, json.dumps(payload)),
            )
        self.assertEqual(
            [(r.window, r.used, r.resets_at) for r in readings],
            [
                ("5h", 0.1, reset_ts),
                ("monthly", 0.2, reset_ts),
                ("monthly:code", 0.3, reset_ts),
                ("24h", 0.8, reset_ts),
                ("30d:pro-1", 0.9, reset_ts),
                ("daily:search", 0.5, reset_ts),
                ("daily", 0.4, reset_ts),
                ("weekly", 0.6, reset_ts),
                ("weekly:code", 0.7, reset_ts),
            ],
        )
