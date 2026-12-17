"""Hermetic CLI and ledger tests for learning from run outcomes."""
import contextlib
import hashlib
import io
import json
import os
import tempfile
import time
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state
from agent_pipeline.commands import build
from agent_pipeline.config import load_config
from agent_pipeline.scoring.log import append_run, read_log
from agent_pipeline.selection import route
from tests.helpers import HermeticTestCase, copy_repo


class _RepoCase(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))

    def _run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *args])
        return code, out.getvalue(), err.getvalue()


class LearningRecordsTests(_RepoCase):

    def test_rework_requires_cause_before_recording(self):
        rec = state.RunRecord(run_id="exited", state="exited", outcome="ok")
        state.save_run(self.repo, rec)

        code, out, err = self._run_cli("record", rec.run_id, "--outcome", "rework")

        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1)
        for word in ("--cause", "package", "model", "environment", "other"):
            self.assertIn(word, err)
        self.assertEqual(state.load_run(self.repo, rec.run_id), rec)
        self.assertEqual(read_log(self.repo), [])

        code, _, err = self._run_cli("record", rec.run_id, "--outcome", "rework", "--cause", "package")
        self.assertEqual(code, 0, err)
        event, = read_log(self.repo)
        self.assertEqual((event["event"], event["cause"]), ("rework", "package"))

    def test_prompt_fingerprint_uses_original_file_bytes(self):
        prompt = self.repo / "prompt.md"
        original = "  Add café support.\r\nCover empty input.\r\n\r\n".encode()
        prompt.write_bytes(original)
        fake = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(fake), "FAKE_EXECUTOR": "qwen",
                                          "FAKE_MODE": "noop"}):
            code, out, err = self._run_cli("run", "--prompt", str(prompt), "--model", "qwen4-max",
                                            "--notes", "Fix the missing case.")
            self.assertEqual(code, 0, err)
            run_id = json.loads(out)["run_id"]
            code, _, err = self._run_cli("wait", run_id, "--poll", "0.05")
            self.assertEqual(code, 0, err)

        expected = hashlib.sha256(original).hexdigest()[:12]
        start, = [ev for ev in read_log(self.repo) if ev["event"] == "start" and ev["run_id"] == run_id]
        self.assertEqual(start.get("prompt_sha"), expected)
        rec = state.load_run(self.repo, run_id)
        self.assertEqual(rec.prompt_sha, expected)
        self.assertEqual(Path(rec.brief_path).read_text(),
                         "## Rework Notes\nFix the missing case.\n\n---\n\nAdd café support.\nCover empty input.")
        state.append_log(self.repo, {"event": "start", "ts": time.time(), "run_id": "in-flight",
                                     "model": "haiku", "cls": "small", "prompt_sha": expected})
        code, out, err = self._run_cli("stats", "--runs", "--json")
        self.assertEqual(code, 0, err)
        rows = {row["run_id"]: row for row in json.loads(out)["runs"]}
        self.assertEqual(rows[run_id]["prompt_sha"], expected)
        self.assertEqual(rows["in-flight"]["prompt_sha"], expected)

    def test_routing_records_each_demotion_once_with_recent_evidence(self):
        cfg = load_config(self.repo)
        effort = route.load_catalogue()["haiku"].default_effort

        def trial(run_id, model="haiku", outcome="rework", **details):
            append_run(self.repo, {"run_id": run_id, "model": model, "effort": effort,
                                   "cls": "small", "outcome": outcome, **details})

        def demotions():
            return [ev for ev in read_log(self.repo) if ev["event"] == "demoted"]

        trial("old", ts=time.time() - (route.DEMOTION_MAX_AGE_DAYS + 1) * 86400)
        for i in range(route.MIN_TRIALS):
            trial(f"fail-{i}", no_diff=i == 0)
        with mock.patch.object(route.QuotaBook, "refresh_usage"):
            self.assertEqual(demotions(), [])
            rec = route.recommend(self.repo, cfg, task_class="small")
            self.assertTrue(next(c for c in rec.candidates if c["model"] == "haiku")["demoted"])
            trial("still-failing")
            route.recommend(self.repo, cfg, task_class="small")
            self.assertEqual(len(demotions()), 1)
            event, = demotions()
            self.assertEqual((event["model"], event["cls"], event["effort"]), ("haiku", "small", effort))
            self.assertEqual((event["trials"], event["first_pass"], event["no_diff"]), (route.MIN_TRIALS, 0, 1))
            self.assertEqual(event["threshold"], 0.5)
            for i in range(route.DEMOTION_COOLDOWN_RUNS):
                trial(f"other-{i}", model="sonnet", outcome="landed")
            rec = route.recommend(self.repo, cfg, task_class="small")
            self.assertIn("retesting demoted model", rec.reason)
            self.assertEqual(len(demotions()), 1)
            trial("failed-retest")
            route.recommend(self.repo, cfg, task_class="small")
            self.assertEqual(len(demotions()), 2)

    def test_prompt_file_uses_original_text_reader(self):
        prompt = self.repo / "prompt.md"
        prompt.write_bytes(b"raw bytes")
        with mock.patch.object(Path, "read_text", return_value="  worker text  ") as read_text:
            text, fingerprint, err = build._read_text(str(prompt), from_file_flag=True, fingerprint=True)
        self.assertEqual((text, err), ("worker text", None))
        self.assertEqual(fingerprint, hashlib.sha256(b"raw bytes").hexdigest()[:12])
        read_text.assert_called_once_with(encoding="utf-8")

    def test_demotion_logging_failure_does_not_change_recommendation(self):
        cfg = load_config(self.repo)
        effort = route.load_catalogue()["haiku"].default_effort
        for i in range(route.MIN_TRIALS):
            append_run(self.repo, {"run_id": f"fail-{i}", "model": "haiku", "effort": effort,
                                   "cls": "small", "outcome": "rework"})
        with mock.patch.object(route.QuotaBook, "refresh_usage"):
            with mock.patch.object(route, "_record_demotions"):
                expected = route.recommend(self.repo, cfg, task_class="small")
            with mock.patch.object(state, "append_log", side_effect=OSError("read-only")):
                actual = route.recommend(self.repo, cfg, task_class="small")
        self.assertEqual(actual, expected)

    def test_demotion_transitions_are_recorded_once_per_state(self):
        cfg = load_config(self.repo)
        effort = route.load_catalogue()["haiku"].default_effort
        for i in range(route.MIN_TRIALS):
            append_run(self.repo, {"run_id": f"fail-{i}", "model": "haiku", "effort": effort,
                                   "cls": "small", "outcome": "rework"})
        with mock.patch.object(route.QuotaBook, "refresh_usage"):
            for _ in range(3):
                route.recommend(self.repo, cfg, task_class="small")
            for i in range(route.DEMOTION_COOLDOWN_RUNS):
                append_run(self.repo, {"run_id": f"other-{i}", "model": "sonnet", "effort": effort,
                                       "cls": "small", "outcome": "landed"})
            for _ in range(3):
                route.recommend(self.repo, cfg, task_class="small")
        events = [ev["event"] for ev in read_log(self.repo)
                  if ev["event"] in ("demoted", "demotion_cleared") and ev["model"] == "haiku"]
        self.assertEqual(events, ["demoted", "demotion_cleared"])

    def test_demotion_events_distinguish_model_efforts(self):
        cfg = load_config(self.repo)
        model = route.load_catalogue()["haiku"]
        catalogue = {"first": model._replace(default_effort="low"),
                     "second": model._replace(default_effort="high")}
        for effort in ("low", "high"):
            for i in range(route.MIN_TRIALS):
                append_run(self.repo, {"run_id": f"{effort}-{i}", "model": "haiku", "effort": effort,
                                       "cls": "small", "outcome": "rework"})
        with mock.patch.object(route, "load_catalogue", return_value=catalogue), \
             mock.patch.object(route.QuotaBook, "refresh_usage"):
            for _ in range(3):
                route.recommend(self.repo, cfg, task_class="small")
        events = [ev for ev in read_log(self.repo) if ev["event"] == "demoted"]
        self.assertCountEqual([(ev["model"], ev["effort"]) for ev in events],
                              [("haiku", "low"), ("haiku", "high")])

    def test_stats_breaks_down_rework_by_cause_including_legacy_runs(self):
        for i, cause in enumerate(("package", "model", None, "package")):
            append_run(self.repo, {"run_id": str(i), "model": "haiku", "outcome": "rework", "cause": cause})
        append_run(self.repo, {"run_id": "landed", "model": "haiku", "outcome": "landed", "cause": "other"})

        code, out, err = self._run_cli("stats", "--json")
        self.assertEqual(code, 0, err)
        models = json.loads(out)["models"]
        self.assertEqual(models["totals"]["rework"], 4)
        self.assertEqual(models["rework_by_cause"], {"package": 2, "model": 1, "unknown": 1})
        code, out, err = self._run_cli("stats")
        self.assertEqual(code, 0, err)
        self.assertIn("Rework by cause", out)
        for part in ("package=2", "model=1", "unknown=1"):
            self.assertIn(part, out)

    def test_stats_shows_first_pass_evidence_json_and_plain(self):
        for i, cause in enumerate(("package", "stale_premise", "model")):
            append_run(self.repo, {"run_id": f"f{i}", "item_id": f"AP-{i}", "model": "haiku", "cls": "medium",
                                   "outcome": "rework", "cause": cause})
        append_run(self.repo, {"run_id": "g", "item_id": "AP-9", "model": "haiku", "cls": "medium", "outcome": "landed"})
        code, out, err = self._run_cli("stats", "--json")
        self.assertEqual(code, 0, err)
        row, = [r for r in json.loads(out)["models"]["by_class"]["medium"] if r["model"] == "haiku"]
        self.assertEqual((row["first_pass"]["successes"], row["first_pass"]["trials"]), (1, 4))
        self.assertEqual((row["first_pass_excl_package"]["successes"], row["first_pass_excl_package"]["trials"]), (1, 2))
        self.assertIsNone(row["demotion"]["trigger"])
        self.assertFalse(row["demotion"]["demoted"])
        self.assertEqual(row["demotion"]["window_trials"], 2)
        self.assertEqual(row["first_pass_rate"], 0.5)
        code, out, err = self._run_cli("stats")
        self.assertEqual(code, 0, err)
        self.assertIn("first-pass 1/4 (1/2 excl. package) 95% ", out)
        self.assertNotIn("demoted by", out)

        append_run(self.repo, {"run_id": "another-failure", "model": "haiku", "cls": "medium",
                               "outcome": "rework", "cause": "model"})
        code, out, err = self._run_cli("stats")
        self.assertEqual(code, 0, err)
        self.assertIn("demoted by first_pass over 3 trials", out)


