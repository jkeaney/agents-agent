"""Tests for pooled agy usage readings."""
import json
import os
from datetime import datetime
from pathlib import Path
from unittest import mock

from agent_pipeline import usage
from agent_pipeline.scoring import usage as scoring_usage
from agent_pipeline.usage import agy as agy_usage
from tests.helpers import HermeticTestCase


class AgyReaderTests(HermeticTestCase):
    def test_argon_is_its_own_pool(self):
        from agent_pipeline.usage.agy import _parse
        raw = {"command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.0}]},
            {"name": "Gemini 4 Argon", "buckets": [{"window": "weekly", "remaining_fraction": 1.0}]},
        ]}}}
        self.assertEqual({r.window: r.used for r in _parse(raw)},
                         {"weekly:gemini": 1.0, "weekly:gemini-4-argon": 0.0})

    def test_colliding_pools_keep_the_higher_use(self):
        from agent_pipeline.usage.agy import _parse
        high = {"name": "Other Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.0,
                 "reset_time": "2026-12-01T09:00:00Z"}]}
        low = {"name": "Other", "buckets": [{"window": "weekly", "remaining_fraction": 1.0,
                "reset_time": "2026-12-08T09:00:00Z"}]}
        for groups in ([high, low], [low, high]):
            with self.subTest(groups=groups):
                readings = _parse({"command": {"data": {"groups": groups}}})
                self.assertEqual(len(readings), 1)
                self.assertEqual((readings[0].window, readings[0].used, readings[0].resets_at),
                                 ("weekly:other", 1.0, datetime.fromisoformat("2026-12-01T09:00:00+00:00").timestamp()))

    def test_explicit_provider_check_runs_when_background_probe_disabled(self):
        from agent_pipeline.commands import doctor
        from agent_pipeline.usage import agy as agy_usage
        from types import SimpleNamespace
        executable = Path(self.state_home) / "agy"
        executable.write_text("#!/bin/sh\n"
                              "[ \"$*\" = '-p /usage --model gemini-4-hydrogen-medium --output-format json' ] || exit 1\n"
                              "echo '{\"command\":{\"data\":{\"groups\":[{}]}}}'\n")
        executable.chmod(0o700)
        with mock.patch.dict(os.environ, {"AP_AGY_USAGE_PROBE": "off", "AP_EXECUTOR_AGY": str(executable)}), \
                mock.patch.object(agy_usage, "_cheapest_agy_model", return_value="gemini-4-hydrogen-medium"):
            status, _ = doctor._agy_status(SimpleNamespace(keep_env=()))
        self.assertEqual(status, "ok")

    def test_pooled_windows_with_resets(self):
        raw = json.loads((Path(__file__).parent / "fixtures/usage/agy-usage.json").read_text())
        scoring_usage.register_usage_readers()
        with mock.patch.object(agy_usage, "probe_agy_usage", return_value=raw):
            readings = usage.read("agy", "agy", context={"now": 1000.0})
        actual = {r.window: (r.used, r.resets_at) for r in readings or []}
        expected = {
            "5h:gemini": (0.2, "2026-12-01T09:00:00+00:00"),
            "weekly:gemini": (0.4, "2026-12-07T09:00:00+00:00"),
            "5h:3p": (0.5, "2026-12-01T10:00:00+00:00"),
            "weekly:3p": (0.75, "2026-12-08T10:00:00+00:00"),
        }
        self.assertEqual(set(actual), set(expected))
        for name, (used, reset) in expected.items():
            self.assertAlmostEqual(actual[name][0], used)
            self.assertEqual(actual[name][1], datetime.fromisoformat(reset).timestamp())

    def test_unknown_group_still_reported(self):
        raw = {"command": {"data": {"groups": [{"name": "Other Models", "buckets": [
            {"window": "5h", "remaining_fraction": 0.7, "reset_time": "2026-12-01T09:00:00Z"}]}]}}}
        scoring_usage.register_usage_readers()
        with mock.patch.object(agy_usage, "probe_agy_usage", return_value=raw):
            readings = usage.read("agy", "agy", context={"now": 1000.0})
        self.assertEqual([r.window for r in readings], ["5h:other"])

    def test_snapshot_reuses_recent_refresh(self):
        from agent_pipeline.quota import QuotaBook
        raw = json.loads((Path(__file__).parent / "fixtures/usage/agy-usage.json").read_text())
        book = QuotaBook(Path(self.state_home))
        with mock.patch.object(agy_usage, "probe_agy_usage", return_value=raw) as probe:
            book.refresh_usage(1000.0)
            book.refresh_usage(1001.0)
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(book.utilization("agy", 1001.0)["5h:gemini"], 0.2)
        probes = book.path.with_name("usage-probes.json")
        self.assertEqual(json.loads(probes.read_text())["agy"], 1000.0)

    def test_refused_probe_model_retries_with_a_listed_model(self):
        # agy refuses the catalogue's cheapest model and lists what it offers now (AP-749).
        fixture = json.loads((Path(__file__).parent / "fixtures/usage/agy-usage.json").read_text())
        executable = Path(self.state_home) / "agy"
        refusal = json.dumps({"status": "ERROR", "error": "model gemini-4-hydrogen-medium is not "
                              "recognized. Available models: Gemini 4 Neon (High), Gemini 4 Neon (Low)"})
        executable.write_text("#!/bin/sh\n"
                              "if [ \"$4\" != 'Gemini 4 Neon (Low)' ]; then\n"
                              f"  echo '{refusal}'\n  exit 1\nfi\n"
                              f"echo '{json.dumps(fixture)}'\n")
        executable.chmod(0o700)
        scoring_usage.register_usage_readers()
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_AGY": str(executable), "AP_AGY_USAGE_PROBE": "on"}), \
                mock.patch.object(agy_usage, "_cheapest_agy_model", return_value="gemini-4-hydrogen-medium"):
            readings = usage.read("agy", "agy", context={"now": 1000.0})
        self.assertEqual(sorted(r.window for r in readings), sorted(
            ["5h:gemini", "weekly:gemini", "5h:3p", "weekly:3p"]))

    def test_refused_probe_records_agy_error_and_no_readings(self):
        from agent_pipeline.usage import agy as agy_usage
        executable = Path(self.state_home) / "agy"
        refusal = json.dumps({"status": "ERROR", "error": "model 'x' is not recognized. "
                              "Available models: Gemini 4 Neon (High)"})
        executable.write_text(f"#!/bin/sh\necho '{refusal}'\nexit 1\n")
        executable.chmod(0o700)
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_AGY": str(executable)}), \
                mock.patch.object(agy_usage, "_cheapest_agy_model", return_value="gemini-4-hydrogen-medium"):
            with self.assertRaises(agy_usage.AgyProbeError) as caught:
                agy_usage.probe_agy_usage(explicit=True)
        self.assertIn("is not recognized", caught.exception.reason)
        self.assertNotIn("Available models", caught.exception.reason)
        self.assertLessEqual(len(caught.exception.reason), 200)

    def test_timeout_is_unmeasured(self):
        import subprocess
        scoring_usage.register_usage_readers()
        with mock.patch.object(agy_usage, "probe_agy_usage", side_effect=subprocess.TimeoutExpired("agy", 15)):
            self.assertIsNone(usage.read("agy", "agy", context={"now": 1000.0}))

    def test_dynamic_windows_accepted_and_invalid_skipped(self):
        from agent_pipeline.usage.agy import _parse
        raw = {"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"window": "daily", "remaining_fraction": 0.6, "reset_time": "2026-12-02T00:00:00Z"},
            {"window": "monthly", "remaining_fraction": 0.25},
            {"window": "24h", "remaining_fraction": 0.8},
            {"window": "30d", "remaining_fraction": 0.1},
            {"window": "bogus", "remaining_fraction": 0.5},
            {"window": "0h", "remaining_fraction": 0.5},
            {"window": "5h:nested", "remaining_fraction": 0.5},
            {"window": None, "remaining_fraction": 0.5},
            {"window": 123, "remaining_fraction": 0.5},
        ]}]}}}
        readings = _parse(raw)
        self.assertEqual(
            {r.window: r.used for r in readings},
            {"daily:gemini": 0.4, "monthly:gemini": 0.75, "24h:gemini": 0.2, "30d:gemini": 0.9},
        )
