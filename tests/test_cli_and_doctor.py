"""End-to-end tests for the 7-verb CLI (`ap`) and `ap doctor --quick --json`."""
import contextlib
import io
import json
import os
import tempfile
import time
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, executors, state
from tests.helpers import HermeticTestCase, copy_repo

_REAL_PROGRAM_INSTALLED = executors.program_installed
FAKE_EXEC = Path(__file__).resolve().parent / "fakes" / "fake_executor.py"


class CliAndDoctorTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        from agent_pipeline.commands import doctor as doctor_mod
        patcher = mock.patch.object(doctor_mod, "_in_container", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name), name="messy-repo")

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _doctor_without(self, missing):
        with mock.patch.object(executors, "program_installed", side_effect=lambda name: name not in missing), \
                mock.patch.dict(os.environ, {"HOME": str(self.repo)}):
            code, out, err = self._run_cli("doctor", "--quick", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_quick_doctor_real_program_installed_detects_missing_binaries_on_bare_path(self):
        import shutil
        bindir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bindir, True)
        (bindir / "git").symlink_to(shutil.which("git"))  # doctor needs git; no provider CLIs on PATH
        with mock.patch.object(executors, "program_installed", _REAL_PROGRAM_INSTALLED), \
                mock.patch.dict(os.environ, {"PATH": str(bindir), "HOME": str(self.repo)}):
            code, out, err = self._run_cli("doctor", "--quick", "--json")
        doc = json.loads(out)
        rows = {p["executor"]: p for p in doc["providers"]}
        self.assertFalse(doc["ok"])
        self.assertEqual((rows["qwen"]["installed"], rows["qwen"]["ok"]), (False, False))
        self.assertEqual((rows["codex"]["installed"], rows["codex"]["enabled"], rows["codex"]["ok"]), (False, False, True))

    def test_quick_doctor_fails_when_enabled_executor_binary_missing(self):
        doc = self._doctor_without({"qwen"})
        rows = {p["executor"]: p for p in doc["providers"]}
        self.assertTrue({"claude", "codex", "agy", "qwen"} <= set(rows))
        for row in rows.values():
            self.assertTrue({"enabled", "installed", "executor", "status", "action", "ok"} <= set(row))
        self.assertEqual((rows["qwen"]["enabled"], rows["qwen"]["installed"], rows["qwen"]["ok"]), (True, False, False))
        self.assertFalse(doc["ok"])
        self.assertTrue(any("qwen" in p for p in doc["problems"]))

    def test_quick_doctor_codex_enabled_missing_is_problem_and_disabled_is_not(self):
        cfg = self.repo / ".agent-pipeline.toml"
        base = cfg.read_text()
        cfg.write_text(base + '\n[accounts]\nenabled = ["qwen", "codex"]\n')
        doc = self._doctor_without({"codex"})
        row = next(p for p in doc["providers"] if p["executor"] == "codex")
        self.assertEqual((row["enabled"], row["installed"], row["ok"]), (True, False, False))
        self.assertFalse(doc["ok"])
        self.assertTrue(any("codex" in p for p in doc["problems"]))
        cfg.write_text(base + '\n[accounts]\nenabled = ["qwen"]\n')
        doc2 = self._doctor_without({"codex"})
        row2 = next(p for p in doc2["providers"] if p["executor"] == "codex")
        self.assertEqual((row2["enabled"], row2["installed"]), (False, False))
        self.assertFalse(any("codex" in p for p in doc2["problems"]))

    def test_quick_doctor_unconfigured_missing_binaries_do_not_fail(self):
        (self.repo / ".agent-pipeline.toml").unlink()
        doc = self._doctor_without({"qwen", "agy", "claude", "codex"})
        self.assertFalse(doc["has_config"])
        self.assertEqual(doc["problems"], [])
        self.assertTrue(doc["ok"])
        self.assertTrue({"claude", "codex", "agy", "qwen"} <= {p["executor"] for p in doc["providers"]})

    def test_doctor_warns_on_dual_plugins_and_reload(self):
        with tempfile.TemporaryDirectory() as home_tmp:
            reg = Path(home_tmp) / ".claude" / "plugins" / "installed_plugins.json"
            reg.parent.mkdir(parents=True)
            reg.write_text(json.dumps({"plugins": {
                "agents-agent@agents-agent": [{"scope": "user", "installPath": "/x/a", "version": "9.9.9"}],
                "agent-pipeline@agent-pipeline": [{"scope": "user", "installPath": "/x/b", "version": "1.0.0"}]}}))
            with mock.patch.dict(os.environ, {"HOME": home_tmp}):
                code, out, err = self._run_cli("doctor", "--quick", "--json")
        self.assertEqual(code, 0, err)
        warns = [f["text"] for f in json.loads(out)["findings"] if f["state"] == "warn" and "agents-agent:" in f["text"]]
        self.assertTrue(warns, out)
        self.assertIn("restart", warns[0])
        self.assertIn("agent-pipeline", warns[0])

    def test_stale_skill_wording_says_aa_cli(self):
        self.assertNotIn("differ from ap CLI", (Path(cli.__file__).parent / "commands" / "doctor.py").read_text())

    def test_project_profile_config_and_delivery_profile_discovery(self):
        from agent_pipeline.config import load_config
        cfg_path = self.repo / ".agent-pipeline.toml"
        base = cfg_path.read_text()
        self.assertIsNone(load_config(self.repo).project.profile)
        for name in ("docs/aa-profile.md", "docs/delivery-profile.md", "docs/ap-profile.md"):
            (self.repo / name).unlink(missing_ok=True)
        doc = json.loads(self._run_cli("doctor", "--quick", "--json")[1])
        self.assertIsNone(doc["delivery_profile"])
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs/ap-profile.md").write_text("x")
        (self.repo / "docs/delivery-profile.md").write_text("x")
        doc = json.loads(self._run_cli("doctor", "--quick", "--json")[1])
        self.assertEqual(doc["delivery_profile"], "docs/delivery-profile.md")
        cfg_path.write_text(base + '\n[project]\nprofile = "docs/ap-profile.md"\n' if "[project]" not in base
                            else base.replace("[project]", '[project]\nprofile = "docs/ap-profile.md"', 1))
        self.assertEqual(load_config(self.repo).project.profile, "docs/ap-profile.md")
        doc = json.loads(self._run_cli("doctor", "--quick", "--json")[1])
        self.assertEqual(doc["delivery_profile"], "docs/ap-profile.md")
        cfg_path.write_text(cfg_path.read_text().replace("docs/ap-profile.md", "docs/nope.md"))
        doc = json.loads(self._run_cli("doctor", "--quick", "--json")[1])
        self.assertEqual(doc["delivery_profile"], "docs/nope.md")
        self.assertFalse(doc["ok"])
        self.assertTrue(any("docs/nope.md" in p for p in doc["problems"]))

    def test_template_pipeline_toml_parses_and_documents_keys(self):
        import tomllib
        text = (Path(__file__).resolve().parents[1] / "templates" / "pipeline.toml").read_text()
        tomllib.loads(text)
        for key in ("require_scope", "profile", "[limits.resources]"):
            self.assertIn(key, text)

    def test_init_and_doctor_quick_json_in_messy_repo(self):
        (self.repo / ".agent-pipeline.toml").unlink()
        (self.repo / "TODO.md").write_text("- [ ] fix auth\n")
        (self.repo / "tasks.json").write_text("[]\n")
        (self.repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')

        code, out, err = self._run_cli("doctor", "--quick", "--json")
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertFalse(doc["has_config"])
        self.assertEqual(doc["detected_gate"], "python3 -m pytest")
        self.assertEqual(doc["candidate_backlogs"], ["TODO.md", "tasks.json"])
        self.assertTrue(doc["needs_onboarding"])
        self.assertTrue(Path(doc["providers_ref"]).is_file())
        self.assertTrue(doc["providers_ref"].endswith("references/providers.md"))

        code_i, out_i, err_i = self._run_cli("init", "--json")
        self.assertEqual(code_i, 0, err_i)
        init_res = json.loads(out_i)
        self.assertTrue(init_res["created"])
        self.assertEqual(init_res["trunk"], "trunk")
        self.assertEqual(init_res["gate"], "python3 -m pytest")

        # Even with config present, unconfigured gate + candidate backlogs keeps needs_onboarding=False only if gate is set
        code2, out2, _ = self._run_cli("doctor", "--quick", "--json")
        self.assertEqual(code2, 0)
        doc2 = json.loads(out2)
        self.assertTrue(doc2["has_config"])
        self.assertFalse(doc2["needs_onboarding"])

    def test_models_list_recommend_and_status(self):
        code_l, out_l, _ = self._run_cli("models", "list", "--json")
        self.assertEqual(code_l, 0)
        models = json.loads(out_l)["models"]
        self.assertTrue(any(m["key"] == "sonnet" for m in models))

        code_r, out_r, _ = self._run_cli("models", "recommend", "--class", "small", "--json")
        self.assertEqual(code_r, 0)
        rec = json.loads(out_r)
        self.assertTrue(rec["model"])
        self.assertNotIn("candidates", rec)
        self.assertGreaterEqual(rec["eligible_count"], 1)

        code_rv, out_rv, _ = self._run_cli("models", "recommend", "--class", "small", "--verbose", "--json")
        self.assertEqual(code_rv, 0)
        self.assertIn("candidates", json.loads(out_rv))

        code_s, out_s, _ = self._run_cli("status", "--json")
        self.assertEqual(code_s, 0)
        st = json.loads(out_s)
        self.assertIn("in_flight", st)
        self.assertIn("quota", st)

    def test_run_notes_prepends_rework_delta_at_top_of_prompt(self):
        # Write a fast fake executor that exits 0 cleanly after writing a file.
        fast_exec = Path(self.state_home) / "fast-qwen"
        fast_exec.write_text(
            "#!/bin/sh\n"
            f"FAKE_EXECUTOR=qwen FAKE_MODE=noop exec {FAKE_EXEC}\n"
        )
        fast_exec.chmod(0o755)
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(fast_exec)}):
            code, out, err = self._run_cli(
                "run", "Implement feature X", "--model", "qwen4-max", "--notes", "FAILURE: missing null check"
            )
            self.assertEqual(code, 0, err)
            run_id = json.loads(out)["run_id"]
            w_code, _, w_err = self._run_cli("wait", run_id, "--poll", "0.05")
            self.assertEqual(w_code, 0, w_err)
        brief_text = Path(state.load_run(self.repo, run_id).brief_path).read_text(encoding="utf-8")
        self.assertTrue(brief_text.startswith("## Rework Notes\nFAILURE: missing null check"))
        self.assertIn("Implement feature X", brief_text)
        self.assertLess(brief_text.index("FAILURE: missing null check"), brief_text.index("Implement feature X"))

    def test_end_to_end_run_wait_record_and_stats(self):
        # Fake qwen executor that creates a file in the worktree, emits stream-json result, and exits 0.
        worker = Path(self.state_home) / "qwen-worker"
        worker.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "open('added.py', 'w').write('ok = True\\n')\n"
            "print(json.dumps({'type':'assistant','session_id':'s1','message':{'role':'assistant','content':[]}}), flush=True)\n"
            "print(json.dumps({'type':'result','subtype':'success','is_error':False,'num_turns':1,'result':'done',"
            "'session_id':'s1','usage':{'input_tokens':200,'output_tokens':50,'cache_read_tokens':0,'total_tokens':250}}), flush=True)\n"
        )
        worker.chmod(0o755)

        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(worker)}):
            code_b, out_b, err_b = self._run_cli("build", "Add ok flag", "--model", "qwen4-max", "--task-class", "small")
            self.assertEqual(code_b, 0, err_b)
            run_id = json.loads(out_b)["run_id"]

            code_w, out_w, err_w = self._run_cli("wait", run_id, "--poll", "0.05")
            self.assertEqual(code_w, 0, err_w)
            wait_res = json.loads(out_w)
            self.assertEqual(wait_res["run_id"], run_id)
            self.assertEqual(wait_res["status"], "ok")
            self.assertEqual(wait_res["exit"], 0)
            self.assertEqual(wait_res["diff_stat"]["files"], 1)
            self.assertEqual(wait_res["diff_stat"]["paths"], ["added.py"])

        code_rec, out_rec, err_rec = self._run_cli("record", run_id, "--outcome", "landed", "--json")
        self.assertEqual(code_rec, 0, err_rec)
        rec_res = json.loads(out_rec)
        self.assertEqual(rec_res["outcome"], "landed")
        self.assertTrue(rec_res["cleaned"])
        self.assertFalse(Path(wait_res["worktree_path"]).exists())

        # Transcript reading added.py triggers double-read detection against landed diff_stat!
        (self.transcript_dir / "orch.jsonl").write_text(json.dumps({
            "type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 120, "output_tokens": 30},
                                            "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "added.py"}}]}
        }) + "\n")
        code_st, out_st, err_st = self._run_cli("stats", "--json")
        self.assertEqual(code_st, 0, err_st)
        stats_res = json.loads(out_st)
        self.assertEqual(stats_res["models"]["totals"]["landed"], 1)
        self.assertEqual(stats_res["telemetry"]["orchestrator_tokens"], 150)
        self.assertEqual(stats_res["telemetry"]["tokens_per_landing"], 150.0)
        self.assertEqual(stats_res["telemetry"]["double_read_count"], 1)

    def test_wait_ignores_stale_failed_runs_and_emits_json_on_timeout_and_idle(self):
        legacy = state.RunRecord(
            run_id="F19.16-legacy", item_id="F19.16", executor="agy", model="gemini-4-neon",
            state="failed", outcome="error", started=100.0, ended=105.0,
        )
        state.save_run(self.repo, legacy)
        # Idle pool must ignore pre-existing failed legacy run and emit JSON on exit 3.
        code, out, _ = self._run_cli("wait", "--next", "--poll", "0.05")
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["status"], "idle")

        # Live run timeout must emit JSON with status=timeout on exit 3.
        live = state.RunRecord(
            run_id="run-live-1", item_id="F31.6", executor="qwen", model="qwen3.8-max",
            state="running", supervisor_pid=os.getpid(), started=100.0, last_event_ts=101.0, tool_calls=4,
        )
        state.save_run(self.repo, live)
        code_t, out_t, _ = self._run_cli("wait", "F31.6", "--timeout", "0", "--poll", "0.05")
        self.assertEqual(code_t, 3)
        t_res = json.loads(out_t)
        self.assertEqual(t_res["status"], "timeout")
        self.assertEqual(t_res["run_id"], "run-live-1")
        self.assertEqual(t_res["tool_calls"], 4)

    def test_init_force_backs_up_and_preserves_settings_and_detects_cmake_and_nested_backlogs(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "ctest --output-on-failure"\n'
            'never_send = ["docs/REF/**"]\nworktree_setup = "echo setup"\n'
        )
        (self.repo / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\n")
        (self.repo / "docs" / "backlog").mkdir(parents=True)
        (self.repo / "docs" / "backlog" / "OPEN.md").write_text("- F31.6\n")
        (self.repo / "docs" / "task-queue.json").write_text("[]\n")

        code_i, out_i, err_i = self._run_cli("init", "--force", "--json")
        self.assertEqual(code_i, 0, err_i)
        res = json.loads(out_i)
        self.assertTrue(Path(res["backup"]).is_file())
        self.assertEqual(res["gate"], "ctest --output-on-failure")
        text = (self.repo / ".agent-pipeline.toml").read_text()
        self.assertIn("docs/REF/**", text)
        self.assertIn("worktree_setup", text)

        code_d, out_d, _ = self._run_cli("doctor", "--quick", "--json")
        self.assertEqual(code_d, 0)
        doc = json.loads(out_d)
        self.assertEqual(doc["detected_gate"], "ctest --output-on-failure")
        self.assertEqual(doc["configured_gate"], "ctest --output-on-failure")
        self.assertIn("docs/backlog/", doc["candidate_backlogs"])
        self.assertIn("docs/task-queue.json", doc["candidate_backlogs"])

    def test_rework_defaults_base_to_prior_branch_cleans_up_and_counts_rework_loop(self):
        from agent_pipeline import worktree

        worker = Path(self.state_home) / "rework-worker"
        worker.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os\n"
            "from pathlib import Path\n"
            "if Path('round1.txt').exists():\n"
            "    Path('round2.txt').write_text('saw round1\\n')\n"
            "else:\n"
            "    Path('round1.txt').write_text('from round1\\n')\n"
            "print(json.dumps({'type':'result','subtype':'success','is_error':False,'num_turns':1,'result':'done',"
            "'session_id':'s1','usage':{'input_tokens':100,'output_tokens':20,'total_tokens':120}}), flush=True)\n"
        )
        worker.chmod(0o755)

        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(worker)}):
            c1, o1, e1 = self._run_cli("run", "First pass", "--item", "F31.20", "--model", "qwen4-max")
            self.assertEqual(c1, 0, e1)
            r1_info = json.loads(o1)
            r1_id, r1_wt = r1_info["run_id"], Path(r1_info["worktree_path"])
            self.assertEqual(r1_info["attempt"], 1)
            self.assertEqual(self._run_cli("wait", "F31.20", "--poll", "0.05")[0], 0)

            # Record rework: worktree removed, branch kept for rework --base.
            cr, or_, er = self._run_cli("record", "F31.20", "--outcome", "rework", "--cause", "model", "--notes", "fix gap", "--json")
            self.assertEqual(cr, 0, er)
            self.assertTrue(json.loads(or_)["cleaned"])
            self.assertFalse(r1_wt.exists())
            r1_branch = worktree.branch_for(r1_id)
            self.assertTrue(worktree._branch_exists(self.repo, r1_branch))

            # Rework dispatch defaults --base to prior rework branch and increments attempt.
            c2, o2, e2 = self._run_cli("run", "First pass", "--item", "F31.20", "--model", "qwen4-max", "--notes", "FAILURE: gap")
            self.assertEqual(c2, 0, e2)
            r2_info = json.loads(o2)
            r2_id, r2_wt = r2_info["run_id"], Path(r2_info["worktree_path"])
            self.assertEqual(r2_info["base"], r1_branch)
            self.assertEqual(r2_info["attempt"], 2)
            cw2, ow2, ew2 = self._run_cli("wait", "F31.20", "--poll", "0.05")
            self.assertEqual(cw2, 0, ew2)
            # Worker saw round1.txt in the rework worktree and wrote round2.txt.
            self.assertEqual(json.loads(ow2)["diff_stat"]["paths"], ["round2.txt"])

        # Recording final landed removes both run 2 and prior rework branch from run 1.
        cl, ol, el = self._run_cli("record", "F31.20", "--outcome", "landed", "--json")
        self.assertEqual(cl, 0, el)
        self.assertTrue(json.loads(ol)["cleaned"])
        self.assertFalse(r2_wt.exists())
        self.assertFalse(worktree._branch_exists(self.repo, worktree.branch_for(r2_id)))
        self.assertFalse(worktree._branch_exists(self.repo, r1_branch))

        # Telemetry counts exactly 1 rework loop (not 0 and not double-counted as 2).
        cs, os_, es = self._run_cli("stats", "--json")
        self.assertEqual(cs, 0, es)
        self.assertEqual(json.loads(os_)["telemetry"]["rework_loops"], 1)

    def test_doctor_fix_clears_stale_pgid_on_failed_run_and_finds_nested_task_queue(self):
        from agent_pipeline import status as status_mod

        (self.repo / ".agent-pipeline.toml").write_text('[project]\ntrunk = "trunk"\ngate = "ctest --preset full"\n')
        (self.repo / "docs" / "backlog").mkdir(parents=True)
        (self.repo / "docs" / "backlog" / "task-queue.json").write_text("[]\n")

        dead = state.RunRecord(
            run_id="F19.2k", item_id="F19.2k", executor="qwen", model="qwen3.8-max",
            state="failed", outcome="error", pgid=99999, supervisor_pid=99998, started=100.0,
        )
        state.save_run(self.repo, dead)

        with mock.patch.object(status_mod, "_group_alive", return_value=True), \
             mock.patch.object(status_mod, "pid_alive", return_value=False):
            c1, o1, e1 = self._run_cli("doctor", "--quick", "--json")
            self.assertEqual(c1, 0, e1)
            doc1 = json.loads(o1)
            self.assertIn("docs/backlog/task-queue.json", doc1["candidate_backlogs"])
            self.assertEqual(doc1["configured_gate"], "ctest --preset full")
            self.assertTrue(any("F19.2k" in f["text"] for f in doc1["findings"]))

            # Text output shows configured gate.
            ct, ot, _ = self._run_cli("doctor", "--quick")
            self.assertEqual(ct, 0)
            self.assertIn("gate: ctest --preset full", ot)

            # --fix clears the stale pgid so subsequent doctor runs are clean.
            cf, of, ef = self._run_cli("doctor", "--quick", "--fix", "--json")
            self.assertEqual(cf, 0, ef)
            docf = json.loads(of)
            self.assertTrue(any(f["state"] == "fixed" and "F19.2k" in f["text"] for f in docf["findings"]))
            self.assertIsNone(state.load_run(self.repo, "F19.2k").pgid)

            with mock.patch.dict(os.environ, {"HOME": str(self.state_home)}):
                c2, o2, _ = self._run_cli("doctor", "--quick", "--json")
            self.assertEqual(c2, 0)
            self.assertEqual(json.loads(o2)["findings"], [])

    def test_doctor_discovers_docs_and_backlog_subdirectories_and_skips_hidden(self):
        (self.repo / "docs" / "reference").mkdir(parents=True)
        (self.repo / "docs" / "reference" / "task-queue.json").write_text("[]\n")
        (self.repo / "docs" / ".hidden").mkdir(parents=True)
        (self.repo / "docs" / ".hidden" / "task-queue.json").write_text("[]\n")

        code, out, err = self._run_cli("doctor", "--quick", "--json")
        self.assertEqual(code, 0, err)
        candidates = json.loads(out)["candidate_backlogs"]
        self.assertIn("docs/reference/task-queue.json", candidates)
        self.assertNotIn("docs/.hidden/task-queue.json", candidates)

    def test_doctor_agy_status_uses_agy_probe_timeout(self):
        from agent_pipeline.commands import doctor as doctor_mod
        from agent_pipeline.config import load_config
        from agent_pipeline.usage.agy import AGY_PROBE_TIMEOUT_S

        cfg = load_config(self.repo, allow_missing=True)
        payload = {"command": {"data": {"groups": [{"name": "Gemini", "buckets": []}]}}}
        with mock.patch.object(doctor_mod, "probe_agy_usage", return_value=payload) as probe:
            st, _ = doctor_mod._agy_status(cfg)
        self.assertEqual(st, "ok")
        self.assertEqual(AGY_PROBE_TIMEOUT_S, 15.0)
        probe.assert_called_once_with(timeout=AGY_PROBE_TIMEOUT_S, keep_env=cfg.keep_env, explicit=True)

    def test_doctor_warns_on_stale_installed_skills_and_handles_edge_cases(self):
        from agent_pipeline import __version__ as cli_version
        from agent_pipeline.commands import doctor as doctor_mod

        def write_registry(home_dir: Path, payload: object) -> None:
            reg = home_dir / ".claude" / "plugins" / "installed_plugins.json"
            reg.parent.mkdir(parents=True, exist_ok=True)
            reg.write_text(json.dumps(payload) if not isinstance(payload, str) else payload)

        with tempfile.TemporaryDirectory() as home_tmp:
            home_dir = Path(home_tmp)
            # 1. Stale dev1 vs dev4 (or current CLI version) in quick JSON and text
            write_registry(home_dir, {
                "plugins": {
                    "agent-pipeline@agent-pipeline": [
                        {"scope": "user", "installPath": "/Users/someone/secret/cache/1.7.0-dev1", "version": "1.7.0-dev1"}
                    ]
                }
            })
            with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
                cj, oj, ej = self._run_cli("doctor", "--quick", "--json")
                ct, ot, et = self._run_cli("doctor", "--quick")
            self.assertEqual(cj, 0, ej)
            self.assertEqual(ct, 0, et)
            data = json.loads(oj)
            self.assertTrue(data["ok"])
            self.assertEqual(data["problems"], [])
            warn_texts = [f["text"] for f in data["findings"] if "1.7.0-dev1" in f["text"]]
            self.assertTrue(warn_texts, f"Expected stale skill warning in findings: {data['findings']}")
            self.assertIn(cli_version, warn_texts[0])
            self.assertNotIn("/Users/someone/secret", warn_texts[0])
            self.assertIn("`claude plugin update agent-pipeline@agent-pipeline`", warn_texts[0])
            self.assertIn("1.7.0-dev1", ot)
            self.assertIn(cli_version, ot)

            # 2. Numeric dev suffix ordering: dev10 > dev4 (differs from CLI, still warns)
            write_registry(home_dir, {
                "plugins": {
                    "agent-pipeline@agent-pipeline": [
                        {"scope": "user", "installPath": str(home_dir / "c10"), "version": "1.7.0-dev10"}
                    ]
                }
            })
            self.assertGreater(doctor_mod._parse_version("1.7.0-dev10"), doctor_mod._parse_version("1.7.0-dev4"))
            with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
                cj10, oj10, _ = self._run_cli("doctor", "--quick", "--json")
            self.assertEqual(cj10, 0)
            self.assertTrue(any("1.7.0-dev10" in f["text"] for f in json.loads(oj10)["findings"]))

            # 3. Exact match on the new identity: no warning (legacy matches are covered separately)
            write_registry(home_dir, {
                "plugins": {
                    "agents-agent@agents-agent": [
                        {"scope": "user", "installPath": str(home_dir / "cmatch"), "version": cli_version}
                    ]
                }
            })
            with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
                cjm, ojm, _ = self._run_cli("doctor", "--quick", "--json")
            self.assertEqual(cjm, 0)
            self.assertEqual(json.loads(ojm)["findings"], [])

            # 4. Project scope overrides user scope; inactive other-project cache ignored
            other_repo = home_dir / "other-project"
            other_repo.mkdir()
            write_registry(home_dir, {
                "plugins": {
                    "agents-agent@agents-agent": [
                        {"scope": "user", "installPath": str(home_dir / "c_old"), "version": "1.7.0-dev1"},
                        {"scope": "project", "projectPath": str(other_repo), "installPath": str(home_dir / "c_other"), "version": "1.6.0"},
                        {"scope": "project", "projectPath": str(self.repo), "installPath": str(home_dir / "c_proj"), "version": cli_version},
                    ]
                }
            })
            with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
                cjp, ojp, _ = self._run_cli("doctor", "--quick", "--json")
            self.assertEqual(cjp, 0)
            self.assertEqual(json.loads(ojp)["findings"], [])

            # 5. Malformed JSON: no crash, no failure
            write_registry(home_dir, "{not-valid-json")
            with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
                cjbad, ojbad, _ = self._run_cli("doctor", "--quick", "--json")
            self.assertEqual(cjbad, 0)
            self.assertTrue(json.loads(ojbad)["ok"])

            # 6. Missing registry: no crash, no failure
            (home_dir / ".claude" / "plugins" / "installed_plugins.json").unlink()
            with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
                cjmiss, ojmiss, _ = self._run_cli("doctor", "--quick", "--json")
            self.assertEqual(cjmiss, 0)
            self.assertTrue(json.loads(ojmiss)["ok"])

    def test_doctor_selects_installation_across_legacy_and_new_marketplaces(self):
        from agent_pipeline import __version__ as cli_version

        NEW, OLD = "agent-pipeline@agent-pipeline", "agent-pipeline@agent-pipeline-local"
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            other = home / "other"
            other.mkdir()
            stale = lambda scope, **kw: {"scope": scope, "installPath": str(home / "nocache"), "version": "1.0.0", **kw}
            proj = lambda path: {"projectPath": str(path)}
            cases = {
                "legacy-only": ({OLD: [stale("user")]}, "agent-pipeline@agent-pipeline-local"),
                "new-only": ({NEW: [stale("user")]}, NEW),
                "empty-new": ({NEW: [], OLD: [stale("user")]}, OLD),
                "malformed-new": ({NEW: ["junk", {"scope": "user"}, 5], OLD: [stale("user")]}, OLD),
                "new-other-project-only": ({NEW: [stale("project", **proj(other))], OLD: [stale("user")]}, OLD),
                "legacy-project-beats-new-user": ({NEW: [stale("user")], OLD: [stale("project", **proj(self.repo))]}, OLD),
                "mixed-both-user-prefers-new": ({NEW: [stale("user")], OLD: [stale("user")]}, NEW),
            }
            for label, (plugins, want) in cases.items():
                reg = home / ".claude" / "plugins" / "installed_plugins.json"
                reg.parent.mkdir(parents=True, exist_ok=True)
                reg.write_text(json.dumps({"plugins": plugins}))
                with mock.patch.dict(os.environ, {"HOME": str(home)}):
                    code, out, err = self._run_cli("doctor", "--quick", "--json")
                self.assertEqual(code, 0, err)
                texts = [f["text"] for f in json.loads(out)["findings"] if "1.0.0" in f["text"]]
                self.assertEqual(len(texts), 1, (label, texts))
                self.assertIn(f"`claude plugin update {want}`", texts[0], label)
                self.assertIn(cli_version, texts[0])

    def test_doctor_legacy_install_with_matching_version_still_gets_migration_notice(self):
        from agent_pipeline import __version__ as cli_version

        AA, NEW, OLD = "agents-agent@agents-agent", "agent-pipeline@agent-pipeline", "agent-pipeline@agent-pipeline-local"
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            reg = home / ".claude" / "plugins" / "installed_plugins.json"
            reg.parent.mkdir(parents=True)
            entry = {"scope": "user", "installPath": str(home / "nocache"), "version": cli_version}
            cases = {"legacy": ({NEW: [entry]}, True), "legacy-local": ({OLD: [entry]}, True),
                     "new": ({AA: [entry]}, False), "mixed-prefers-new": ({AA: [entry], NEW: [entry]}, False)}
            for label, (plugins, migrate) in cases.items():
                before = json.dumps({"plugins": plugins})
                reg.write_text(before)
                with mock.patch.dict(os.environ, {"HOME": str(home)}):
                    code, out, err = self._run_cli("doctor", "--quick", "--json")
                self.assertEqual(code, 0, err)
                texts = [f["text"] for f in json.loads(out)["findings"] if "claude plugin install agents-agent@agents-agent" in f["text"]]
                self.assertEqual(len(texts), 1 if migrate else 0, (label, texts))
                if migrate:
                    self.assertIn("`claude plugin marketplace add jkeaney/agents-agent`", texts[0])
                self.assertEqual(reg.read_text(), before)

    def test_doctor_agents_agent_identity_selection_migration_and_marketplace_advice(self):
        from agent_pipeline import __version__ as cli_version

        AA, NEW, OLD = "agents-agent@agents-agent", "agent-pipeline@agent-pipeline", "agent-pipeline@agent-pipeline-local"
        for path in (".claude-plugin/plugin.json", ".claude-plugin/marketplace.json"):
            data = json.loads((Path(__file__).resolve().parents[1] / path).read_text())
            self.assertEqual(data["name"], "agents-agent", path)
            if "plugins" in data: self.assertEqual([p["name"] for p in data["plugins"]], ["agents-agent"])
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            other = home / "other"
            other.mkdir()
            stale = lambda scope, **kw: {"scope": scope, "installPath": str(home / "nocache"), "version": "1.0.0", **kw}
            proj = lambda path: {"projectPath": str(path)}
            cases = {
                "new-only": ({AA: [stale("user")]}, AA, False),
                "legacy-only-migrates": ({NEW: [stale("user")]}, NEW, True),
                "legacy-local-migrates": ({OLD: [stale("user")]}, OLD, True),
                "mixed-user-prefers-new": ({AA: [stale("user")], NEW: [stale("user")], OLD: [stale("user")]}, AA, False),
                "legacy-project-beats-new-user": ({AA: [stale("user")], NEW: [stale("project", **proj(self.repo))]}, NEW, True),
                "new-project-beats-legacy-user": ({AA: [stale("project", **proj(self.repo))], NEW: [stale("user")]}, AA, False),
                "new-other-project-falls-back": ({AA: [stale("project", **proj(other))], OLD: [stale("user")]}, OLD, True),
                "malformed-new-falls-back": ({AA: ["junk", {"scope": "user"}, 5], NEW: [stale("user")]}, NEW, True),
                "empty-new-falls-back": ({AA: [], OLD: [stale("user")]}, OLD, True),
            }
            reg = home / ".claude" / "plugins" / "installed_plugins.json"
            reg.parent.mkdir(parents=True, exist_ok=True)
            for label, (plugins, want, migrate) in cases.items():
                before = json.dumps({"plugins": plugins})
                reg.write_text(before)
                with mock.patch.dict(os.environ, {"HOME": str(home)}):
                    code, out, err = self._run_cli("doctor", "--quick", "--json")
                self.assertEqual(code, 0, err)
                texts = [f["text"] for f in json.loads(out)["findings"] if "1.0.0" in f["text"]]
                self.assertEqual(len(texts), 1, (label, texts))
                self.assertIn(f"`claude plugin update {want}`", texts[0], label)
                self.assertIn(cli_version, texts[0])
                self.assertEqual("`claude plugin install agents-agent@agents-agent`" in texts[0], migrate, (label, texts[0]))
                if migrate:
                    self.assertIn("`claude plugin marketplace add jkeaney/agents-agent`", texts[0])
                self.assertEqual(reg.read_text(), before, "doctor must not modify installations")
            reg.write_text("{bad")
            with mock.patch.dict(os.environ, {"HOME": str(home)}):
                code, out, _ = self._run_cli("doctor", "--quick", "--json")
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["ok"])
            # Fresh marketplace advice names the new identity and source.
            reg.write_text("{}")
            mk = home / ".claude" / "plugins" / "known_marketplaces.json"
            mk.write_text(json.dumps({"agents-agent": {"source": {"source": "directory", "path": str(home / "gone")}}}))
            with mock.patch.dict(os.environ, {"HOME": str(home)}):
                code, out, _ = self._run_cli("doctor", "--quick", "--json")
            hint = next(f["text"] for f in json.loads(out)["findings"] if str(home / "gone") in f["text"])
            self.assertIn("agents-agent plugin marketplace", hint)
            self.assertIn("`claude plugin marketplace remove agents-agent`", hint)
            self.assertIn("`claude plugin marketplace add jkeaney/agents-agent`", hint)

    def test_doctor_reads_plugin_registry_and_marketplaces_from_claude_config_dir(self):
        with tempfile.TemporaryDirectory() as td:
            home_dir, cfg_dir = Path(td) / "home", Path(td) / "claude-cfg"
            (home_dir / ".claude" / "plugins").mkdir(parents=True)
            (cfg_dir / "plugins").mkdir(parents=True)
            missing = str(Path(td) / "no-such-marketplace")
            (cfg_dir / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": {
                "agent-pipeline@agent-pipeline": [{"scope": "user", "installPath": str(Path(td) / "c"), "version": "1.7.0-dev1"}]}}))
            (cfg_dir / "plugins" / "known_marketplaces.json").write_text(json.dumps({
                "agent-pipeline": {"source": {"source": "directory", "path": missing}}}))
            # HOME/.claude holds nothing relevant; only CLAUDE_CONFIG_DIR does.
            with mock.patch.dict(os.environ, {"HOME": str(home_dir), "CLAUDE_CONFIG_DIR": str(cfg_dir)}):
                code, out, err = self._run_cli("doctor", "--quick", "--json")
            self.assertEqual(code, 0, err)
            texts = [f["text"] for f in json.loads(out)["findings"]]
            self.assertTrue(any("1.7.0-dev1" in t for t in texts), texts)
            hint = next(t for t in texts if missing in t)
            self.assertIn("`claude plugin marketplace remove agent-pipeline`", hint)
            self.assertIn("`claude plugin marketplace add jkeaney/agents-agent`", hint)
            self.assertNotIn("jkeaney/agent-pipeline", hint)
            self.assertNotIn("OWNER/REPO", hint)
            # Blank value counts as unset: falls back to HOME/.claude (empty here).
            with mock.patch.dict(os.environ, {"HOME": str(home_dir), "CLAUDE_CONFIG_DIR": "   "}):
                code, out, err = self._run_cli("doctor", "--quick", "--json")
            texts = [f["text"] for f in json.loads(out)["findings"]]
            self.assertFalse(any("1.7.0-dev1" in t or missing in t for t in texts), texts)

    def test_rework_auto_inherits_notes_when_notes_omitted(self):
        worker = Path(self.state_home) / "inherit-worker"
        worker.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "from pathlib import Path\n"
            "Path('work.txt').write_text('ok\\n')\n"
            "print(json.dumps({'type':'result','subtype':'success','is_error':False,'num_turns':1,'result':'done',"
            "'session_id':'s1','usage':{'input_tokens':50,'output_tokens':10,'total_tokens':60}}), flush=True)\n"
        )
        worker.chmod(0o755)

        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(worker)}):
            c1, o1, e1 = self._run_cli("run", "Implement feature Y", "--item", "F40.1", "--model", "qwen4-max")
            self.assertEqual(c1, 0, e1)
            self.assertNotIn("notes_inherited", json.loads(o1))
            self.assertEqual(self._run_cli("wait", "F40.1", "--poll", "0.05")[0], 0)

            cr, _, er = self._run_cli("record", "F40.1", "--outcome", "rework", "--cause", "model", "--notes", "fix missing null guard", "--json")
            self.assertEqual(cr, 0, er)

            # Rework dispatch without --notes auto-inherits prior.notes[-1].
            c2, o2, e2 = self._run_cli("run", "Implement feature Y", "--item", "F40.1", "--model", "qwen4-max")
            self.assertEqual(c2, 0, e2)
            r2_info = json.loads(o2)
            self.assertTrue(r2_info.get("notes_inherited"))
            self.assertEqual(r2_info["attempt"], 2)
            self.assertEqual(self._run_cli("wait", "F40.1", "--poll", "0.05")[0], 0)

        brief_text = Path(state.load_run(self.repo, r2_info["run_id"]).brief_path).read_text(encoding="utf-8")
        self.assertTrue(brief_text.startswith("## Rework Notes\nfix missing null guard\n\n---\n\nImplement feature Y"))

    def test_rework_rotates_model_and_falls_back_when_single_model(self):
        worker = Path(self.state_home) / "rotate-worker"
        worker.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "from pathlib import Path\n"
            "Path('work.txt').write_text('ok\\n')\n"
            "print(json.dumps({'type':'result','subtype':'success','is_error':False,'num_turns':1,'result':'done',"
            "'session_id':'s1','usage':{'input_tokens':50,'output_tokens':10,'total_tokens':60}}), flush=True)\n"
        )
        worker.chmod(0o755)

        # Two eligible models -> rework without --model rotates away from prior.model.
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\n'
            '[accounts]\nenabled = ["qwen"]\n'
            '[models]\ndisabled = ["qwen3.8-flash"]\n'
        )
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(worker)}):
            c1, o1, e1 = self._run_cli("run", "Task A", "--item", "F40.2", "--task-class", "small")
            self.assertEqual(c1, 0, e1)
            r1 = json.loads(o1)
            self.assertEqual(self._run_cli("wait", "F40.2", "--poll", "0.05")[0], 0)
            self.assertEqual(self._run_cli("record", "F40.2", "--outcome", "rework", "--cause", "other", "--notes", "retry", "--json")[0], 0)

            c2, o2, e2 = self._run_cli("run", "Task A", "--item", "F40.2", "--task-class", "small")
            self.assertEqual(c2, 0, e2)
            r2 = json.loads(o2)
            self.assertNotEqual(r2["model"], r1["model"])
            self.assertEqual(self._run_cli("wait", "F40.2", "--poll", "0.05")[0], 0)
            self.assertEqual(self._run_cli("record", "F40.2", "--outcome", "landed", "--json")[0], 0)

            # Single eligible model -> excluding prior.model falls back cleanly without failing.
            (self.repo / ".agent-pipeline.toml").write_text(
                '[project]\ntrunk = "trunk"\ngate = "true"\n'
                '[accounts]\nenabled = ["qwen"]\n'
                '[models]\ndisabled = ["qwen3.8-max", "qwen3.8-flash"]\n'
            )
            c3, o3, e3 = self._run_cli("run", "Task B", "--item", "F40.3", "--task-class", "small")
            self.assertEqual(c3, 0, e3)
            r3 = json.loads(o3)
            self.assertEqual(r3["model"], "qwen/qwen4-max")
            self.assertEqual(self._run_cli("wait", "F40.3", "--poll", "0.05")[0], 0)
            self.assertEqual(self._run_cli("record", "F40.3", "--outcome", "rework", "--cause", "other", "--notes", "retry", "--json")[0], 0)

            c4, o4, e4 = self._run_cli("run", "Task B", "--item", "F40.3", "--task-class", "small")
            self.assertEqual(c4, 0, e4)
            r4 = json.loads(o4)
            self.assertEqual(r4["model"], "qwen/qwen4-max")
            self.assertEqual(self._run_cli("wait", "F40.3", "--poll", "0.05")[0], 0)

    def test_status_excludes_exited_runs_from_in_flight_and_reports_pending_record(self):
        from agent_pipeline import config as cfg_mod, status as status_mod

        exited = state.RunRecord(
            run_id="run-exited-1", item_id="F50.1", executor="qwen", model="qwen4-max",
            state="exited", outcome="ok", started=100.0, ended=120.0, last_event_ts=119.0, tool_calls=3,
        )
        state.save_run(self.repo, exited)

        cfg = cfg_mod.load_config(self.repo, allow_missing=True)
        st = status_mod.status(self.repo, cfg, now=150.0)
        self.assertEqual(st["wip"], 0)
        self.assertEqual(st["in_flight"], [])
        self.assertEqual(len(st["pending_record"]), 1)
        self.assertEqual(st["pending_record"][0]["run_id"], "run-exited-1")
        self.assertEqual(st["pending_record"][0]["state"], "exited")

        compact = status_mod.format_compact(st)
        self.assertIn(f"in_flight=0/{cfg.limits.max_parallel} pending_record=1 ", compact)

    def test_wait_pool_timeout_includes_active_runs_progress(self):
        live = state.RunRecord(
            run_id="run-pool-1", item_id="F50.2", executor="qwen", model="qwen4-max",
            state="running", supervisor_pid=os.getpid(), started=100.0, last_event_ts=105.0, tool_calls=7,
        )
        state.save_run(self.repo, live)

        code, out, err = self._run_cli("wait", "--next", "--timeout", "0", "--poll", "0.05")
        self.assertEqual(code, 3, err)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "timeout")
        self.assertEqual(payload["active"], 1)
        self.assertEqual(payload["run_ids"], ["run-pool-1"])
        self.assertEqual(len(payload["active_runs"]), 1)
        ar = payload["active_runs"][0]
        self.assertEqual(ar["run_id"], "run-pool-1")
        self.assertEqual(ar["item_id"], "F50.2")
        self.assertEqual(ar["model"], "qwen/qwen4-max")
        self.assertIsNotNone(ar["age_s"])
        self.assertIsNotNone(ar["last_event_s"])
        self.assertEqual(ar["tool_calls"], 7)

    def test_format_quota_renders_windows_countdowns_paused_and_unmetered(self):
        from agent_pipeline import status as status_mod

        now = 1_700_000_000.0
        iso = status_mod._iso
        st = {
            "in_flight": [], "pending_record": [], "wip": 0, "wip_cap": 4, "orphans": [],
            "quota": {
                "agy": {
                    "status": "open", "headroom": 0.8,
                    "windows": [
                        {"name": "5h:gemini", "state": "open", "used": 0, "limit": None, "share": 0.2,
                         "used_fraction": 0.2, "resets_at": iso(now + 2 * 3600), "paused_until": None},
                        {"name": "5h:3p", "state": "open", "used": 0, "limit": None, "share": 0.0,
                         "used_fraction": 0.0, "resets_at": iso(now + 4 * 3600), "paused_until": None},
                    ],
                },
                "claude": {
                    "status": "near", "headroom": 0.12,
                    "windows": [
                        {"name": "5h", "state": "near", "used": 0, "limit": None, "share": 0.88,
                         "used_fraction": 0.88, "resets_at": iso(now + 10 * 3600), "paused_until": None},
                        {"name": "weekly", "state": "open", "used": 0, "limit": None, "share": 0.35,
                         "used_fraction": 0.35, "resets_at": iso(now + 3 * 86400 + 5 * 3600), "paused_until": None},
                    ],
                },
                "codex": {
                    "status": "paused", "headroom": 0.0,
                    "windows": [
                        {"name": "5h", "state": "paused", "used": 0, "limit": None, "share": 1.0,
                         "used_fraction": 1.0, "resets_at": None, "paused_until": iso(now + 3 * 3600)},
                        {"name": "weekly", "state": "paused", "used": 0, "limit": None, "share": None,
                         "used_fraction": None, "resets_at": None, "paused_until": iso(now + 2 * 86400)},
                    ],
                },
                "qwen": {
                    "status": "open", "headroom": 1.0,
                    "windows": [
                        {"name": "monthly", "state": "open", "used": 0, "limit": None, "share": None,
                         "used_fraction": None, "resets_at": None, "paused_until": None},
                        {"name": "monthly:code", "state": "open", "used": 0, "limit": None, "share": None,
                         "used_fraction": None, "resets_at": None, "paused_until": None},
                    ],
                },
            },
        }

        out = status_mod.format_quota(st, now=now)
        self.assertIn("agy  open (80%)", out)
        self.assertIn("5h:gemini  80% left, resets in 2h", out)
        self.assertIn("5h:3p      100% left, resets in 4h", out)
        self.assertIn("claude  near (12%)", out)
        self.assertIn("5h      12% left, near, resets in 10h", out)
        self.assertIn("weekly  65% left, resets in 3d 5h", out)
        self.assertIn("codex  paused (0%)", out)
        self.assertIn("5h      0% left, paused, resets in 3h", out)
        self.assertIn("weekly  paused, resets in 2d", out)
        self.assertIn("qwen  open (unmetered)", out)
        self.assertIn("monthly       unmetered", out)
        self.assertIn("monthly:code  unmetered", out)
        self.assertNotIn("qwen  open (100%)", out)

        compact = status_mod.format_compact(st)
        self.assertIn("qwen:open(unmetered)", compact)
        self.assertIn("agy:open(80%)", compact)

    def test_cli_status_quota_flag_and_json_compatibility(self):
        import time
        from agent_pipeline.quota import QuotaBook

        now = time.time()
        book = QuotaBook(self.repo, {})
        book.record_utilization(
            "claude", {"5h": 0.04, "weekly": 0.25}, now=now,
            resets={"5h": now + 2 * 3600 + 60, "weekly": now + 4 * 86400 + 60},
        )
        book.record_utilization(
            "agy", {"5h:gemini": 0.15}, now=now,
            resets={"5h:gemini": now + 3 * 3600 + 60},
        )
        book.mark_hit("codex", now=now, reset_at=now + 5 * 3600 + 60, window="5h")

        code_q, out_q, err_q = self._run_cli("status", "--quota")
        self.assertEqual(code_q, 0, err_q)
        self.assertIn("claude  open (75%)", out_q)
        self.assertIn("96% left, resets in 2h", out_q)
        self.assertIn("75% left, resets in 4d", out_q)
        self.assertIn("agy  open (85%)", out_q)
        self.assertIn("5h:gemini", out_q)
        self.assertIn("85% left, resets in 3h", out_q)
        self.assertIn("codex  paused", out_q)
        self.assertIn("paused, resets in 5h", out_q)
        self.assertIn("qwen  open (unmetered)", out_q)
        self.assertIn("unmetered", out_q)

        # --json remains compatible with --quota and emits full JSON payload.
        code_j, out_j, err_j = self._run_cli("status", "--quota", "--json")
        self.assertEqual(code_j, 0, err_j)
        payload = json.loads(out_j)
        self.assertIn("quota", payload)
        self.assertIn("in_flight", payload)

    def test_wait_includes_report_when_present(self):
        rec = state.RunRecord(
            run_id="run-review-1", item_id="FB-50.1", executor="qwen", model="qwen4-max",
            state="exited", outcome="ok", exit_code=0, started=100.0, ended=112.5,
            report="  APPROVE\nFindings: no issues found  \n",
        )
        state.save_run(self.repo, rec)

        code, out, err = self._run_cli("wait", "run-review-1", "--poll", "0.05")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["diff_stat"]["files"], 0)
        self.assertEqual(payload["report"], "APPROVE\nFindings: no issues found")
        self.assertNotIn("report_truncated", payload)

    def test_wait_omits_report_when_none_or_empty(self):
        for suffix, val in (("none", None), ("empty", ""), ("ws", "   \n\t  ")):
            rec = state.RunRecord(
                run_id=f"run-norep-{suffix}", item_id=f"FB-50.{suffix}", executor="qwen", model="qwen4-max",
                state="exited", outcome="ok", exit_code=0, started=100.0, ended=105.0,
                report=val,
            )
            state.save_run(self.repo, rec)

            code, out, err = self._run_cli("wait", rec.run_id, "--poll", "0.05")
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertNotIn("report", payload)
            self.assertNotIn("report_truncated", payload)

    def test_wait_truncates_long_report_and_sets_flag(self):
        from agent_pipeline.commands.wait import REPORT_MAX_CHARS

        long_report = "A" * (REPORT_MAX_CHARS + 250)
        rec = state.RunRecord(
            run_id="run-long-report", item_id="FB-50.long", executor="qwen", model="qwen4-max",
            state="exited", outcome="ok", exit_code=0, started=100.0, ended=120.0,
            report=long_report,
        )
        state.save_run(self.repo, rec)

        code, out, err = self._run_cli("wait", "run-long-report", "--poll", "0.05")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["report"], "A" * REPORT_MAX_CHARS + "\n...[truncated]")
        self.assertIs(payload["report_truncated"], True)

    def test_gate_written_excluded_from_snapshot_and_diff_stat(self):
        from agent_pipeline import worktree
        from agent_pipeline.config import load_config

        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\ngate_written = ["device/*.amxd", "release/"]\n'
        )
        cfg = load_config(self.repo)
        self.assertEqual(cfg.gate_written, ["device/*.amxd", "release/"])
        wt, base_sha = worktree.create(self.repo, cfg, "run-gw-1")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-gw-1"))

        (wt / "src.txt").write_text("real change\n")
        (wt / "device").mkdir(exist_ok=True)
        (wt / "device" / "Chord Roller.amxd").write_text("binary-ish\n")
        (wt / "release").mkdir(exist_ok=True)
        (wt / "release" / "out.zip").write_text("artifact\n")

        snap = worktree.snapshot(wt, "ap: snapshot run-gw-1", exclude=cfg.gate_written)
        self.assertIsNotNone(snap)
        diff = worktree.diff_stat(wt, base_sha)
        self.assertEqual(diff["paths"], ["src.txt"])

    def test_gate_written_nested_bare_dir_and_dot_prefix(self):
        from agent_pipeline import worktree
        from agent_pipeline.config import load_config

        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\ngate_written = ["Cargo.lock", "docs", ".github/gen.yml", "env"]\n'
        )
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-gw-2")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-gw-2"))

        (wt / "sub").mkdir(exist_ok=True)
        (wt / "sub" / "Cargo.lock").write_text("lock\n")
        (wt / "docs").mkdir(exist_ok=True)
        (wt / "docs" / "a.md").write_text("doc\n")
        (wt / ".github").mkdir(exist_ok=True)
        (wt / ".github" / "gen.yml").write_text("gen: true\n")
        (wt / ".env").write_text("SECRET=1\n")
        (wt / "src").mkdir(exist_ok=True)
        (wt / "src" / "x.py").write_text("x = 1\n")

        snap = worktree.snapshot(wt, "ap: snapshot run-gw-2", exclude=cfg.gate_written)
        self.assertIsNotNone(snap)
        diff = worktree.diff_stat(wt, base_sha)
        self.assertEqual(sorted(diff["paths"]), [".env", "src/x.py"])

    def test_diff_stat_and_gate_written_non_ascii_and_rename(self):
        import subprocess
        from agent_pipeline import worktree
        from agent_pipeline.config import load_config

        (self.repo / "old_name.txt").write_text("line 1\nline 2\nline 3\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "old_name.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
             "commit", "-q", "-m", "add old_name"],
            check=True,
        )
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\ngate_written = ["résumé.pdf"]\n'
        )
        cfg = load_config(self.repo)
        wt, base_sha = worktree.create(self.repo, cfg, "run-gw-3")
        self.addCleanup(worktree.remove, self.repo, wt, worktree.branch_for("run-gw-3"))

        (wt / "café.txt").write_text("latte\n")
        (wt / "résumé.pdf").write_text("cv\n")
        (wt / "old_name.txt").rename(wt / "new_name.txt")

        snap = worktree.snapshot(wt, "ap: snapshot run-gw-3", exclude=cfg.gate_written)
        self.assertIsNotNone(snap)
        diff = worktree.diff_stat(wt, base_sha)
        self.assertEqual(set(diff.keys()), {"files", "insertions", "deletions", "paths"})
        self.assertEqual(diff["files"], 2)
        self.assertEqual(sorted(diff["paths"]), ["café.txt", "new_name.txt"])

    def _dispatch_hang_run(self, item_id: str):
        fake_hang = Path(self.state_home) / f"hang-qwen-{item_id}"
        fake_hang.write_text(
            "#!/bin/sh\n"
            f"FAKE_EXECUTOR=qwen FAKE_MODE=hang exec {FAKE_EXEC}\n"
        )
        fake_hang.chmod(0o755)
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(fake_hang), "AP_POLL_S": "0.05"}):
            code, out, err = self._run_cli(
                "run", "Long running task", "--item", item_id, "--model", "qwen4-max", "--task-class", "small"
            )
        self.assertEqual(code, 0, err)
        run_id = json.loads(out)["run_id"]
        deadline = time.monotonic() + 5.0
        while True:
            rec = state.load_run(self.repo, run_id)
            if rec.state == "running" and rec.pgid and state.pid_alive(rec.supervisor_pid):
                return run_id, rec
            if time.monotonic() >= deadline:
                self.fail(f"run {run_id} never reached a live running state (state={rec.state})")
            time.sleep(0.05)

    def test_record_refuses_live_run_without_stop_for_every_outcome(self):
        from agent_pipeline import worktree

        for i, outcome in enumerate(("landed", "rework", "abandoned")):
            run_id, rec = self._dispatch_hang_run(f"LIVE-{i}")
            wt, branch = Path(rec.worktree), rec.branch
            code, out, err = self._run_cli("record", run_id, "--outcome", outcome,
                                           *(("--cause", "other") if outcome == "rework" else ()))
            self.assertEqual(code, 2, err)
            self.assertIn(run_id, err)
            self.assertIn("--stop", err)
            self.assertTrue(wt.exists())
            self.assertTrue(worktree._branch_exists(self.repo, branch))
            unchanged = state.load_run(self.repo, run_id)
            self.assertEqual(unchanged.state, rec.state)
            self.assertIsNone(unchanged.outcome)
            # Kill the still-live worker so it doesn't leak into later tests.
            self.assertEqual(self._run_cli("record", run_id, "--outcome", "abandoned", "--stop")[0], 0)

    def test_record_stop_kills_live_run_and_outcome_survives_supervisor_exit(self):
        from agent_pipeline import supervisor, worktree

        run_id, rec = self._dispatch_hang_run("LIVE-STOP")
        wt, branch, supervisor_pid = Path(rec.worktree), rec.branch, rec.supervisor_pid

        code, out, err = self._run_cli("record", run_id, "--outcome", "abandoned", "--stop", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["outcome"], "abandoned")

        recorded = state.load_run(self.repo, run_id)
        self.assertEqual(recorded.state, "abandoned")
        self.assertEqual(recorded.outcome, "abandoned")
        self.assertFalse(wt.exists())
        self.assertFalse(worktree._branch_exists(self.repo, branch))

        # Reap (same process spawned it) and confirm the supervisor process has actually exited.
        deadline = time.monotonic() + 5.0
        while True:
            supervisor._reap(supervisor_pid)
            if not state.pid_alive(supervisor_pid) or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        self.assertFalse(state.pid_alive(supervisor_pid))

        final = state.load_run(self.repo, run_id)
        self.assertEqual(final.state, "abandoned")
        self.assertEqual(final.outcome, "abandoned")

    def test_wait_finalize_preserves_outcome_recorded_after_load(self):
        from agent_pipeline.commands import wait as wait_mod

        rec = state.RunRecord(
            run_id="run-wait-race-1", item_id="item-wait-race-1", executor="qwen", model="qwen4-max",
            state="exited", outcome="ok", exit_code=0, started=100.0, ended=105.0,
        )
        state.save_run(self.repo, rec)
        loaded = state.load_run(self.repo, "run-wait-race-1")  # wait's in-memory snapshot

        # `ap record` lands the run between wait's load and its finalize save.
        recorded = state.load_run(self.repo, "run-wait-race-1")
        recorded.state, recorded.outcome = "landed", "landed"
        state.save_run(self.repo, recorded)

        wait_mod._finalize(self.repo, loaded)

        final = state.load_run(self.repo, "run-wait-race-1")
        self.assertEqual(final.state, "landed")
        self.assertEqual(final.outcome, "landed")

    def test_record_landed_blocks_conflict_markers_and_records_cause(self):
        import subprocess
        rec = state.RunRecord(
            run_id="run-conflict-1", item_id="CR-99", executor="claude", model="sonnet",
            state="exited", outcome="ok", exit_code=0, started=100.0, ended=110.0,
        )
        state.save_run(self.repo, rec)

        bad = self.repo / "conflict.txt"
        bad.write_text("<<<<<<< HEAD\na\n=======\nb\n>>>>>>> branch\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "conflict.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "bad merge"], check=True)

        code, out, err = self._run_cli("record", "run-conflict-1", "--outcome", "landed")
        self.assertEqual(code, 2)
        self.assertIn("conflict markers", err)

        # --force overrides the guard
        code_f, out_f, err_f = self._run_cli("record", "run-conflict-1", "--outcome", "landed", "--force", "--json")
        self.assertEqual(code_f, 0, err_f)
        self.assertEqual(json.loads(out_f)["outcome"], "landed")

        # --cause is recorded on rework and visible in `ap stats --runs --json`
        rec2 = state.RunRecord(
            run_id="run-rework-cause", item_id="CR-98", executor="claude", model="sonnet",
            state="exited", outcome="ok", exit_code=0, started=200.0, ended=215.0,
        )
        state.save_run(self.repo, rec2)
        code_r, out_r, err_r = self._run_cli("record", "run-rework-cause", "--outcome", "rework", "--cause", "package", "--json")
        self.assertEqual(code_r, 0, err_r)
        self.assertEqual(json.loads(out_r)["cause"], "package")

        code_s, out_s, err_s = self._run_cli("stats", "--runs", "--json")
        self.assertEqual(code_s, 0, err_s)
        stats_payload = json.loads(out_s)
        by_id = {r["run_id"]: r for r in stats_payload["runs"]}
        self.assertEqual(by_id["run-rework-cause"]["cause"], "package")
        self.assertEqual(by_id["run-rework-cause"]["outcome"], "rework")

    def test_record_stop_exits_2_when_worker_will_not_die(self):
        from agent_pipeline import worktree

        run_id, rec = self._dispatch_hang_run("LIVE-UNKILLABLE")
        wt, branch = Path(rec.worktree), rec.branch

        # The kill does not take: the run never settles inside the (short) settle window.
        with mock.patch("agent_pipeline.procs.kill_group", lambda *a, **k: None), \
                mock.patch.dict(os.environ, {"AP_STOP_SETTLE_S": "0.3"}):
            code, out, err = self._run_cli("record", run_id, "--outcome", "abandoned", "--stop")
        self.assertEqual(code, 2, out)
        self.assertEqual(len([ln for ln in err.splitlines() if ln.strip()]), 1, err)
        self.assertIn(run_id, err)
        self.assertEqual(out, "")

        self.assertTrue(wt.exists())
        self.assertTrue(worktree._branch_exists(self.repo, branch))
        untouched = state.load_run(self.repo, run_id)
        self.assertEqual(untouched.state, rec.state)
        self.assertIsNone(untouched.outcome)

        # Kill it for real so it doesn't leak into later tests.
        self.assertEqual(self._run_cli("record", run_id, "--outcome", "abandoned", "--stop")[0], 0)

    def _doctor(self, *argv, container=True, devices=None, blocked=False, providers=None):
        from agent_pipeline.commands import doctor as d
        dev = (lambda p: devices(str(p))) if devices else (lambda p: 1)
        rows = providers if providers is not None else [{"executor": "codex", "status": "ok", "action": "x", "ok": True}]
        with mock.patch.object(d.executors, "CODEX_SANDBOX_FILE", self.config_home / "codex-sandbox"), \
                mock.patch.object(d, "_in_container", return_value=container), \
                mock.patch.object(d, "_device", side_effect=dev), \
                mock.patch.object(d, "_userns_blocked", return_value=blocked) as ub, \
                mock.patch.object(d, "check_providers", return_value=rows), \
                mock.patch.object(d, "_cli_installed", return_value=True), \
                mock.patch.dict(os.environ, {"AP_STATE_HOME": "/st", "AP_WORKTREE_ROOT": "/wt", "HOME": "/st"}):
            code, out, err = self._run_cli("doctor", "--json", *argv)
        self.assertEqual(code, 0, err)
        return json.loads(out), ub

    def _warns(self, doc):
        return [f["text"] for f in doc["findings"] if f["state"] == "warn"]

    def test_doctor_container_not_detected(self):
        doc, ub = self._doctor("--quick", container=False)
        self.assertEqual(doc["container"], {"detected": False})
        self.assertEqual(self._warns(doc), [])
        ub.assert_not_called()

    def test_doctor_container_paths_on_root_device_warn(self):
        doc, _ = self._doctor("--quick")
        self.assertEqual(doc["container"], {"detected": True})
        w = self._warns(doc)
        self.assertEqual(len(w), 2)
        self.assertTrue(any("/st" in x and "lost on rebuild" in x for x in w))
        self.assertTrue(any("/wt" in x and "lost on rebuild" in x for x in w))
        self.assertTrue(doc["ok"])

    def test_doctor_container_paths_on_other_device_do_not_warn(self):
        doc, _ = self._doctor("--quick", devices=lambda p: 1 if p == "/" else 2)
        self.assertEqual(self._warns(doc), [])

    def test_doctor_container_sandbox_unavailable(self):
        doc, _ = self._doctor(blocked=True)
        row = next(p for p in doc["providers"] if p["executor"] == "codex")
        self.assertFalse(row["ok"])
        self.assertEqual(row["status"], "sandbox unavailable")
        self.assertIn("references/providers.md", row["action"])
        self.assertFalse(doc["ok"])

    def test_doctor_container_sandbox_override_keeps_codex_ok(self):
        with mock.patch.dict(os.environ, {"AP_CODEX_SANDBOX": "danger-full-access"}):
            doc, _ = self._doctor(blocked=True)
        self.assertTrue(next(p for p in doc["providers"] if p["executor"] == "codex")["ok"])

    def test_doctor_quick_skips_sandbox_check(self):
        doc, ub = self._doctor("--quick", blocked=True)
        ub.assert_not_called()
        self.assertNotIn("sandbox unavailable", [p["status"] for p in doc["providers"]])

    def test_record_treats_a_launching_run_with_no_supervisor_pid_as_live(self):
        launching = state.RunRecord(
            run_id="run-launching-1", item_id="LAUNCH-1", executor="qwen", model="qwen4-max",
            state="starting", started=time.time(), supervisor_pid=None,
        )
        state.save_run(self.repo, launching)

        code, out, err = self._run_cli("record", "run-launching-1", "--outcome", "abandoned")
        self.assertEqual(code, 2, out)
        self.assertIn("run-launching-1", err)
        self.assertIn("--stop", err)
        unchanged = state.load_run(self.repo, "run-launching-1")
        self.assertEqual(unchanged.state, "starting")
        self.assertIsNone(unchanged.outcome)

    def test_status_and_doctor_roles_object_and_segment(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\n[roles]\norchestrator = "claude"\n'
            'workers = ["claude"]\nreviewers = ["claude"]\n')
        code, out, err = self._run_cli("status", "--json")
        self.assertEqual(code, 0, err)
        r = json.loads(out)["roles"]
        self.assertEqual(r, {"orchestrator": "claude", "workers": ["claude"], "reviewers": ["claude"], "review_gaps": ["claude"]})
        txt = self._run_cli("status")[1]
        self.assertIn("roles=[orchestrator:claude workers:1 reviewers:1] review-gap:claude", txt)
        doc, _ = self._doctor("--quick")
        self.assertEqual(doc["roles"], r)
        self.assertIn("no reviewer from another provider for claude", self._warns(doc))
        self.assertTrue(doc["ok"])

    def test_status_segment_without_gap_or_table(self):
        (self.repo / ".agent-pipeline.toml").write_text('[project]\ntrunk = "trunk"\ngate = "true"\n')
        txt = self._run_cli("status")[1]
        self.assertRegex(txt, r"roles=\[orchestrator:none workers:\d+ reviewers:\d+\]")
        self.assertNotIn("review-gap", txt)

    def test_doctor_full_logged_out_reviewer_is_a_gap(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            '[project]\ntrunk = "trunk"\ngate = "true"\n[accounts]\nenabled = ["claude", "codex"]\n[roles]\nworkers = ["claude"]\nreviewers = ["codex"]\n')
        rows = [{"executor": "claude", "status": "ok", "action": "x", "ok": True},
                {"executor": "codex", "status": "logged out", "action": "x", "ok": False}]
        doc, _ = self._doctor(providers=rows)
        self.assertEqual(doc["roles"]["reviewers"], [])
        self.assertEqual(doc["roles"]["review_gaps"], ["claude"])


class DefaultErrorPrefixTests(HermeticTestCase):
    def test_default_error_prefix_is_aa(self):
        from agent_pipeline.commands.common import _fail, _run_guarded
        from agent_pipeline.config import ConfigError
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(_fail("boom", 3), 3)
        self.assertEqual(err.getvalue(), "aa: boom\n")

        def handler(_args):
            raise ConfigError("bad config")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = _run_guarded(handler, None)
        self.assertNotEqual(code, 0)
        self.assertEqual(err.getvalue(), "aa: bad config\n")
