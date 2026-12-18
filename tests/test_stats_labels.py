"""`ap stats` names the window each figure covers, keeps one token definition, and shows
the window share of a model on a subscription account with a measured window."""
import contextlib
import io
import json
import os
import tempfile
import time
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, quota, telemetry
from agent_pipeline.scoring.log import append_run
from tests.helpers import HermeticTestCase, copy_repo


class StatsLabelTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name), name="repo")
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\n[accounts]\nenabled = ["claude"]\n'
        )
        # One timestamped orchestrator message gives the session a start (2026-12-01).
        self.transcript = self.repo / "orch.jsonl"
        self.transcript.write_text(json.dumps({
            "type": "assistant", "sessionId": "s-labels", "timestamp": "2026-12-01T10:00:00Z",
            "message": {"id": "m1", "usage": {"input_tokens": 10}, "content": []},
        }) + "\n", encoding="utf-8")

    def _log(self, rid, *, model="sonnet", outcome="landed", tokens=None, **extra):
        append_run(self.repo, {
            "run_id": rid, "item_id": rid, "executor": "claude", "model": model, "effort": "medium",
            "cls": "medium", "task_class": "medium", "outcome": outcome, "wall_s": 10.0, "attempt": 1,
            "tokens": {"input": 1000, "output": 500} if tokens is None else tokens, **extra,
        })

    def _run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(self.transcript)}):
            code = cli.main(["--repo", str(self.repo), "stats", *argv])
        return code, out.getvalue(), err.getvalue()

    def _json(self, *argv):
        code, out, err = self._run_cli("--json", *argv)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def _sonnet_line(self, text):
        return next(line for line in text.splitlines() if line.strip().startswith("sonnet@"))

    def test_run_tokens_have_one_definition_and_cache_read_is_its_own_figure(self):
        self.assertEqual(telemetry.run_usage({"usage": {"input_tokens": 10, "cache_read_input_tokens": 90}}), (100, 90))
        self._log("w-1", tokens={"input": 100, "output": 50, "cache_read": 400, "cache_write": 0, "total": 550})

        payload = self._json("--runs")
        self.assertEqual(payload["runs"][0]["tokens"], 550)
        self.assertEqual(payload["runs"][0]["cache_read_tokens"], 400)
        self.assertEqual(payload["telemetry"]["worker_tokens"], 550)
        self.assertEqual(payload["telemetry"]["worker_cache_read_tokens"], 400)
        self.assertTrue(payload["telemetry"]["tokens_include_cache_read"])

    def test_json_names_the_window_of_runs_and_telemetry(self):
        payload = self._json()
        self.assertEqual(payload["windows"]["runs"], "all time")
        self.assertTrue(payload["windows"]["telemetry"].startswith("orchestrator session from 2026-12-01T10:00:00"),
                        payload["windows"])
        self.assertTrue(payload["telemetry"]["tokens_include_cache_read"])

        since = self._json("--since", "7d")
        self.assertEqual(since["windows"], {"runs": "since 7d", "telemetry": "since 7d"})

    def test_text_names_the_window_of_runs_and_telemetry(self):
        code, out, err = self._run_cli()
        self.assertEqual(code, 0, err)
        self.assertIn("RUNS (all time)", out)
        self.assertIn("orchestrator session from 2026-12-01", out)
        self.assertIn("tokens include cache_read", out)

    def test_measured_subscription_window_share_is_sum_of_run_shares(self):
        quota.QuotaBook(self.repo).record_utilization("claude", {"5h": 0.5}, time.time())
        self._log("s-1", window_share={"5h": 0.10, "overlap": 0, "diagnostic": True})
        self._log("s-2", window_share={"5h": 0.05, "overlap": 0, "diagnostic": True})

        payload = self._json()
        row = next(r for r in payload["models"]["by_class"]["medium"] if r["model"] == "sonnet")
        self.assertEqual(row["window_share"], {"5h": 0.15})

        _, out, _ = self._run_cli()
        self.assertIn("share=5h:15.0%", self._sonnet_line(out))

    def test_unmeasured_account_shows_null_and_dash_never_zero(self):
        self._log("s-1")
        payload = self._json()
        row = next(r for r in payload["models"]["by_class"]["medium"] if r["model"] == "sonnet")
        self.assertIsNone(row["window_share"])

        _, out, _ = self._run_cli()
        self.assertIn("share=-", self._sonnet_line(out))

    def test_measured_window_with_runs_lacking_deltas_shows_dash_not_zero(self):
        quota.QuotaBook(self.repo).record_utilization("claude", {"5h": 0.5}, time.time())
        self._log("s-1")
        payload = self._json()
        row = next(r for r in payload["models"]["by_class"]["medium"] if r["model"] == "sonnet")
        self.assertEqual(row["window_share"], {"5h": None})

        _, out, _ = self._run_cli()
        self.assertIn("share=5h:-", self._sonnet_line(out))

    def test_stats_json_and_text_show_role_breakdowns_per_landed_legacy_label_and_units(self):
        # Transcript with explicit cache_read on both parent orchestrator and sidechain subagent.
        self.transcript.write_text("\n".join([
            json.dumps({
                "type": "assistant", "sessionId": "s-labels", "timestamp": "2026-12-01T10:00:00Z",
                "message": {"id": "m1", "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 850}, "content": []},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "s-labels", "isSidechain": True, "timestamp": "2026-12-01T10:01:00Z",
                "message": {"id": "s1", "usage": {"input_tokens": 40, "output_tokens": 10, "cache_read_input_tokens": 150}, "content": []},
            }),
        ]) + "\n", encoding="utf-8")
        self._log("w-1", outcome="landed",
                  tokens={"input": 100, "output": 50, "cache_read": 400, "cache_write": 0, "total": 550},
                  cost_usd=0.25)
        self._log("rv-1", item_id="w-1-review", outcome="abandoned",
                  tokens={"input": 60, "output": 40, "cache_read": 200, "cache_write": 0, "total": 300})

        payload = self._json("--runs")
        t = payload["telemetry"]
        self.assertEqual(t["landed_builders"], 1)
        self.assertEqual(t["roles"]["orchestrator"]["cache_read"], 850)
        self.assertEqual(t["roles"]["orchestrator"]["remaining"], 150)
        self.assertEqual(t["roles"]["subagent"]["cache_read"], 150)
        self.assertEqual(t["roles"]["subagent"]["remaining"], 50)
        self.assertEqual(t["roles"]["builder"]["cache_read"], 400)
        self.assertEqual(t["roles"]["builder"]["remaining"], 150)
        self.assertEqual(t["roles"]["builder"]["measured_cost_usd"], 0.25)
        self.assertEqual(t["roles"]["review"]["cache_read"], 200)
        self.assertEqual(t["roles"]["review"]["remaining"], 100)
        self.assertIsNone(t["roles"]["review"]["measured_cost_usd"])
        self.assertEqual(t["totals"]["total"], 2050)
        self.assertEqual(t["totals"]["cache_read"], 1600)
        self.assertEqual(t["totals"]["remaining"], 450)
        self.assertIn("legacy", t["legacy_tokens_per_landing"]["label"].lower())
        self.assertEqual(t["legacy_tokens_per_landing"]["value"], 1200.0)
        self.assertIn("token_volume", t["units"])
        self.assertIn("measured_cost", t["units"])

        by_id = {r["run_id"]: r for r in payload["runs"]}
        self.assertEqual(by_id["w-1"]["remaining_tokens"], 150)
        self.assertEqual(by_id["w-1"]["measured_cost_usd"], 0.25)
        self.assertEqual(by_id["rv-1"]["remaining_tokens"], 100)
        self.assertIsNone(by_id["rv-1"]["measured_cost_usd"])

        code, out, err = self._run_cli("--runs")
        self.assertEqual(code, 0, err)
        self.assertIn("legacy", out.lower())
        self.assertIn("orchestrator", out)
        self.assertIn("subagent", out)
        self.assertIn("builder", out)
        self.assertIn("review", out)
        self.assertIn("remaining=150", out)
        self.assertIn("measured_usd=$0.25", out)
        self.assertIn("measured_usd=unmeasured", out)

    def test_stats_missing_breakdown_and_zero_landings_stay_unknown_in_text_and_json(self):
        # Default transcript has {"input_tokens": 10} (missing cache_read breakdown); worker has missing breakdown & rework (0 landings).
        self._log("w-1", outcome="rework", tokens={"input": 1000, "output": 500}, cost_est=0.50)

        payload = self._json("--runs")
        t = payload["telemetry"]
        self.assertEqual(t["landed_builders"], 0)
        self.assertIsNone(t["tokens_per_landing"])
        self.assertIsNone(t["roles"]["orchestrator"]["cache_read"])
        self.assertIsNone(t["roles"]["orchestrator"]["remaining"])
        self.assertIsNone(t["roles"]["builder"]["cache_read"])
        self.assertIsNone(t["roles"]["builder"]["remaining"])
        self.assertIsNone(t["roles"]["builder"]["measured_cost_usd"])
        self.assertIsNone(t["roles"]["builder"]["per_landed_builder"]["total"])
        self.assertIsNone(payload["runs"][0]["cache_read_tokens"])
        self.assertIsNone(payload["runs"][0]["remaining_tokens"])
        self.assertIsNone(payload["runs"][0]["measured_cost_usd"])

        code, out, err = self._run_cli()
        self.assertEqual(code, 0, err)
        self.assertIn("cache_read=unknown", out)
        self.assertIn("remaining=unknown", out)
        self.assertIn("landed_builders=0", out)

    def test_per_run_text_shows_cache_read_and_remaining_and_unmeasured_runs_stay_unknown(self):
        self._log("w-1", tokens={"input": 100, "output": 50, "cache_read": 400, "cache_write": 0, "total": 550})
        self._log("w-2", tokens={"input": 100, "output": 50})
        code, out, err = self._run_cli("--runs")
        self.assertEqual(code, 0, err)
        w1 = next(line for line in out.splitlines() if line.strip().startswith("w-1 "))
        w2 = next(line for line in out.splitlines() if line.strip().startswith("w-2 "))
        self.assertIn("tok=550 cache_read=400 remaining=150", w1)
        self.assertIn("tok=150 cache_read=unknown remaining=unknown", w2)

    def test_unmeasured_landed_builder_keeps_role_breakdown_and_ratios_unknown(self):
        self._log("w-1", tokens={})
        payload = self._json("--runs")
        t = payload["telemetry"]
        self.assertEqual(t["landed_builders"], 1)
        self.assertEqual(t["roles"]["builder"]["unmeasured_runs"], 1)
        self.assertIsNone(t["roles"]["builder"]["cache_read"])
        self.assertIsNone(t["roles"]["builder"]["remaining"])
        self.assertIsNone(t["roles"]["builder"]["per_landed_builder"]["total"])
        self.assertIsNone(t["totals"]["per_landed_builder"]["total"])
        self.assertIsNone(payload["runs"][0]["tokens"])

        code, out, err = self._run_cli()
        self.assertEqual(code, 0, err)
        builder = next(line for line in out.splitlines() if line.strip().startswith("builder "))
        self.assertIn("cache_read=unknown", builder)
        self.assertIn("per_landed=unknown", builder)
        self.assertIn("unmeasured_runs=1", builder)

    def test_stats_exposes_orchestrator_activities_in_json_and_text(self):
        self.transcript.write_text("\n".join([
            json.dumps({
                "type": "assistant", "sessionId": "s-labels", "timestamp": "2026-12-01T10:00:00Z",
                "message": {"id": "m1", "usage": {"input_tokens": 50, "output_tokens": 50, "cache_read_input_tokens": 100},
                            "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "aa run AP-1"}}]},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "s-labels", "timestamp": "2026-12-01T10:01:00Z",
                "message": {"id": "m2", "usage": {"input_tokens": 20, "output_tokens": 10, "cache_read_input_tokens": 70},
                            "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "aa wait r1"}}]},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "s-labels", "timestamp": "2026-12-01T10:02:00Z",
                "message": {"id": "m3", "usage": {"input_tokens": 30, "output_tokens": 20, "cache_read_input_tokens": 50},
                            "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "git diff"}}]},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "s-labels", "timestamp": "2026-12-01T10:03:00Z",
                "message": {"id": "m4", "usage": {"input_tokens": 40, "output_tokens": 10, "cache_read_input_tokens": 150},
                            "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]},
            }),
            json.dumps({
                "type": "assistant", "sessionId": "s-labels", "timestamp": "2026-12-01T10:04:00Z",
                "message": {"id": "m5", "usage": {"input_tokens": 15, "output_tokens": 5, "cache_read_input_tokens": 30},
                            "content": []},
            }),
        ]) + "\n", encoding="utf-8")
        self._log("w-1", outcome="landed")

        payload = self._json()
        acts = payload["telemetry"]["orchestrator_activities"]
        self.assertEqual(set(acts.keys()), {"shaping_repair", "dispatch", "wait_poll", "gate_verify", "other", "unattributed"})
        self.assertEqual(acts["dispatch"]["total"], 200)
        self.assertEqual(acts["wait_poll"]["total"], 100)
        self.assertEqual(acts["gate_verify"]["total"], 100)
        self.assertEqual(acts["shaping_repair"]["total"], 200)
        self.assertEqual(acts["other"]["total"], 50)
        self.assertEqual(acts["unattributed"], {"turns": 0, "total": 0, "cache_read": 0, "remaining": 0, "per_landed_builder": 0.0})
        self.assertEqual(sum(b["total"] for b in acts.values()), payload["telemetry"]["roles"]["orchestrator"]["total"])

        code, out, err = self._run_cli()
        self.assertEqual(code, 0, err)
        self.assertIn("orchestrator activities:", out)
        self.assertNotIn("unattributed=", out)
        for name in ("shaping_repair", "dispatch", "wait_poll", "gate_verify", "other"):
            self.assertIn(name, out)

    def test_per_run_window_share_and_unpriced_in_json_and_text(self):
        self._log("r-1", model="sonnet",
                  window_share={"5h": 0.012, "weekly": None, "overlap": 0, "diagnostic": True})
        self._log("r-2", model="gemini-4-carbon",
                  window_share={"5h": 0.025, "weekly": 0.005, "overlap": 1, "diagnostic": True})
        self._log("r-3", model="gemini-4-carbon", cost_usd=0.18,
                  window_share={"5h": None, "overlap": 0, "diagnostic": True})
        self._log("r-4", model="no-such-model")

        payload = self._json("--runs")
        by_id = {r["run_id"]: r for r in payload["runs"]}
        self.assertEqual(by_id["r-1"]["window_share"], {"5h": 0.012})
        self.assertFalse(by_id["r-1"]["unpriced"])
        self.assertEqual(by_id["r-2"]["window_share"], {"5h": 0.025, "weekly": 0.005})
        self.assertTrue(by_id["r-2"]["unpriced"])
        self.assertIsNone(by_id["r-3"]["window_share"])
        self.assertFalse(by_id["r-3"]["unpriced"])
        self.assertIsNone(by_id["r-4"]["window_share"])
        self.assertTrue(by_id["r-4"]["unpriced"])

        code, out, err = self._run_cli("--runs")
        self.assertEqual(code, 0, err)
        lines = {line.strip().split()[0]: line for line in out.splitlines() if line.strip()}
        self.assertIn("share=5h:1.2%", lines["r-1"])
        self.assertNotIn("unpriced", lines["r-1"])
        self.assertIn("share=5h:2.5%,weekly:0.5%", lines["r-2"])
        self.assertIn("unpriced", lines["r-2"])
        self.assertIn("share=-", lines["r-3"])
        self.assertNotIn("unpriced", lines["r-3"])
        self.assertIn("share=-", lines["r-4"])
        self.assertIn("unpriced", lines["r-4"])