class RoutingExceptionTests(_RepoCase):
    FAKE = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"

    def _dispatch(self, *extra, model="qwen4-max"):
        env = {"AP_EXECUTOR_QWEN": str(self.FAKE), "FAKE_EXECUTOR": "qwen", "FAKE_MODE": "noop"}
        with mock.patch.dict(os.environ, env):
            code, out, err = self._run_cli("run", "do it", *(["--model", model] if model else []), *extra)
            if code == 0:
                self._run_cli("wait", json.loads(out)["run_id"], "--poll", "0.05")
        return code, out, err

    def _no_worktree(self):
        self.assertEqual(state.list_runs(self.repo), [])

    def test_lane_valid_values_are_stored(self):
        for lane in ("routine", "deep_technical", "skills_prompts", "provider_drift"):
            code, out, err = self._dispatch("--lane", lane)
            self.assertEqual(code, 0, err)
            self.assertEqual(state.load_run(self.repo, json.loads(out)["run_id"]).lane, lane)

    def test_lane_invalid_exits_2_before_worktree(self):
        for bad in ("owner_calls", "Routine", ""):
            code, out, err = self._dispatch("--lane", bad)
            self.assertEqual(code, 2)
            self.assertEqual(out, "")
            self.assertIn("--lane", err)
            self.assertIn("provider_drift", err)
        self._no_worktree()

    def test_reason_valid_and_invalid(self):
        code, out, err = self._dispatch("--reason", "cheap-fast_1")
        self.assertEqual(code, 0, err)
        self.assertEqual(state.load_run(self.repo, json.loads(out)["run_id"]).reason, "cheap-fast_1")
        for bad in ("Upper", "has space", "", "x" * 33):
            code, out, err = self._dispatch("--reason", bad)
            self.assertEqual(code, 2)
            self.assertIn("--reason", err)
            self.assertIn("a-z0-9_-", err)
        self.assertEqual(len(state.list_runs(self.repo)), 1)

    def test_round_trip_and_old_record(self):
        rec = state.RunRecord(run_id="rt", lane="routine", reason="why")
        state.save_run(self.repo, rec)
        self.assertEqual(state.load_run(self.repo, "rt"), rec)
        path = state._run_path(self.repo, "rt")
        data = json.loads(path.read_text())
        self.assertEqual((data["lane"], data["reason"]), ("routine", "why"))
        del data["lane"], data["reason"]
        path.write_text(json.dumps(data))
        old = state.load_run(self.repo, "rt")
        self.assertEqual((old.lane, old.reason), (None, None))

    def test_reason_without_model_and_review_item_accepted(self):
        with mock.patch.object(build, "_resolve_model", return_value=("qwen", "qwen4-max", "qwen", "medium", False, "recommended", None)):
            with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(self.FAKE), "FAKE_EXECUTOR": "qwen", "FAKE_MODE": "noop"}):
                code, out, err = self._run_cli("run", "x", "--reason", "why", "--item", "AP-1-review", "--lane", "routine")
                self.assertEqual(code, 0, err)
                rec = state.load_run(self.repo, json.loads(out)["run_id"])
                self.assertEqual((rec.reason, rec.lane, rec.item_id), ("why", "routine", "AP-1-review"))
                self._run_cli("wait", rec.run_id, "--poll", "0.05")

    def test_stats_groups_by_lane_and_override(self):
        old = state.RunRecord(run_id="old", model="haiku", cls="small", effort="medium")
        state.save_run(self.repo, old)
        specs = [("a", "routine", "manual", "landed"), ("b", "routine", "recommended", "rework"),
                 ("c", None, "manual", "rework"), ("d", "provider_drift", "explore", "landed")]
        for rid, lane, basis, outcome in specs:
            append_run(self.repo, {"run_id": rid, "model": "haiku", "effort": "medium", "cls": "small",
                                   "outcome": outcome, "basis": basis, **({"lane": lane} if lane else {})})
        append_run(self.repo, {"run_id": "old", "model": "haiku", "effort": "medium", "cls": "small", "outcome": "landed"})
        code, out, err = self._run_cli("stats", "--json")
        self.assertEqual(code, 0, err)
        row, = [r for r in json.loads(out)["models"]["by_class"]["small"] if r["model"] == "haiku"]
        self.assertEqual(row["by_lane"], {"routine": {"runs": 2, "landed": 1}, "none": {"runs": 2, "landed": 1},
                                          "provider_drift": {"runs": 1, "landed": 1}})
        self.assertEqual(row["overrides"], {"manual": {"runs": 2, "landed": 1}, "router": {"runs": 3, "landed": 2}})
        code, out, err = self._run_cli("stats")
        self.assertEqual(code, 0, err)
        self.assertIn("routine 2/1", out)
        self.assertIn("manual 2/1", out)

    def test_explicit_model_failure_unchanged_by_flags(self):
        plain = self._dispatch(model="no-such-model")
        flagged = self._dispatch("--lane", "routine", "--reason", "why", model="no-such-model")
        self.assertEqual(plain[0], 2)
        self.assertEqual(plain, flagged)
        self._no_worktree()
