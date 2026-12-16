"""Tests for standalone, filtered worker repositories."""
import contextlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state, supervisor, worktree
from agent_pipeline.commands import wait as wait_mod
from agent_pipeline.config import ConfigError, load_config
from agent_pipeline.state import git_common_dir
from tests.helpers import HermeticTestCase, copy_repo, git


def _poll_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (value := predicate()):
            return value
        time.sleep(interval)
    return predicate()


def _is_dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    except OSError:
        return False
    return out.startswith("Z")


class WallTests(HermeticTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        self.config = self.repo / ".agent-pipeline.toml"

    def wall_config(self, rules='[".env", "secrets/"]', extra=""):
        self.config.write_text(
            f'[project]\ntrunk = "trunk"\nnever_send_mode = "wall"\nnever_send = {rules}\n{extra}'
        )
        return load_config(self.repo)

    def test_mode_defaults_to_sparse_and_accepts_explicit_values(self):
        self.assertEqual(load_config(self.repo).project.never_send_mode, "sparse")
        for mode in ("sparse", "wall"):
            with self.subTest(mode=mode):
                self.config.write_text(f'[project]\nnever_send_mode = "{mode}"\n')
                self.assertEqual(load_config(self.repo).project.never_send_mode, mode)

    def test_invalid_mode_is_a_config_error_and_cli_exit_2(self):
        for value in ('"unknown"', "true", "[]"):
            with self.subTest(value=value):
                self.config.write_text(f"[project]\nnever_send_mode = {value}\n")
                with self.assertRaisesRegex(ConfigError, r"project\.never_send_mode.*sparse.*wall"):
                    load_config(self.repo)
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(cli.main(["--repo", str(self.repo), "models", "list"]), 2)
                self.assertIn("project.never_send_mode", err.getvalue())

    def test_wall_contains_only_the_filtered_tree_and_records_its_base(self):
        cfg = self.wall_config()
        withheld = (".env", "secrets/k", "sub/.env")
        for rel in (*withheld, "sub/public", "nested/secrets/key\nname"):
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"unique contents for {rel}\n")
        git(self.repo, "add", "-f", "--", ".")
        git(self.repo, "commit", "-qm", "worker fixture")
        base = git(self.repo, "rev-parse", "HEAD")
        paths = git(self.repo, "ls-tree", "-rz", "--name-only", base).split("\0")[:-1]
        withheld = (*withheld, "nested/secrets/key\nname")
        blobs = {git(self.repo, "rev-parse", f"{base}:{rel}") for rel in withheld}

        worker, real_base = worktree.create(self.repo, cfg, "run-wall", base=base)
        branch = worktree.branch_for("run-wall")
        self.addCleanup(worktree.remove, self.repo, worker, branch)
        self.assertEqual(real_base, base)
        self.assertEqual(git(worker, "branch", "--show-current"), branch)
        self.assertEqual(git(self.repo, "branch", "--list", branch), "")
        self.assertCountEqual(
            git(worker, "ls-tree", "-rz", "--name-only", "HEAD").split("\0")[:-1],
            set(paths) - set(withheld),
        )
        for rel in withheld:
            self.assertFalse((worker / rel).exists())
        with self.assertRaises(subprocess.CalledProcessError):
            git(worker, "show", "HEAD:secrets/k")
        git(worker, "sparse-checkout", "disable")
        for rel in withheld:
            self.assertFalse((worker / rel).exists())
        objects = git(worker, "cat-file", "--batch-all-objects", "--batch-check")
        self.assertTrue(blobs.isdisjoint(row.split()[0] for row in objects.splitlines()))
        admin = worker / ".git"
        self.assertTrue(admin.is_dir())
        self.assertFalse((admin / "objects/info/alternates").exists())
        self.assertEqual(git(worker, "remote"), "")
        for path in admin.rglob("*"):
            if path.is_file() and path.relative_to(admin).parts[0] != "objects":
                self.assertNotIn(os.fsencode(self.repo), path.read_bytes(), str(path))
        filtered = git(worker, "rev-parse", "HEAD")
        self.assertEqual(git(worker, "rev-list", "HEAD"), filtered)
        recorded_base, recorded_filtered, recorded_paths = worktree.wall_info(self.repo, "run-wall")
        self.assertEqual((recorded_base, recorded_filtered), (base, filtered))
        self.assertCountEqual(recorded_paths.split(b"\0"), [b"", *map(os.fsencode, withheld)])
        record = git_common_dir(self.repo) / "agent-pipeline/wall/run-wall"
        self.assertTrue(record.is_dir())
        other_root = self.worktree_root / "other"
        self.config.write_text('[project]\nnever_send_mode = "sparse"\n')
        with self.assertRaises(worktree.WorktreeExists):
            worktree.create(self.repo, load_config(self.repo), "run-wall", root=other_root)
        worktree.remove(self.repo, worker, branch)
        self.assertFalse(worker.exists())
        self.assertFalse(record.exists())
        self.assertIsNone(worktree.wall_info(self.repo, "run-wall"))

    def test_wall_preflight_handles_non_utf8_tree_entry(self):
        entry = b"100644 blob " + b"a" * 40 + b"\tdata-\xff.txt\0"
        result = subprocess.CompletedProcess([], 0, stdout=entry, stderr=b"")
        error = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte")
        with mock.patch.object(worktree.subprocess, "run", return_value=result), \
             mock.patch.object(worktree, "_git", side_effect=error):
            self.assertIsNone(worktree._wall_unsupported(self.repo, "base"))

    def test_wall_creation_with_non_utf8_filename(self):
        name = os.fsencode(self.repo) + b"/data-\xff.txt"
        try:
            with open(name, "wb") as f:
                f.write(b"ordinary file\n")
        except OSError as exc:
            self.skipTest(f"filesystem refused non-UTF-8 filename: {exc}")
        subprocess.run([b"git", b"-C", os.fsencode(self.repo), b"add", b"--", b"data-\xff.txt"], check=True)
        git(self.repo, "commit", "-qm", "non-UTF-8 filename")
        worker, _ = worktree.create(self.repo, self.wall_config(), "non-utf8")
        self.addCleanup(worktree.remove, self.repo, worker, "task/non-utf8")
        self.assertTrue(os.path.isfile(os.fsencode(worker) + b"/data-\xff.txt"))

    def test_wall_return_requires_readable_patterns_record(self):
        for condition in ("missing", "unreadable"):
            for existing in (False, True):
                with self.subTest(condition=condition, existing=existing):
                    ident = f"patterns-{condition}-{existing}"
                    worker, base = worktree.create(self.repo, self.wall_config(), ident)
                    branch = worktree.branch_for(ident)
                    self.addCleanup(worktree.remove, self.repo, worker, branch)
                    if existing:
                        git(self.repo, "branch", branch, base)
                    record = git_common_dir(self.repo) / "agent-pipeline/wall" / ident / "patterns"
                    record.unlink()
                    if condition == "unreadable":
                        record.mkdir()
                    (worker / ".env").write_text("new secret\n")
                    with self.assertRaisesRegex(RuntimeError, "recreate.*wall worker") as error:
                        worktree.snapshot(worker, "snapshot", repo=self.repo)
                    self.assertEqual(len(str(error.exception).splitlines()), 1)
                    self.assertEqual(worktree._branch_exists(self.repo, branch), existing)
                    if existing:
                        self.assertEqual(git(self.repo, "rev-parse", branch), base)

    def test_wall_return_accepts_empty_patterns_record(self):
        worker, _ = worktree.create(self.repo, self.wall_config(), "empty-pattern-record")
        branch = worktree.branch_for("empty-pattern-record")
        self.addCleanup(worktree.remove, self.repo, worker, branch)
        record = git_common_dir(self.repo) / "agent-pipeline/wall/empty-pattern-record/patterns"
        record.write_text("")
        (worker / ".env").write_text("allowed\n")
        self.assertIsNotNone(worktree.snapshot(worker, "snapshot", repo=self.repo))
        self.assertEqual(git(self.repo, "show", f"{branch}:.env"), "allowed")

    def test_wall_with_no_rules_is_a_linked_worktree(self):
        worker, base = worktree.create(self.repo, self.wall_config("[]"), "empty-rules")
        self.addCleanup(worktree.remove, self.repo, worker, "task/empty-rules")
        self.assertTrue((worker / ".git").is_file())
        self.assertEqual(git(worker, "rev-parse", "HEAD"), base)
        self.assertIsNone(worktree.wall_info(self.repo, "empty-rules"))

    def test_wall_with_no_matches_still_runs_setup_in_the_worker(self):
        script = (
            "import sys; from pathlib import Path; "
            "Path('setup-args').write_text(chr(10).join(sys.argv[1:]))"
        )
        setup = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)} {{id}} {{path}} {{repo}} {{common_dir}}"
        cfg = self.wall_config(extra=f"worktree_setup = {json.dumps(setup)}\n")
        worker, _ = worktree.create(self.repo, cfg, "no-matches")
        self.addCleanup(worktree.remove, self.repo, worker, "task/no-matches")
        self.assertTrue((worker / ".git").is_dir())
        self.assertEqual(worktree.wall_info(self.repo, "no-matches")[2], b"")
        self.assertEqual(
            (worker / "setup-args").read_text().splitlines(),
            ["no-matches", str(worker), str(self.repo), str(self.repo / ".git")],
        )

    def test_wall_refuses_existing_directory_or_branch(self):
        cfg = self.wall_config()
        existing = self.worktree_root / "existing-directory"
        existing.mkdir(parents=True)
        marker = existing / "keep"
        marker.touch()
        git(self.repo, "branch", "task/existing-branch")
        for ident in ("existing-directory", "existing-branch"):
            with self.subTest(ident=ident), self.assertRaises(worktree.WorktreeExists):
                worktree.create(self.repo, cfg, ident)
        self.assertTrue(marker.is_file())
        self.assertEqual(git(self.repo, "rev-parse", "task/existing-branch"), git(self.repo, "rev-parse", "HEAD"))

    def test_wall_cleans_up_when_setup_fails(self):
        cfg = self.wall_config(extra='worktree_setup = "false"\n')
        with self.assertRaises(worktree.SetupFailed):
            worktree.create(self.repo, cfg, "setup-fails")
        self.assertFalse((self.worktree_root / "setup-fails").exists())
        self.assertIsNone(worktree.wall_info(self.repo, "setup-fails"))

    def test_wall_uses_only_never_send_rules_to_filter_base_paths(self):
        cfg = self.wall_config()
        (self.repo / ".gitignore").write_text("*.log\n")
        (self.repo / ".git/info/exclude").write_text("keep.txt\n")
        for name in ("keep.log", "keep.txt", "keep.md"):
            (self.repo / name).write_text(f"contents for {name}\n")
        git(self.repo, "add", "-f", "--", ".gitignore", "keep.log", "keep.txt", "keep.md")
        git(self.repo, "commit", "-qm", "force-add ignored files")
        (self.repo / ".gitignore").write_text("*.log\nkeep.md\n")

        worker, _ = worktree.create(self.repo, cfg, "ignore-sources")
        self.addCleanup(worktree.remove, self.repo, worker, "task/ignore-sources")
        for name in ("keep.log", "keep.txt", "keep.md"):
            with self.subTest(name=name):
                self.assertTrue((worker / name).is_file(), name)

    def test_wall_ignores_whitespace_only_patterns(self):
        cfg = self.wall_config(json.dumps(["\t", ".env"]))
        (self.repo / "\t").write_text("retain the file with a tab for its name\n")
        (self.repo / ".env").write_text("withhold this file\n")
        git(self.repo, "add", "-f", "--", "\t", ".env")
        git(self.repo, "commit", "-qm", "whitespace pattern fixture")

        worker, _ = worktree.create(self.repo, cfg, "blank-pattern")
        self.addCleanup(worktree.remove, self.repo, worker, "task/blank-pattern")
        self.assertTrue((worker / "\t").is_file())
        self.assertFalse((worker / ".env").exists())

    def test_wall_allows_a_blob_shared_by_retained_and_withheld_paths(self):
        cfg = self.wall_config()
        for name in (".env", "public"):
            (self.repo / name).write_text("same blob\n")
        (self.repo / "secrets").mkdir()
        (self.repo / "secrets/k").write_text("withheld-only blob\n")
        git(self.repo, "add", "-f", "--", ".env", "public", "secrets/k")
        git(self.repo, "commit", "-qm", "shared blob")

        worker, base = worktree.create(self.repo, cfg, "shared-blob")
        self.addCleanup(worktree.remove, self.repo, worker, "task/shared-blob")
        self.assertFalse((worker / ".env").exists())
        self.assertFalse((worker / "secrets/k").exists())
        with self.assertRaises(subprocess.CalledProcessError):
            git(worker, "show", "HEAD:.env")
        shared = git(self.repo, "rev-parse", f"{base}:.env")
        withheld_only = git(self.repo, "rev-parse", f"{base}:secrets/k")
        self.assertEqual(git(worker, "rev-parse", "HEAD:public"), shared)
        objects = git(worker, "cat-file", "--batch-all-objects", "--batch-check")
        blob_ids = {row.split()[0] for row in objects.splitlines()}
        self.assertIn(shared, blob_ids)
        self.assertNotIn(withheld_only, blob_ids)

    def test_wall_cleans_up_when_checkout_fails(self):
        cfg = self.wall_config()
        real_git = worktree._git

        def fail_checkout(repo, *args, **kwargs):
            if args[0] == "checkout":
                raise RuntimeError("simulated checkout failure")
            return real_git(repo, *args, **kwargs)

        with mock.patch.object(worktree, "_git", side_effect=fail_checkout):
            with self.assertRaisesRegex(RuntimeError, "simulated checkout failure"):
                worktree.create(self.repo, cfg, "checkout-fails")
        self.assertFalse((self.worktree_root / "checkout-fails").exists())
        self.assertIsNone(worktree.wall_info(self.repo, "checkout-fails"))

    # --- part 2: the worker's edits come back as task/<run_id> -----------------

    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def _fake_worker(self, name: str, body: str) -> Path:
        script = self.state_home / name
        script.write_text(f"#!{sys.executable}\nimport json\n{body}\n")
        script.chmod(0o755)
        return script

    def _seed_withheld(self) -> str:
        (self.repo / ".env").write_text("SECRET=base\n")
        (self.repo / "secrets").mkdir(exist_ok=True)
        (self.repo / "secrets" / "k").write_text("base secret\n")
        git(self.repo, "add", "-f", "--", ".env", "secrets/k")
        git(self.repo, "commit", "-qm", "wall base fixture")
        return git(self.repo, "rev-parse", "HEAD")

    def test_wall_end_to_end_run_wait_merge_and_record_landed(self):
        self.wall_config()
        (self.repo / "app.py").write_text("x = 1\n")
        git(self.repo, "add", "-f", "--", "app.py")
        git(self.repo, "commit", "-qm", "add app")
        base = self._seed_withheld()
        worker = self._fake_worker("wall-e2e", (
            "open('app.py', 'w').write('x = 2\\n')\n"
            "open('new.py', 'w').write('ok = True\\n')\n"
            "print(json.dumps({'type':'result','subtype':'success','is_error':False,'num_turns':1,"
            "'result':'done','session_id':'s1','usage':{'input_tokens':200,'output_tokens':50,'total_tokens':250}}), flush=True)"
        ))
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(worker)}):
            code, out, err = self._run_cli("run", "Do work", "--model", "qwen4-max", "--task-class", "small")
            self.assertEqual(code, 0, err)
            run_id = json.loads(out)["run_id"]
            wt_path = Path(json.loads(out)["worktree_path"])
            code_w, out_w, err_w = self._run_cli("wait", run_id, "--poll", "0.05")
            self.assertEqual(code_w, 0, err_w)
            wait_res = json.loads(out_w)

        branch = worktree.branch_for(run_id)
        self.assertEqual(wait_res["status"], "ok")
        self.assertTrue(worktree._branch_exists(self.repo, branch))
        self.assertEqual(git(self.repo, "rev-parse", f"{branch}^"), base)
        numstat = git(self.repo, "diff", "--numstat", base, branch)
        changed = {line.split("\t")[2] for line in numstat.splitlines() if line}
        self.assertEqual(changed, {"app.py", "new.py"})
        self.assertEqual(git(self.repo, "show", f"{branch}:.env"), "SECRET=base")
        self.assertEqual(git(self.repo, "show", f"{branch}:secrets/k"), "base secret")
        self.assertEqual(set(wait_res["diff_stat"]), {"files", "insertions", "deletions", "paths"})
        self.assertEqual(wait_res["diff_stat"]["files"], 2)
        self.assertEqual(sorted(wait_res["diff_stat"]["paths"]), ["app.py", "new.py"])

        git(self.repo, "merge", "--squash", branch)
        git(self.repo, "commit", "-qm", "squash land")

        code_rec, out_rec, err_rec = self._run_cli("record", run_id, "--outcome", "landed", "--json")
        self.assertEqual(code_rec, 0, err_rec)
        self.assertTrue(json.loads(out_rec)["cleaned"])
        self.assertFalse(wt_path.exists())
        self.assertIsNone(worktree.wall_info(self.repo, run_id))
        self.assertFalse(worktree._branch_exists(self.repo, branch))

    def test_wall_return_kinds_and_no_main_pointer_in_worker(self):
        cfg = self.wall_config()
        for rel, content in {"keep.txt": "original\n", "gone.txt": "bye\n", "old.txt": "rename me\n"}.items():
            (self.repo / rel).write_text(content)
        git(self.repo, "add", "-f", "--", "keep.txt", "gone.txt", "old.txt")
        git(self.repo, "commit", "-qm", "kinds fixture")
        base = self._seed_withheld()
        worker, _ = worktree.create(self.repo, cfg, "run-kinds", base=base)
        branch = worktree.branch_for("run-kinds")
        self.addCleanup(worktree.remove, self.repo, worker, branch)

        (worker / "keep.txt").write_text("modified\n")
        (worker / "added.txt").write_text("new\n")
        (worker / "gone.txt").unlink()
        (worker / "old.txt").rename(worker / "renamed.txt")
        (worker / ".env").write_text("worker secret\n")  # re-created withheld path: dropped on return

        snap = worktree.snapshot(worker, "ap: snapshot run-kinds", repo=self.repo)
        self.assertIsNotNone(snap)
        self.assertTrue(worktree._branch_exists(self.repo, branch))
        self.assertEqual(git(self.repo, "rev-parse", branch), snap)
        self.assertEqual(git(self.repo, "rev-parse", f"{branch}^"), base)
        self.assertEqual(git(self.repo, "show", f"{branch}:keep.txt"), "modified")
        self.assertEqual(git(self.repo, "show", f"{branch}:added.txt"), "new")
        self.assertEqual(git(self.repo, "show", f"{branch}:renamed.txt"), "rename me")
        for gone in ("gone.txt", "old.txt"):
            with self.assertRaises(subprocess.CalledProcessError):
                git(self.repo, "show", f"{branch}:{gone}")
        self.assertEqual(git(self.repo, "show", f"{branch}:.env"), "SECRET=base")
        self.assertEqual(git(self.repo, "show", f"{branch}:secrets/k"), "base secret")
        ds = worktree.diff_stat(worker, base, repo=self.repo)
        self.assertIn("added.txt", ds["paths"])
        self.assertIn("keep.txt", ds["paths"])
        self.assertNotIn(".env", ds["paths"])
        self.assertNotIn("secrets/k", ds["paths"])

        admin = worker / ".git"
        self.assertTrue(admin.is_dir())
        self.assertFalse((admin / "objects/info/alternates").exists())
        self.assertEqual(git(worker, "remote"), "")
        for path in admin.rglob("*"):
            if path.is_file() and path.relative_to(admin).parts[0] != "objects":
                self.assertNotIn(os.fsencode(self.repo), path.read_bytes(), str(path))

    def test_wall_rework_keeps_branch_and_second_run_bases_on_it(self):
        self.wall_config()
        base = self._seed_withheld()
        worker = self._fake_worker("wall-rework", (
            "from pathlib import Path\n"
            "if Path('round1.txt').exists():\n"
            "    Path('round2.txt').write_text('saw round1\\n')\n"
            "else:\n"
            "    Path('round1.txt').write_text('from round1\\n')\n"
            "print(json.dumps({'type':'result','subtype':'success','is_error':False,'num_turns':1,"
            "'result':'done','session_id':'s1','usage':{'input_tokens':100,'output_tokens':20,'total_tokens':120}}), flush=True)"
        ))
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(worker)}):
            c1, o1, e1 = self._run_cli("run", "First pass", "--item", "F-wall", "--model", "qwen4-max")
            self.assertEqual(c1, 0, e1)
            r1 = json.loads(o1)
            r1_id, r1_wt = r1["run_id"], Path(r1["worktree_path"])
            self.assertEqual(self._run_cli("wait", "F-wall", "--poll", "0.05")[0], 0)
            r1_branch = worktree.branch_for(r1_id)
            r1_tip = git(self.repo, "rev-parse", r1_branch)

            cr, or_, er = self._run_cli("record", "F-wall", "--outcome", "rework", "--cause", "model", "--notes", "fix gap", "--json")
            self.assertEqual(cr, 0, er)
            self.assertTrue(json.loads(or_)["cleaned"])
            self.assertFalse(r1_wt.exists())
            self.assertTrue(worktree._branch_exists(self.repo, r1_branch))
            self.assertIsNone(worktree.wall_info(self.repo, r1_id))

            c2, o2, e2 = self._run_cli("run", "First pass", "--item", "F-wall", "--model", "qwen4-max", "--notes", "FAILURE: gap")
            self.assertEqual(c2, 0, e2)
            r2 = json.loads(o2)
            r2_id, r2_wt = r2["run_id"], Path(r2["worktree_path"])
            self.assertEqual(r2["base"], r1_branch)
            self.assertEqual(r2["attempt"], 2)
            self.assertFalse((r2_wt / ".env").exists())
            self.assertFalse((r2_wt / "secrets" / "k").exists())
            self.assertTrue((r2_wt / "round1.txt").is_file())
            cw2, ow2, ew2 = self._run_cli("wait", "F-wall", "--poll", "0.05")
            self.assertEqual(cw2, 0, ew2)
            self.assertEqual(json.loads(ow2)["diff_stat"]["paths"], ["round2.txt"])

        r2_branch = worktree.branch_for(r2_id)
        self.assertEqual(git(self.repo, "rev-parse", f"{r2_branch}^"), r1_tip)
        self.assertEqual({ln.split("\t")[2] for ln in git(self.repo, "diff", "--numstat", r1_tip, r2_branch).splitlines() if ln},
                         {"round2.txt"})
        self.assertEqual(git(self.repo, "show", f"{r2_branch}:.env"), "SECRET=base")

        cl, ol, el = self._run_cli("record", "F-wall", "--outcome", "landed", "--json")
        self.assertEqual(cl, 0, el)
        self.assertTrue(json.loads(ol)["cleaned"])
        self.assertFalse(r2_wt.exists())
        self.assertFalse(worktree._branch_exists(self.repo, r2_branch))
        self.assertFalse(worktree._branch_exists(self.repo, r1_branch))

    def test_wall_sigterm_snapshot_returns_edits_and_excludes_gate_written(self):
        cfg = self.wall_config(extra='gate_written = ["gate.out"]\n')
        base = self._seed_withheld()
        wt, base_sha = worktree.create(self.repo, cfg, "run-wall-sig")
        branch = worktree.branch_for("run-wall-sig")
        self.addCleanup(worktree.remove, self.repo, wt, branch)
        brief = state.state_dir(self.repo) / "briefs" / "run-wall-sig.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("do work")
        fake = self.repo.parent / "fake_wall_sig.py"
        fake.write_text(
            f"#!{sys.executable}\nimport pathlib, time\n"
            "pathlib.Path('partial.txt').write_text('partial work\\n')\n"
            "pathlib.Path('gate.out').write_text('artifact\\n')\n"
            "time.sleep(60)\n"
        )
        fake.chmod(0o755)
        rec = state.RunRecord(
            run_id="run-wall-sig", item_id="item-wall-sig", executor="qwen", model="qwen4-max",
            account="qwen", cls="small", worktree=str(wt), branch=branch, base_sha=base_sha,
            brief_path=str(brief), started=time.time(), effort="default",
        )
        state.save_run(self.repo, rec)
        with mock.patch.dict(os.environ, {"AP_EXECUTOR_QWEN": str(fake), "AP_POLL_S": "0.05"}):
            supervisor.spawn(self.repo, rec)

            def _running():
                r = state.load_run(self.repo, "run-wall-sig")
                return r if r.state == "running" and r.pid else None

            running = _poll_until(_running)
            self.assertIsNotNone(running, "worker never reached running state")
            worker_pid, supervisor_pid = running.pid, running.supervisor_pid
            self.assertTrue(_poll_until(lambda: (wt / "partial.txt").exists()), "worker never wrote partial.txt")
            os.kill(supervisor_pid, signal.SIGTERM)
            done = supervisor.wait(self.repo, "run-wall-sig", poll_s=0.05)

        self.assertEqual((done.state, done.outcome), ("failed", "supervisor_error"))
        self.assertIsNotNone(done.snapshot)
        self.assertTrue(worktree._branch_exists(self.repo, branch))
        self.assertEqual(git(self.repo, "rev-parse", branch), done.snapshot)
        self.assertEqual(git(self.repo, "rev-parse", f"{branch}^"), base)
        self.assertEqual(git(self.repo, "show", f"{branch}:partial.txt"), "partial work")
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.repo, "show", f"{branch}:gate.out")
        self.assertIn("partial.txt", done.diff_stat["paths"])
        self.assertNotIn("gate.out", done.diff_stat["paths"])
        self.assertTrue(_poll_until(lambda: _is_dead(worker_pid)), "worker process group still alive")

    def test_wall_return_idempotent_and_noop_without_changes(self):
        cfg = self.wall_config()
        base = self._seed_withheld()
        worker, _ = worktree.create(self.repo, cfg, "run-idem", base=base)
        branch = worktree.branch_for("run-idem")
        self.addCleanup(worktree.remove, self.repo, worker, branch)
        empty = {"files": 0, "insertions": 0, "deletions": 0, "paths": []}

        self.assertIsNone(worktree.snapshot(worker, "ap: snapshot run-idem", repo=self.repo))
        self.assertFalse(worktree._branch_exists(self.repo, branch))
        self.assertEqual(worktree.diff_stat(worker, base, repo=self.repo), empty)

        (worker / "f.txt").write_text("a\n")
        snap1 = worktree.snapshot(worker, "ap: snapshot run-idem", repo=self.repo)
        self.assertIsNotNone(snap1)
        tip1 = git(self.repo, "rev-parse", branch)
        self.assertEqual(snap1, tip1)
        snap2 = worktree.snapshot(worker, "ap: snapshot run-idem", repo=self.repo)
        self.assertEqual(git(self.repo, "rev-parse", branch), tip1)
        self.assertEqual(snap2, tip1)
        ds = worktree.diff_stat(worker, base, repo=self.repo)
        self.assertEqual(ds["paths"], ["f.txt"])

        rec = state.RunRecord(run_id="run-idem", item_id="run-idem", executor="qwen", model="qwen4-max",
                              state="exited", worktree=str(worker), branch=branch, base_sha=base, started=1.0)
        peek = wait_mod._worktree_peek(rec, self.repo)
        self.assertEqual(peek["committed_files"], ds["files"])
        self.assertEqual(sorted(peek["changed_paths"]), sorted(ds["paths"]))

    # --- rework: identity comes from the wall record, not the worker's branch --

    def _commit_in_worker(self, worker: Path, msg: str) -> str:
        git(worker, "config", "user.email", "worker@example.com")
        git(worker, "config", "user.name", "Worker")
        git(worker, "config", "commit.gpgsign", "false")
        git(worker, "add", "-A")
        git(worker, "commit", "-qm", msg)
        return git(worker, "rev-parse", "HEAD")

    def test_wall_return_after_worker_detaches_head(self):
        cfg = self.wall_config()
        base = self._seed_withheld()
        worker, _ = worktree.create(self.repo, cfg, "run-detach", base=base)
        branch = worktree.branch_for("run-detach")
        self.addCleanup(worktree.remove, self.repo, worker, branch)
        (worker / "f.txt").write_text("detached edit\n")
        self._commit_in_worker(worker, "worker commit")
        git(worker, "checkout", "-q", "--detach")
        self.assertEqual(git(worker, "branch", "--show-current"), "")

        snap = worktree.snapshot(worker, "ap: snapshot run-detach", repo=self.repo)
        self.assertIsNotNone(snap)
        self.assertTrue(worktree._branch_exists(self.repo, branch))
        self.assertEqual(git(self.repo, "rev-parse", branch), snap)
        self.assertEqual(git(self.repo, "rev-parse", f"{branch}^"), base)
        self.assertEqual(git(self.repo, "show", f"{branch}:f.txt"), "detached edit")
        self.assertEqual(git(self.repo, "show", f"{branch}:.env"), "SECRET=base")
        self.assertEqual(worktree.diff_stat(worker, base, repo=self.repo)["paths"], ["f.txt"])

        worktree.remove(self.repo, worker, "")
        self.assertFalse(worker.exists())
        self.assertIsNone(worktree.wall_info(self.repo, "run-detach"))

    def test_wall_return_after_worker_switches_branch(self):
        cfg = self.wall_config()
        base = self._seed_withheld()
        worker, _ = worktree.create(self.repo, cfg, "run-switch", base=base)
        branch = worktree.branch_for("run-switch")
        self.addCleanup(worktree.remove, self.repo, worker, branch)
        (worker / "f.txt").write_text("switched edit\n")
        self._commit_in_worker(worker, "worker commit")
        git(worker, "checkout", "-q", "-b", "sidetrack")
        self.assertEqual(git(worker, "branch", "--show-current"), "sidetrack")

        snap = worktree.snapshot(worker, "ap: snapshot run-switch", repo=self.repo)
        self.assertIsNotNone(snap)
        self.assertTrue(worktree._branch_exists(self.repo, branch))
        self.assertEqual(git(self.repo, "rev-parse", branch), snap)
        self.assertEqual(git(self.repo, "rev-parse", f"{branch}^"), base)
        self.assertEqual(git(self.repo, "show", f"{branch}:f.txt"), "switched edit")
        self.assertEqual(worktree.diff_stat(worker, base, repo=self.repo)["paths"], ["f.txt"])

        worktree.remove(self.repo, worker, "")
        self.assertFalse(worker.exists())
        self.assertIsNone(worktree.wall_info(self.repo, "run-switch"))

    # --- part 3: new withheld-pattern files and gitlinks never come back ------

    def test_wall_drops_a_new_file_under_a_withheld_pattern_on_return(self):
        cfg = self.wall_config()
        base = self._seed_withheld()
        worker, _ = worktree.create(self.repo, cfg, "run-new-withheld", base=base)
        branch = worktree.branch_for("run-new-withheld")
        self.addCleanup(worktree.remove, self.repo, worker, branch)

        (worker / "secrets").mkdir(exist_ok=True)
        (worker / "secrets" / "new-key").write_text("worker-created secret\n")
        (worker / "keep.txt").write_text("ordinary file\n")

        with contextlib.redirect_stderr(io.StringIO()) as err:
            snap = worktree.snapshot(worker, "ap: snapshot run-new-withheld", repo=self.repo)
        self.assertIsNotNone(snap)
        self.assertIn("secrets/new-key", err.getvalue())
        with self.assertRaises(subprocess.CalledProcessError):
            git(self.repo, "show", f"{branch}:secrets/new-key")
        self.assertEqual(git(self.repo, "show", f"{branch}:keep.txt"), "ordinary file")
        ds = worktree.diff_stat(worker, base, repo=self.repo)
        self.assertNotIn("secrets/new-key", ds["paths"])
        self.assertIn("keep.txt", ds["paths"])

    def test_wall_drops_a_gitlink_the_worker_adds(self):
        cfg = self.wall_config()
        base = self._seed_withheld()
        worker, _ = worktree.create(self.repo, cfg, "run-gitlink", base=base)
        branch = worktree.branch_for("run-gitlink")
        self.addCleanup(worktree.remove, self.repo, worker, branch)

        nested = worker / "nested"
        nested.mkdir()
        git(nested, "init", "-q")
        git(nested, "config", "user.email", "worker@example.com")
        git(nested, "config", "user.name", "Worker")
        git(nested, "config", "commit.gpgsign", "false")
        git(nested, "commit", "-q", "--allow-empty", "-m", "nested init")
        (worker / "keep.txt").write_text("ordinary file\n")
        self._commit_in_worker(worker, "add gitlink and file")

        snap = worktree.snapshot(worker, "ap: snapshot run-gitlink", repo=self.repo)
        self.assertIsNotNone(snap)
        entries = git(self.repo, "ls-tree", "-r", branch)
        self.assertNotIn("160000", entries)
        self.assertNotIn("nested", entries)
        self.assertEqual(git(self.repo, "show", f"{branch}:keep.txt"), "ordinary file")

    def test_wall_refuses_a_base_with_a_submodule_or_gitmodules(self):
        cfg = self.wall_config()
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{'5' * 40},sub")
        git(self.repo, "commit", "-qm", "add gitlink")
        before = sorted(p.name for p in self.worktree_root.glob("*")) if self.worktree_root.exists() else []
        with self.assertRaisesRegex(RuntimeError, "submodule"):
            worktree.create(self.repo, cfg, "run-refuse-sub")
        self.assertFalse((self.worktree_root / "run-refuse-sub").exists())
        self.assertIsNone(worktree.wall_info(self.repo, "run-refuse-sub"))
        after = sorted(p.name for p in self.worktree_root.glob("*")) if self.worktree_root.exists() else []
        self.assertEqual(before, after)

    def test_wall_refuses_a_base_with_gitattributes_lfs(self):
        cfg = self.wall_config()
        (self.repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
        git(self.repo, "add", "-f", "--", ".gitattributes")
        git(self.repo, "commit", "-qm", "add lfs attributes")
        with self.assertRaisesRegex(RuntimeError, "LFS|lfs"):
            worktree.create(self.repo, cfg, "run-refuse-lfs")
        self.assertFalse((self.worktree_root / "run-refuse-lfs").exists())
        self.assertIsNone(worktree.wall_info(self.repo, "run-refuse-lfs"))

    def test_wall_sparse_mode_unaffected_by_submodule_or_lfs(self):
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{'6' * 40},sub")
        git(self.repo, "commit", "-qm", "add gitlink")
        self.config.write_text('[project]\nnever_send_mode = "sparse"\nnever_send = [".env"]\n')
        cfg = load_config(self.repo)
        worker, _ = worktree.create(self.repo, cfg, "run-sparse-ok")
        self.addCleanup(worktree.remove, self.repo, worker, "task/run-sparse-ok")
        self.assertTrue(worker.exists())

    def test_wall_return_failure_is_runtime_error_with_stderr(self):
        cfg = self.wall_config()
        base = self._seed_withheld()
        worker, _ = worktree.create(self.repo, cfg, "run-fail", base=base)
        branch = worktree.branch_for("run-fail")
        self.addCleanup(worktree.remove, self.repo, worker, branch)
        (worker / "f.txt").write_text("edit\n")

        real_run = subprocess.run
        dead = "deadbeef" * 5

        def break_read_tree(cmd, *a, **k):
            if isinstance(cmd, (list, tuple)) and "read-tree" in cmd:
                cmd = [*cmd[:-1], dead]
            return real_run(cmd, *a, **k)

        with mock.patch.object(worktree.subprocess, "run", side_effect=break_read_tree):
            with self.assertRaisesRegex(RuntimeError, "read-tree"):
                worktree.snapshot(worker, "ap: snapshot run-fail", repo=self.repo)
