"""AP-1038: rework retries explain the prior model, inherit a non-model pin (OD-1 A),
and flag picks on the driver's account (OD-3 A)."""
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state
from tests.helpers import HermeticTestCase, copy_repo

FAKE_EXEC = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"
_CFG = '[project]\ntrunk = "trunk"\ngate = "true"\n[accounts]\nenabled = ["claude"]\n'


class RetryRoutingTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / ".agent-pipeline.toml").write_text(_CFG)
        wrapper = Path(self.state_home) / "fake-claude"
        wrapper.write_text("#!/bin/sh\nprintf 'work\\n' > work.txt\n"
                           f"FAKE_EXECUTOR=claude FAKE_MODE=noop exec {FAKE_EXEC}\n")
        wrapper.chmod(0o755)
        self.env = {"AP_EXECUTOR_CLAUDE": str(wrapper)}

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _run(self, item, *extra):
        with mock.patch.dict(os.environ, self.env):
            code, out, err = self._cli("run", "Do the task", "--item", item, *extra)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def _rework(self, item, cause):
        self.assertEqual(self._cli("wait", item, "--poll", "0.05")[0], 0)
        code, _, err = self._cli("record", item, "--outcome", "rework", "--cause", cause, "--json")
        self.assertEqual(code, 0, err)

    def test_model_cause_excludes_prior_and_explains(self):
        r1 = self._run("AP-M", "--model", "opus")
        self.assertEqual(r1["model"], "claude/opus")
        self.assertNotIn("prior", r1)
        self._rework("AP-M", "model")
        r2 = self._run("AP-M")
        self.assertEqual(r2["model"], "claude/sonnet")
        self.assertTrue(r2["route_reason"].startswith("excluded prior opus after model rework; "),
                        r2["route_reason"])
        self.assertEqual(r2["attempt"], 2)
        self.assertEqual(r2["prior"], {"run_id": r1["run_id"], "model": "claude/opus",
                                       "basis": "manual", "cause": "model"})

    def test_model_cause_without_alternative_says_reselected(self):
        (self.repo / ".agent-pipeline.toml").write_text(_CFG + '[roles]\nworkers = ["opus"]\n')
        r1 = self._run("AP-S", "--model", "opus")
        self._rework("AP-S", "model")
        r2 = self._run("AP-S")
        self.assertEqual(r2["model"], "claude/opus")
        self.assertEqual(r2["route_reason"], "prior opus after model rework; no alternative, reselected")
        self.assertEqual(r2["attempt"], 2)
        self.assertEqual(r2["prior"], {"run_id": r1["run_id"], "model": "claude/opus",
                                       "basis": "manual", "cause": "model"})

    def test_non_model_rework_inherits_pin(self):
        r1 = self._run("AP-I", "--model", "opus", "--effort", "high")
        self._rework("AP-I", "package_scope")
        r2 = self._run("AP-I")
        self.assertEqual(r2["model"], "claude/opus")
        self.assertEqual(r2["effort"], "high")
        self.assertEqual(r2["route_reason"], "kept prior pin opus after package_scope rework")
        self.assertEqual(r2["prior"], {"run_id": r1["run_id"], "model": "claude/opus",
                                       "basis": "manual", "cause": "package_scope"})
        self.assertEqual(state.load_run(self.repo, r2["run_id"]).basis, "inherited")

    def test_inherited_pin_chain_two_non_model_reworks(self):
        self._run("AP-C", "--model", "opus")
        self._rework("AP-C", "package_scope")
        r2 = self._run("AP-C")
        self.assertEqual(r2["route_reason"], "kept prior pin opus after package_scope rework")
        self.assertEqual(state.load_run(self.repo, r2["run_id"]).basis, "inherited")
        self._rework("AP-C", "environment")
        r3 = self._run("AP-C")
        self.assertEqual(r3["model"], "claude/opus")
        self.assertEqual(r3["route_reason"], "kept prior pin opus after environment rework")
        self.assertEqual(r3["prior"]["basis"], "inherited")
        self.assertEqual(r3["prior"]["cause"], "environment")
        self.assertEqual(state.load_run(self.repo, r3["run_id"]).basis, "inherited")

    def test_explicit_effort_overrides_inherited_effort(self):
        self._run("AP-E", "--model", "opus", "--effort", "high")
        self._rework("AP-E", "package_scope")
        r2 = self._run("AP-E")
        self.assertEqual(r2["effort"], "high")
        self._rework("AP-E", "package_scope")
        r3 = self._run("AP-E", "--effort", "medium")
        self.assertEqual(r3["model"], "claude/opus")
        self.assertEqual(r3["effort"], "medium")
        self.assertEqual(r3["effort_source"], "explicit")
        self.assertEqual(r3["route_reason"], "kept prior pin opus after package_scope rework")

    def test_model_auto_releases_pin_and_routes(self):
        r1 = self._run("AP-A", "--model", "opus")
        self._rework("AP-A", "package_scope")
        r2 = self._run("AP-A", "--model", "auto")
        self.assertEqual(r2["model"], "claude/sonnet")
        self.assertTrue(r2["route_reason"].startswith("prior pin opus released by --model auto; "),
                        r2["route_reason"])
        self.assertEqual(r2["prior"]["run_id"], r1["run_id"])
        self.assertEqual(r2["prior"]["cause"], "package_scope")

    def test_routed_prior_after_non_model_cause_routes_again(self):
        r1 = self._run("AP-R")
        prior_basis = state.load_run(self.repo, r1["run_id"]).basis
        self.assertIn(prior_basis, ("recommended", "explore"))
        self._rework("AP-R", "package_scope")
        r2 = self._run("AP-R")
        self.assertTrue(r2["route_reason"].startswith("prior sonnet was routed; "), r2["route_reason"])
        self.assertEqual(r2["prior"]["basis"], prior_basis)
        self.assertEqual(r2["prior"]["cause"], "package_scope")

    def test_run_shares_orchestrator_quota_in_route_reason(self):
        (self.repo / ".agent-pipeline.toml").write_text(_CFG + '[roles]\norchestrator = "claude"\n')
        r1 = self._run("AP-D")
        self.assertEqual(r1["model"], "claude/sonnet")
        self.assertIn("shares the orchestrator's quota", r1["route_reason"])

    def test_doctor_notes_orchestrator_in_worker_pool_only(self):
        note = ("orchestrator account claude also builds until reserve_at; "
                "list [roles] workers to keep builds off it")
        base = ('[project]\ntrunk = "trunk"\ngate = "true"\n'
                '[accounts]\nenabled = ["claude", "codex"]\n[roles]\norchestrator = "claude"\n')
        (self.repo / ".agent-pipeline.toml").write_text(base)
        code, out, err = self._cli("doctor", "--quick", "--json")
        self.assertEqual(code, 0, err)
        infos = [f["text"] for f in json.loads(out)["findings"] if f["state"] == "info"]
        self.assertIn(note, infos)
        (self.repo / ".agent-pipeline.toml").write_text(base + 'workers = ["codex"]\n')
        code, out, err = self._cli("doctor", "--quick", "--json")
        self.assertEqual(code, 0, err)
        self.assertNotIn(note, [f["text"] for f in json.loads(out)["findings"]])
