"""1.8 upgrade safety: dev4 records and configuration keep loading and reading the same way.

Everything runs in a temporary repository with `HOME`, `AP_STATE_HOME`, `AP_CONFIG_HOME` and
`AP_WORKTREE_ROOT` pointed at throwaway directories. No migration may write into the source
checkout's ledgers or the user's caches.
"""
import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state
from agent_pipeline.config import load_config
from agent_pipeline.selection import roles
from agent_pipeline.selection.catalogue import load_catalogue
from tests.helpers import HermeticTestCase, copy_repo, git

DEV4_CONFIG = """[accounts]
enabled = ["claude", "qwen"]

[models]
allow_metered = false
default_class = "medium"

[limits]
max_parallel = 2
quota_backoff_s = 600

[project]
trunk = "trunk"
gate = "true"
never_send = ["secrets/"]

[quota.claude]
windows = ["5h", "weekly"]
reserve_for_orchestrator = false
"""
T0 = 1796000000.0


def _dev4_record(run_id, **over):
    """A run record as dev4 wrote it: no role, reviews, independent, lane or reason keys, plus
    a key later versions never heard of."""
    rec = {
        "run_id": run_id, "item_id": run_id.upper(), "executor": "claude", "model": "sonnet", "account": "claude",
        "cls": "medium", "worktree": "", "branch": "", "base_sha": "", "brief_path": "", "started": T0,
        "deadline": T0 + 60, "pid": None, "pgid": None, "supervisor_pid": None, "state": "exited",
        "exit_code": 0, "outcome": None, "snapshot": None, "session_id": None, "usage": None, "report": "done",
        "attempt": 1, "notes": [], "ended": T0 + 30, "effort": "medium", "legacy_dev4_only": {"x": 1},
    }
    rec.update(over)
    return rec


def _ev(event, run_id, ts, **extra):
    return {"event": event, "run_id": run_id, "ts": ts, **extra}


