"""Tests for review-only runs: an item id ending in `-review` never counts as a trial."""
import contextlib
import io
import json
import os
import tempfile
import time
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, quota, state, telemetry
from agent_pipeline.config import load_config
from agent_pipeline.scoring.log import append_run, ledger_runs, read_log, record_outcome
from agent_pipeline.selection import route
from agent_pipeline.selection.catalogue import load_catalogue
from tests.helpers import HermeticTestCase, copy_repo, git


class ReviewRunTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name), name="repo")
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\n[accounts]\nenabled = ["claude"]\n'
        )
        # A timestamp-less Claude transcript keeps telemetry host discovery hermetic
        # and leaves the runs.jsonl window unbounded (no session start to clip against).
        self.transcript = self.repo / "orch.jsonl"
        self.transcript.write_text(json.dumps({"type": "system", "sessionId": "t-review"}) + "\n",
                                   encoding="utf-8")

    def _log(self, rid, *, model="sonnet", item=None, cls="medium", outcome="landed",
             tokens=None, **extra):
        append_run(self.repo, {
            "run_id": rid, "item_id": rid if item is None else item, "executor": "claude",
            "model": model, "effort": "medium", "cls": cls, "task_class": cls,
            "outcome": outcome, "wall_s": 10.0, "attempt": 1,
            "tokens": {"input": 1000, "output": 500} if tokens is None else tokens,
            **extra,
        })

    def _summarize(self):
        with mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(self.transcript)}):
            return telemetry.summarize(self.repo)

    def _run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.dict(os.environ, {"AP_TRANSCRIPT": str(self.transcript)}):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _model_row(self, cfg, model, cls="medium"):
        rows = route.model_stats(self.repo, cfg)["by_class"].get(cls, [])
        return next((r for r in rows if r["model"] == model), None)

    def test_review_run_rule_lives_in_one_helper(self):
        self.assertTrue(telemetry.is_review_item("BR-152-review"))
        self.assertTrue(telemetry.is_review_item("br-152-REVIEW"))
        self.assertTrue(telemetry.is_review_item(" BR-152-Review "))
        self.assertFalse(telemetry.is_review_item("BR-152"))
        self.assertFalse(telemetry.is_review_item("BR-152-reviews"))
        self.assertFalse(telemetry.is_review_item("review"))
        self.assertFalse(telemetry.is_review_item(""))
        self.assertFalse(telemetry.is_review_item(None))
        # Routing uses the very same helper object, not a second copy of the rule.
        self.assertIs(route.is_review_item, telemetry.is_review_item)

    def test_review_run_does_not_count_as_trial_or_change_model_record(self):
        cfg = load_config(self.repo)
        for i in range(route.MIN_TRIALS):
            self._log(f"s-{i}", outcome="landed")
        row_before = self._model_row(cfg, "sonnet")
        rec_before = route.recommend(self.repo, cfg, task_class="medium")

        # A review-only dispatch burns huge tokens and is recorded abandoned.
        self._log("rv-1", item="BR-152-review", outcome=None,
                  tokens={"input": 50_000_000, "output": 5_000_000})
        record_outcome(self.repo, "rv-1", "abandoned")

        self.assertEqual(self._model_row(cfg, "sonnet"), row_before)
        rec_after = route.recommend(self.repo, cfg, task_class="medium")
        self.assertEqual((rec_after.model, rec_after.effort, rec_after.reason),
                         (rec_before.model, rec_before.effort, rec_before.reason))
        cand = next(c for c in rec_after.candidates if c["model"] == "sonnet")
        self.assertEqual(cand["trials"], route.MIN_TRIALS)
        self.assertEqual(cand["landed"], route.MIN_TRIALS)

    def test_review_runs_never_demote_their_model(self):
        cfg = load_config(self.repo)
        for i in range(route.MIN_TRIALS):
            rid = f"h-rv-{i}"
            # Mixed case: the `-review` rule is case-insensitive.
            self._log(rid, model="haiku", item=f"BR-17{i}-ReViEw", outcome=None)
            record_outcome(self.repo, rid, "rework")

        self.assertIsNone(self._model_row(cfg, "haiku"))
        rec = route.recommend(self.repo, cfg, task_class="medium")
        cand = next(c for c in rec.candidates if c["model"] == "haiku")
        self.assertFalse(cand["demoted"])
        self.assertEqual(cand["trials"], 0)

    def test_plain_abandoned_run_still_counts_as_trial(self):
        cfg = load_config(self.repo)
        self._log("p-1", item="BR-200", outcome=None)
        record_outcome(self.repo, "p-1", "abandoned")

        row = self._model_row(cfg, "sonnet")
        self.assertEqual(row["trials"], 1)
        self.assertEqual(row["landed"], 0)
        self.assertAlmostEqual(row["first_pass_rate"], round(1 / 3, 4))

    def test_worker_tokens_exclude_review_run_tokens(self):
        self._log("w-1", item="BR-100", tokens={"input": 1000, "output": 500})
        self._log("rv-1", item="BR-152-review", outcome=None,
                  tokens={"input": 4000, "output": 1000})
        record_outcome(self.repo, "rv-1", "abandoned")

        self.assertEqual(self._summarize()["worker_tokens"], 1500)

    def test_stats_reports_review_tokens_and_marks_review_runs(self):
        self._log("w-1", item="BR-100", outcome="landed", tokens={"input": 1000, "output": 500})
        self._log("rv-1", item="BR-152-review", outcome=None,
                  tokens={"input": 4000, "output": 1000})
        record_outcome(self.repo, "rv-1", "abandoned")

        code, out, err = self._run_cli("stats", "--runs", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["telemetry"]["worker_tokens"], 1500)
        self.assertEqual(payload["telemetry"]["review_tokens"], 5000)
        row = next(r for r in payload["models"]["by_class"]["medium"] if r["model"] == "sonnet")
        self.assertEqual(row["trials"], 1)
        self.assertAlmostEqual(row["first_pass_rate"], round(2 / 3, 4))
        by_id = {r["run_id"]: r for r in payload["runs"]}
        self.assertTrue(by_id["rv-1"]["review"])
        self.assertFalse(by_id["w-1"]["review"])
        # The review run still appears in the overall totals: it happened and spent quota.
        self.assertEqual(payload["models"]["totals"],
                         {"runs": 2, "landed": 1, "rework": 0, "abandoned": 1})

        code_t, out_t, err_t = self._run_cli("stats", "--runs")
        self.assertEqual(code_t, 0, err_t)
        self.assertIn("worker_tokens=1,500", out_t)
        self.assertIn("review_tokens=5,000", out_t)
        self.assertIn("[review]", out_t)

    def test_review_run_usage_still_counts_toward_quota(self):
        rec = quota.append_own("claude", project=self.repo, run_id="rv-1", model="sonnet",
                               tokens={"input": 4000, "output": 1000}, requests=1)
        self.assertEqual((rec["requests"], rec["tokens"]["input"], rec["tokens"]["output"]),
                         (1, 4000, 1000))
        last = json.loads(quota.history_path().read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(last["kind"], "own")
        self.assertEqual(last["run_id"], "rv-1")

    def test_review_role_breakdown_separate_from_builder_and_windowed_to_session(self):
        sess_iso = "2026-12-01T10:00:00Z"
        sess_ts = telemetry._parse_ts(sess_iso)
        self.transcript.write_text(json.dumps({
            "type": "assistant", "sessionId": "t-review", "timestamp": sess_iso,
            "message": {"id": "m1", "usage": {"input_tokens": 50, "cache_read_input_tokens": 150}, "content": []},
        }) + "\n", encoding="utf-8")

        # Historical review BEFORE session start -> must NOT leak into session telemetry!
        self._log("rv-old", item="BR-001-review", outcome="abandoned", ts=sess_ts - 3600,
                  tokens={"input": 9000, "output": 1000, "cache_read": 5000, "total": 15000})
        # Current-session builder and review
        self._log("w-1", item="BR-100", outcome="landed", ts=sess_ts + 10,
                  tokens={"input": 400, "output": 100, "cache_read": 1500, "total": 2000})
        self._log("rv-1", item="BR-100-review", outcome=None, ts=sess_ts + 20,
                  tokens={"input": 200, "output": 100, "cache_read": 700, "total": 1000})
        record_outcome(self.repo, "rv-1", "abandoned", ts=sess_ts + 25)

        code, out, err = self._run_cli("stats", "--json")
        self.assertEqual(code, 0, err)
        t = json.loads(out)["telemetry"]
        self.assertEqual(t["landed_builders"], 1)
        self.assertEqual(t["worker_tokens"], 2000)
        self.assertEqual(t["review_tokens"], 1000)
        self.assertEqual(t["roles"]["builder"]["cache_read"], 1500)
        self.assertEqual(t["roles"]["builder"]["remaining"], 500)
        self.assertEqual(t["roles"]["review"]["cache_read"], 700)
        self.assertEqual(t["roles"]["review"]["remaining"], 300)
        self.assertEqual(t["totals"]["total"], 3200)
        self.assertEqual(t["totals"]["cache_read"], 2350)
        self.assertEqual(t["totals"]["remaining"], 850)

    def test_reviewer_tokens_count_as_review_in_stats_matching_the_ledger(self):
        # Builder w-1 lands; its review spend arrives as an untagged cost event with tokens
        # and as `reviewer_tokens` on the outcome. The ledger reads both as reviewer costs,
        # so `ap stats` must put them in the review role, never in builder/worker tokens.
        self._log("w-1", outcome=None, tokens={"input": 400, "output": 100, "cache_read": 1500, "total": 2000})
        append_run(self.repo, {"event": "cost", "run_id": "w-1",
                               "tokens": {"input": 300, "output": 200, "cache_read": 500, "total": 1000}})
        record_outcome(self.repo, "w-1", "landed",
                       reviewer_tokens={"input": 100, "output": 100, "cache_read": 300, "total": 500})
        self.assertEqual(len(ledger_runs(read_log(self.repo))["w-1"]["reviewer_costs"]), 2)

        code, out, err = self._run_cli("stats", "--json")
        self.assertEqual(code, 0, err)
        t = json.loads(out)["telemetry"]
        self.assertEqual(t["landed_builders"], 1)
        self.assertEqual(t["worker_tokens"], 2000)
        self.assertEqual(t["roles"]["builder"]["cache_read"], 1500)
        self.assertEqual(t["review_tokens"], 1500)
        self.assertEqual(t["roles"]["review"]["cache_read"], 800)
        self.assertEqual(t["roles"]["review"]["remaining"], 700)
        self.assertEqual(t["totals"]["total"], 3500)


FAKE = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"


class ReviewerRoleRunTests(HermeticTestCase):
    """`ap run --role reviewer --of RUN` (AP-967), end to end with the fake executor."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name), name="repo")
        self.transcript = self.repo / "orch.jsonl"
        self.transcript.write_text(json.dumps({"type": "system", "sessionId": "t-role"}) + "\n", encoding="utf-8")
        env = {f"AP_EXECUTOR_{x}": str(FAKE) for x in ("QWEN", "CLAUDE", "CODEX", "AGY")}
        patch = mock.patch.dict(os.environ, {**env, "FAKE_MODE": "noop", "AP_TRANSCRIPT": str(self.transcript)})
        patch.start()
        self.addCleanup(patch.stop)

    def _cfg(self, extra=""):
        (self.repo / ".agent-pipeline.toml").write_text('[project]\ntrunk = "trunk"\ngate = "true"\n' + extra)
        return load_config(self.repo)

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _dispatch(self, fake_exec, *argv):
        with mock.patch.dict(os.environ, {"FAKE_EXECUTOR": fake_exec}):
            code, out, err = self._cli("run", "Review or build the thing", *argv)
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            code, wout, err = self._cli("wait", payload["run_id"], "--poll", "0.05")
            self.assertEqual(code, 0, err)
        return payload, json.loads(wout)

    def _builder(self, *argv):
        return self._dispatch("claude", "--model", "sonnet", "--item", "X-1", *argv)

    def _branches(self):
        return set(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/heads/task").split())

    def _worktrees(self):
        return sorted(self.worktree_root.rglob("*")) if self.worktree_root.exists() else []

    def _assert_refused(self, argv, needle):
        runs, branches, wts = {r.run_id for r in state.list_runs(self.repo)}, self._branches(), self._worktrees()
        code, out, err = self._cli("run", "Review", *argv)
        self.assertEqual(code, 2, err)
        self.assertEqual(out, "")
        self.assertIn(needle, err)
        self.assertEqual({r.run_id for r in state.list_runs(self.repo)}, runs)
        self.assertEqual(self._branches(), branches)
        self.assertEqual(self._worktrees(), wts)

    # bullet 2
    def test_worker_without_roles_table_picks_what_the_router_picks_today(self):
        cfg = self._cfg()
        want = route.recommend(self.repo, cfg, task_class="medium", prompt_tokens=6).model
        exe = load_catalogue()[want].executor
        run, done = self._dispatch(exe, "--item", "W-1")
        self.assertEqual(run["model"].split("/", 1)[1], load_catalogue()[want].model_id)
        for key in ("role", "reviews", "independent"):
            self.assertNotIn(key, run)
            self.assertNotIn(key, done)
        self.assertEqual(state.load_run(self.repo, run["run_id"]).role, "worker")

    def test_worker_pick_is_limited_to_workers_pool_and_model_pin_is_honoured(self):
        self._cfg('[roles]\nworkers = ["claude"]\n')
        run, _ = self._dispatch("claude", "--item", "W-2")
        self.assertTrue(run["model"].startswith("claude/"), run)
        run, _ = self._dispatch("qwen", "--item", "W-3", "--model", "qwen4-max")
        self.assertEqual(run["model"], "qwen/qwen4-max")

    # bullets 3, 4, 5
    def test_claude_builder_is_reviewed_by_another_provider(self):
        self._cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["claude", "codex"]\n')
        b_run, b_done = self._builder()
        builder = state.load_run(self.repo, b_run["run_id"])
        self.assertEqual(builder.account, "claude")
        branch_sha = git(self.repo, "rev-parse", builder.branch)

        r_run, r_done = self._dispatch("codex", "--role", "reviewer", "--of", builder.run_id)
        self.assertTrue(r_run["model"].startswith("codex/"), r_run)
        for payload in (r_run, r_done):
            self.assertEqual((payload["role"], payload["reviews"], payload["independent"]),
                             ("reviewer", builder.run_id, True))
        self.assertEqual(r_run["base"], builder.branch)
        rec = state.load_run(self.repo, r_run["run_id"])
        self.assertEqual((rec.item_id, rec.role, rec.reviews, rec.independent, rec.account),
                         ("X-1-review", "reviewer", builder.run_id, True, "codex"))
        self.assertEqual(rec.base_sha, branch_sha)
        self.assertEqual(r_done["item_id"], "X-1-review")

        events = read_log(self.repo)
        mine = [e for e in events if e.get("run_id") == rec.run_id]
        self.assertTrue(mine)
        for e in mine:
            self.assertEqual((e["role"], e["reviews"], e["independent"]), ("reviewer", builder.run_id, True), e)
        theirs = [e for e in events if e.get("run_id") == builder.run_id]
        self.assertTrue(theirs)
        for e in theirs:
            self.assertEqual(e["role"], "worker", e)
            self.assertNotIn("reviews", e)
            self.assertNotIn("independent", e)
        for key in ("role", "reviews", "independent"):
            self.assertNotIn(key, b_run)
            self.assertNotIn(key, b_done)

    def test_of_accepts_item_id_and_given_item_gets_review_suffix_once(self):
        self._cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["codex"]\n')
        b_run, _ = self._builder()
        r1, _ = self._dispatch("codex", "--role", "reviewer", "--of", "X-1", "--item", "Y-2")
        self.assertEqual(state.load_run(self.repo, r1["run_id"]).item_id, "Y-2-review")
        self.assertEqual(state.load_run(self.repo, r1["run_id"]).reviews, b_run["run_id"])
        r2, _ = self._dispatch("codex", "--role", "reviewer", "--of", b_run["run_id"], "--item", "Y-3-review")
        self.assertEqual(state.load_run(self.repo, r2["run_id"]).item_id, "Y-3-review")

    def test_explicit_base_overrides_builder_branch(self):
        self._cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["codex"]\n')
        b_run, _ = self._builder()
        r_run, _ = self._dispatch("codex", "--role", "reviewer", "--of", b_run["run_id"], "--base", "trunk")
        self.assertEqual(r_run["base"], "trunk")
        self.assertEqual(state.load_run(self.repo, r_run["run_id"]).base_sha, git(self.repo, "rev-parse", "trunk"))

    # bullet 6
    def test_pinned_same_account_review_records_not_independent(self):
        self._cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["codex"]\n')
        b_run, _ = self._builder()
        r_run, r_done = self._dispatch("claude", "--role", "reviewer", "--of", b_run["run_id"], "--model", "haiku")
        self.assertEqual(r_run["model"], "claude/haiku")
        self.assertIs(r_run["independent"], False)
        self.assertIs(r_done["independent"], False)
        rec = state.load_run(self.repo, r_run["run_id"])
        self.assertEqual((rec.role, rec.independent), ("reviewer", False))
        for e in read_log(self.repo):
            if e.get("run_id") == rec.run_id:
                self.assertIs(e["independent"], False)

    # bullet 3: refusals before any worktree
    def test_no_eligible_reviewer_exits_2_and_creates_nothing(self):
        self._cfg('[roles]\nreviewers = ["claude"]\n')
        b_run, _ = self._builder()
        self._assert_refused(["--role", "reviewer", "--of", b_run["run_id"]],
                             "no reviewer from a provider other than claude and a family other than anthropic")

    def test_of_is_required_and_must_resolve_to_one_finished_run_with_a_branch(self):
        self._cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["codex"]\n')
        self._assert_refused(["--role", "reviewer"], "--of")
        self._assert_refused(["--role", "reviewer", "--of", "nope"], "nope")
        now = time.time()
        for rid in ("live-a", "live-b"):
            state.save_run(self.repo, state.RunRecord(run_id=rid, item_id="L-1", account="claude", model="sonnet",
                                                      branch=f"task/{rid}", state="running", started=now))
        self._assert_refused(["--role", "reviewer", "--of", "L-1"], "multiple live runs")
        self._assert_refused(["--role", "reviewer", "--of", "live-a"], "live-a")
        state.save_run(self.repo, state.RunRecord(run_id="gone", item_id="G-1", account="claude", model="sonnet",
                                                  branch="task/gone", state="exited", started=now))
        self._assert_refused(["--role", "reviewer", "--of", "gone"], "snapshot branch")

    # bullet 3: no rework inheritance
    def test_reviewer_ignores_rework_inheritance(self):
        self._cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["codex"]\n')
        b_run, _ = self._builder()
        first, _ = self._dispatch("codex", "--role", "reviewer", "--of", b_run["run_id"])
        code, _, err = self._cli("record", first["run_id"], "--outcome", "rework", "--cause", "other",
                                 "--notes", "PRIOR-NOTES")
        self.assertEqual(code, 0, err)
        second, _ = self._dispatch("codex", "--role", "reviewer", "--of", b_run["run_id"])
        rec = state.load_run(self.repo, second["run_id"])
        self.assertEqual((rec.item_id, rec.attempt, rec.prev_run), ("X-1-review", 1, None))
        self.assertEqual(second["attempt"], 1)
        self.assertNotIn("notes_inherited", second)
        self.assertNotIn("PRIOR-NOTES", Path(rec.brief_path).read_text())
        self.assertEqual(second["base"], state.load_run(self.repo, b_run["run_id"]).branch)

    # bullet 4: old records
    def test_old_record_without_role_loads_as_worker(self):
        path = state.runs_dir(self.repo) / "old-1.json"
        path.write_text(json.dumps({"run_id": "old-1", "item_id": "O-1", "state": "landed"}))
        rec = state.load_run(self.repo, "old-1")
        self.assertEqual((rec.role, rec.reviews, rec.independent), ("worker", None, None))
        self.assertEqual(state.run_event(rec, "x")["role"], "worker")

    # bullet 7
    def test_reviewer_run_cannot_land_but_can_be_abandoned(self):
        self._cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["codex"]\n')
        b_run, _ = self._builder()
        r_run, _ = self._dispatch("codex", "--role", "reviewer", "--of", b_run["run_id"])
        before = state.load_run(self.repo, r_run["run_id"])
        n_events = len(read_log(self.repo))
        code, out, err = self._cli("record", r_run["run_id"], "--outcome", "landed")
        self.assertEqual(code, 2)
        self.assertIn("reviewer runs cannot land", err)
        self.assertEqual(state.load_run(self.repo, r_run["run_id"]), before)
        self.assertEqual(len(read_log(self.repo)), n_events)
        code, _, err = self._cli("record", r_run["run_id"], "--outcome", "abandoned")
        self.assertEqual(code, 0, err)
        last = read_log(self.repo)[-1]
        self.assertEqual((last["event"], last["role"]), ("abandoned", "reviewer"))
        # The builder still lands as before.
        code, _, err = self._cli("record", b_run["run_id"], "--outcome", "landed", "--force")
        self.assertEqual(code, 0, err)

    # bullet 8
    def test_reviewer_run_is_no_trial_and_counts_as_review_tokens(self):
        cfg = self._cfg('[accounts]\nenabled = ["claude", "codex"]\n[roles]\nreviewers = ["codex"]\n')
        b_run, b_done = self._builder()
        r_run, r_done = self._dispatch("codex", "--role", "reviewer", "--of", b_run["run_id"])
        self.assertEqual(self._cli("record", r_run["run_id"], "--outcome", "abandoned")[0], 0)
        self.assertEqual(self._cli("record", b_run["run_id"], "--outcome", "landed", "--force")[0], 0)
        r_model = r_run["model"].split("/", 1)[1]
        rows = route.model_stats(self.repo, cfg)["by_class"].get("medium", [])
        self.assertIsNone(next((r for r in rows if r["model"] == r_model), None))
        sonnet = next(r for r in rows if r["model"] == "sonnet")
        self.assertEqual(sonnet["trials"], 1)
        code, out, err = self._cli("stats", "--json")
        self.assertEqual(code, 0, err)
        t = json.loads(out)["telemetry"]
        self.assertGreater(r_done["tokens"]["total"], 0)
        self.assertEqual(t["review_tokens"], r_done["tokens"]["total"])
        self.assertEqual(t["worker_tokens"], b_done["tokens"]["total"])