class Ap18UpgradeTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory(prefix="ap-upgrade-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)
        self.repo = copy_repo(self.tmp, name="repo")
        (self.repo / ".agent-pipeline.toml").write_text(DEV4_CONFIG)

    def tearDown(self):
        # Nothing may have written into the real home; state lives only under the temp tree.
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), self.home_entries)
        super().tearDown()

    home_entries: list = []

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _json(self, *argv):
        code, out, err = self._cli(*argv)
        self.assertEqual(code, 0, err)
        return json.loads(out.strip().splitlines()[-1])

    def _seed(self, records, events, torn=""):
        for rec in records:
            path = state.runs_dir(self.repo) / f"{rec['run_id']}.json"
            path.write_text(json.dumps(rec, indent=2))
        lines = [json.dumps(e) for e in events]
        (state.state_dir(self.repo) / "runs.jsonl").write_text("\n".join(lines) + "\n" + torn)

    def _ledger_events(self):
        # dev4 lines: version 1, no role, lane, reason or basis fields.
        return [
            _ev("attempt", "r-old", T0 + 30, v=1, item_id="R-OLD", executor="claude", model="sonnet", effort="medium",
                cls="medium", attempt=1, wall_s=30.0, tokens={"input": 100, "output": 50}),
            _ev("outcome", "r-old", T0 + 90, v=1, outcome="landed"),
            _ev("attempt", "r-new", T0 + 130, v=1, item_id="R-NEW", executor="claude", model="sonnet", effort="medium",
                cls="medium", attempt=1, wall_s=30.0, tokens={"input": 100, "output": 50}),
            _ev("outcome", "r-new", T0 + 190, v=1, outcome="frobnicated"),
        ]

    def test_dev4_config_loads_without_roles_and_routes_as_before(self):
        cfg = load_config(self.repo)
        self.assertEqual((cfg.roles.orchestrator, cfg.roles.workers, cfg.roles.reviewers), (None, None, None))
        self.assertEqual(cfg.limits.max_parallel, 2)
        cat = load_catalogue()
        self.assertEqual(roles.pool(cfg, cat, "worker"), roles.pool(cfg, cat, "reviewer"))
        before = self._json("models", "recommend", "--class", "medium", "--json")
        # The same routing with an explicit pool of every routable model changes nothing.
        pool = sorted(roles.pool(cfg, cat, "worker"))
        (self.repo / ".agent-pipeline.toml").write_text(
            DEV4_CONFIG + "\n[roles]\nworkers = [" + ", ".join(json.dumps(k) for k in pool) + "]\n")
        self.assertEqual(load_config(self.repo).roles.workers, pool)
        self.assertEqual(self._json("models", "recommend", "--class", "medium", "--json"), before)

    def test_state_is_written_only_under_the_temporary_state_home(self):
        self._seed([_dev4_record("r-exited")], self._ledger_events())
        self._json("status", "--json")
        self._json("stats", "--runs", "--json")
        self._json("wait", "r-exited")
        common = state.git_common_dir(self.repo).resolve()
        self.assertTrue(common.is_relative_to(self.tmp.resolve()), common)
        sdir = state.state_dir(self.repo)
        self.assertTrue(sdir.resolve().is_relative_to(self.tmp.resolve()), sdir)
        runs = sorted(p.name for p in state.runs_dir(self.repo).iterdir())
        self.assertIn("r-exited.json", runs)
        self.assertTrue((sdir / "runs.jsonl").read_text().strip())
        entries = sorted(p.name for p in sdir.iterdir())
        self.assertTrue(entries, entries)

    def test_config_with_roles_table_loads(self):
        (self.repo / ".agent-pipeline.toml").write_text(
            DEV4_CONFIG + '\n[roles]\norchestrator = "claude"\nworkers = ["qwen"]\nreviewers = ["claude"]\n')
        cfg = load_config(self.repo)
        self.assertEqual((cfg.roles.orchestrator, cfg.roles.workers, cfg.roles.reviewers),
                         ("claude", ["qwen"], ["claude"]))

    def test_stats_reads_old_keys_and_unknown_outcome(self):
        self._seed([], self._ledger_events(), torn='{"event": "attempt", "run_id"')
        payload = self._json("stats", "--runs", "--json")
        rows = {r["run_id"]: r for r in payload["runs"]}
        self.assertEqual(rows["r-old"]["outcome"], "landed")
        self.assertEqual(rows["r-new"]["outcome"], "frobnicated")
        self.assertEqual(rows["r-old"]["tokens"], 150)
        sonnet = next(row for row in payload["models"]["by_class"]["medium"] if row["model"] == "sonnet")
        # Old runs carry no lane or basis: lane "none", router. An unknown outcome is not a landing.
        self.assertEqual(sonnet["by_lane"], {"none": {"runs": 2, "landed": 1}})
        self.assertEqual(sonnet["overrides"]["manual"], {"runs": 0, "landed": 0})
        self.assertEqual(sonnet["overrides"]["router"], {"runs": 2, "landed": 1})
        code, out, err = self._cli("stats")
        self.assertEqual(code, 0, err)
        self.assertIn("lanes (runs/landed): none 2/1", out)

    def test_status_reads_dev4_record_and_keeps_unknown_state_pending(self):
        records = [_dev4_record("r-exited"), _dev4_record("r-odd", state="somethingnew", item_id="ODD")]
        self._seed(records, self._ledger_events())
        before = {r["run_id"]: (state.runs_dir(self.repo) / f"{r['run_id']}.json").read_bytes() for r in records}
        payload = self._json("status", "--json")
        self.assertEqual(payload["in_flight"], [])
        self.assertEqual(sorted(r["run_id"] for r in payload["pending_record"]), ["r-exited", "r-odd"])
        code, out, err = self._cli("status")
        self.assertEqual(code, 0, err)
        # status only reads: the records are byte for byte what dev4 wrote.
        for rid, data in before.items():
            self.assertEqual((state.runs_dir(self.repo) / f"{rid}.json").read_bytes(), data)
        rec = state.load_run(self.repo, "r-odd")
        self.assertEqual((rec.role, rec.reviews, rec.independent, rec.lane, rec.reason),
                         ("worker", None, None, None, None))

    def test_wait_settles_dev4_record_with_unknown_outcome(self):
        self._seed([_dev4_record("r-wait", outcome="frobnicated")], [])
        payload = self._json("wait", "r-wait")
        self.assertEqual(payload["run_id"], "r-wait")
        self.assertEqual(payload["status"], "frobnicated")
        self.assertEqual(payload["snapshot_absent"], "no_worktree")
        self.assertEqual(payload["report"], "done")
        self.assertNotIn("role", payload)  # a worker run: no reviewer fields
        self.assertEqual(payload["diff_stat"]["files"], 0)
        # An unknown record field is dropped on load, never an error.
        self.assertFalse(hasattr(state.load_run(self.repo, "r-wait"), "legacy_dev4_only"))

    def test_wait_pool_reports_dev4_exited_run_once(self):
        self._seed([_dev4_record("r-pool")], [])
        first = self._json("wait", "--next", "--timeout", "5")
        self.assertEqual(first["run_id"], "r-pool")
        code, out, _ = self._cli("wait", "--next", "--timeout", "1")
        self.assertEqual(code, 3)  # idle: nothing left to report
        self.assertEqual(json.loads(out)["status"], "idle")

    def _plugin_registry(self, installed_version):
        plugin = self.tmp / "plugin-cache"
        (plugin / ".claude-plugin").mkdir(parents=True)
        (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": installed_version}))
        reg = self.home / ".claude" / "plugins" / "installed_plugins.json"
        reg.parent.mkdir(parents=True)
        reg.write_text(json.dumps({"plugins": {"agent-pipeline@agent-pipeline-local": [
            {"scope": "user", "installPath": str(plugin), "version": installed_version}]}}))
        self.home_entries = [".claude"]
        return reg

    def _quick_doctor(self):
        payload = self._json("doctor", "--quick", "--json")
        return payload, [f["text"] for f in payload["findings"]]

    def test_quick_doctor_stale_and_matching_plugin_cache(self):
        from agent_pipeline import __version__
        reg = self._plugin_registry("1.0.0")
        reg_bytes = reg.read_bytes()
        payload, texts = self._quick_doctor()
        self.assertTrue(all(p["ok"] for p in payload["providers"]), payload["providers"])  # unconfigured: no CLI-missing failures
        self.assertTrue({"claude", "codex", "agy", "qwen"} <= {p["executor"] for p in payload["providers"]})
        self.assertTrue(any("differ from aa CLI" in t and "1.0.0" in t for t in texts), texts)
        (self.tmp / "plugin-cache" / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": __version__}))
        payload, texts = self._quick_doctor()
        self.assertFalse(any("differ from aa CLI" in t for t in texts), texts)
        self.assertEqual(reg.read_bytes(), reg_bytes)  # the cache registry is only read

    def test_quick_doctor_on_clean_non_python_project(self):
        project = self.tmp / "web"
        project.mkdir()
        git(project, "init", "-q", "-b", "main")
        (project / "package.json").write_text(json.dumps({"scripts": {"test": "node --test"}}))
        (project / "index.js").write_text("console.log('hi')\n")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(project), "doctor", "--quick", "--json"])
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["has_config"])
        self.assertEqual(payload["detected_gate"], "npm test")
        self.assertTrue(payload["needs_onboarding"])
        self.assertEqual(payload["problems"], [])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(project), "init", "--trunk", "main", "--json"])
        self.assertEqual(code, 0, err.getvalue())
        cfg = load_config(project)
        self.assertEqual((cfg.trunk, cfg.project.gate), ("main", "npm test"))
        self.assertEqual(sorted(p.name for p in project.iterdir() if p.name != ".git"),
                         [".agent-pipeline.toml", "index.js", "package.json"])

    def test_doctor_flags_plugin_cache_built_from_older_plugin_files(self):
        """Same version string, but skills changed since the cached commit: doctor says so."""
        from agent_pipeline import __version__
        from agent_pipeline.commands import doctor as doctor_mod
        root = self.tmp / "ap-root"
        (root / "agent_pipeline" / "commands").mkdir(parents=True)
        (root / "skills").mkdir()
        (root / "skills" / "s.md").write_text("one")
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.email", "t@example.invalid")
        git(root, "config", "user.name", "t")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "a")
        sha = git(root, "rev-parse", "HEAD")
        reg = self._plugin_registry(__version__)
        data = json.loads(reg.read_text())
        data["plugins"]["agent-pipeline@agent-pipeline-local"][0]["gitCommitSha"] = sha
        reg.write_text(json.dumps(data))
        fake = str(root / "agent_pipeline" / "commands" / "doctor.py")
        with mock.patch.object(doctor_mod, "__file__", fake):
            quiet = doctor_mod._check_installed_skills(self.repo)              # nothing changed yet
            self.assertIn("legacy", quiet.text)                                # only the migration notice
            self.assertIn("to migrate to", quiet.text)
            self.assertNotIn("plugin files have changed", quiet.text)
            (root / "skills" / "s.md").write_text("two")
            git(root, "commit", "-q", "-am", "b")
            finding = doctor_mod._check_installed_skills(self.repo)
            self.assertIn("plugin files have changed", finding.text)
            (root / "unrelated.txt").write_text("x")                           # non-plugin change is quiet
            git(root, "checkout", "-q", sha, "--", "skills")
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "c")
            quiet = doctor_mod._check_installed_skills(self.repo)
            self.assertNotIn("plugin files have changed", quiet.text)          # non-plugin change stays quiet
            self.assertIn("to migrate to", quiet.text)

    def test_doctor_flags_folder_marketplace_missing_here(self):
        from agent_pipeline.commands import doctor as doctor_mod
        known = self.home / ".claude" / "plugins" / "known_marketplaces.json"
        known.parent.mkdir(parents=True)
        self.home_entries = [".claude"]

        def write(src):
            known.write_text(json.dumps({"agent-pipeline-local": {"source": src}}))
        write({"source": "directory", "path": str(self.tmp / "no-such-folder")})
        self.assertIn("does not exist here", doctor_mod._check_marketplace_path().text)
        write({"source": "directory", "path": str(self.tmp)})
        self.assertIsNone(doctor_mod._check_marketplace_path())
        write({"source": "github", "repo": "o/r"})
        self.assertIsNone(doctor_mod._check_marketplace_path())
        known.write_text("not json")
        self.assertIsNone(doctor_mod._check_marketplace_path())
