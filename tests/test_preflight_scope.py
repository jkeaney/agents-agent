"""AP-1019: `ap run` refuses stale or overlapping task packages (--files, --new-file,
--require-path, [project] require_scope, in-flight write scopes) before model selection,
worktree creation, or any state is written."""
import contextlib
import io
import os
import tempfile
from pathlib import Path
from unittest import mock

from agent_pipeline import cli, state
from agent_pipeline.commands import build
from agent_pipeline.config import ConfigError, load_config
from tests.helpers import MINIMAL_TOML, HermeticTestCase, copy_repo, git


def _commit(repo: Path, files: dict[str, str], msg: str = "add files") -> None:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


class PreflightBase(HermeticTestCase):
    toml = MINIMAL_TOML

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = copy_repo(Path(tmp.name))
        (self.repo / ".agent-pipeline.toml").write_text(self.toml)
        _commit(self.repo, {"src/a.py": "a\n", "src/b.py": "b\n", "scripts/verify.sh": "true\n", "blob": "x\n"})
        self.trunk_sha = git(self.repo, "rev-parse", "trunk")
        patch = mock.patch("agent_pipeline.supervisor.spawn")
        self.spawn = patch.start()
        self.addCleanup(patch.stop)

    def run_cli(self, *argv: str, model: bool = True) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        extra = ["--model", "qwen4-max"] if model else []
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), "run", "Do work", *extra, *argv])
        return code, out.getvalue(), err.getvalue()

    def assert_refused(self, *argv: str, contains: tuple[str, ...] = (), model: bool = True) -> str:
        with mock.patch.object(build, "_resolve_model", side_effect=AssertionError("model selected")) as rm, \
                mock.patch("agent_pipeline.worktree.create", side_effect=AssertionError("worktree created")) as wc:
            code, out, err = self.run_cli(*argv, model=model)
        self.assertEqual(code, 2, err)
        self.assertEqual(out, "")
        self.assertTrue(err.startswith("aa: "), err)
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        for needle in contains:
            self.assertIn(needle, err)
        rm.assert_not_called()
        wc.assert_not_called()
        self.assert_nothing_left()
        return err

    def assert_nothing_left(self) -> None:
        self.assertEqual(state.list_runs(self.repo), [])
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/heads/task"), "")
        self.assertEqual(len(git(self.repo, "worktree", "list", "--porcelain").split("\n\n")), 1)
        sd = state.state_dir(self.repo)
        self.assertEqual(list((sd / "briefs").glob("*")) if (sd / "briefs").exists() else [], [])
        self.assertEqual(list((sd / "runs").glob("*")) if (sd / "runs").exists() else [], [])
        if self.worktree_root.exists():
            self.assertEqual(list(self.worktree_root.rglob("*")), [])


class MissingPathTests(PreflightBase):
    def test_missing_files_at_trunk(self):
        err = self.assert_refused("--files", "src/a.py", "--files", "src/nope.py",
                                  contains=("src/nope.py", "trunk", self.trunk_sha))
        self.assertNotIn("src/a.py", err.replace("src/nope.py", ""))

    def test_stacked_base_sees_branch_only_file(self):
        git(self.repo, "checkout", "-q", "-b", "stack")
        _commit(self.repo, {"src/stacked.py": "s\n"}, "stacked")
        stack_sha = git(self.repo, "rev-parse", "stack")
        git(self.repo, "checkout", "-q", "trunk")
        self.assert_refused("--files", "src/stacked.py", contains=("src/stacked.py", "trunk"))
        self.assert_refused("--files", "src/stacked.py", "--base", "no-such-ref")
        code, out, err = self.run_cli("--files", "src/stacked.py", "--base", "stack")
        self.assertEqual(code, 0, err)
        rec = state.list_runs(self.repo)[0]
        self.assertEqual(rec.base_sha, stack_sha)
        self.assertEqual(rec.scope_files, ["src/stacked.py"])

    def test_stacked_base_refusal_names_ref_and_sha(self):
        git(self.repo, "branch", "stack")
        self.assert_refused("--files", "src/missing.py", "--base", "stack",
                            contains=("src/missing.py", "stack", self.trunk_sha))

    def test_missing_require_path_verify_script(self):
        self.assert_refused("--files", "src/a.py", "--require-path", "scripts/verify-missing.sh",
                            contains=("scripts/verify-missing.sh", "trunk", self.trunk_sha))

    def test_existing_require_path_passes(self):
        code, _, err = self.run_cli("--require-path", "scripts/verify.sh")
        self.assertEqual(code, 0, err)


class NewFileTests(PreflightBase):
    def test_new_file_already_exists(self):
        self.assert_refused("--new-file", "src/a.py", contains=("src/a.py", "trunk", self.trunk_sha))

    def test_new_file_parent_is_blob(self):
        self.assert_refused("--new-file", "blob/sub/new.py", contains=("blob",))
        self.assert_refused("--new-file", "src/a.py/new.py", contains=("src/a.py",))

    def test_new_file_parent_is_submodule(self):
        sub = self.repo.parent / "subrepo"
        sub.mkdir()
        git(sub, "init", "-q", "-b", "main")
        git(sub, "config", "user.email", "t@example.com")
        git(sub, "config", "user.name", "T")
        git(sub, "config", "commit.gpgsign", "false")
        (sub / "f").write_text("f\n")
        git(sub, "add", "-A")
        git(sub, "commit", "-q", "-m", "s")
        sha = git(sub, "rev-parse", "HEAD")
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},vendor/sub")
        git(self.repo, "commit", "-q", "-m", "submodule")
        self.assert_refused("--new-file", "vendor/sub/new.py", contains=("vendor/sub",))

    def test_new_file_also_in_files_may_exist(self):
        code, _, err = self.run_cli("--files", "src/a.py", "--new-file", "src/a.py")
        self.assertEqual(code, 0, err)

    def test_nested_new_file_passes(self):
        code, out, err = self.run_cli("--new-file", "pkg/sub/new.py", "--new-file", "src/c.py")
        self.assertEqual(code, 0, err)
        rec = state.list_runs(self.repo)[0]
        self.assertEqual(rec.new_files, ["pkg/sub/new.py", "src/c.py"])


class PathSafetyTests(PreflightBase):
    toml = MINIMAL_TOML + 'never_send = ["secrets/", "*.pem"]\n'

    def test_traversal_absolute_and_run_meta(self):
        for flag in ("--files", "--new-file", "--require-path"):
            for bad in ("../x", "a/../b", "src/../src/a.py", "/etc/passwd", ".ap-run", ".ap-run/foo",
                        "./.ap-run/foo", "src\\a.py", "src/a.py\0x", "."):
                with self.subTest(flag=flag, bad=bad):
                    self.assert_refused(flag, bad)

    def test_empty_tokens(self):
        for value in ("", "src/a.py,", ",src/a.py", " "):
            with self.subTest(value=value):
                self.assert_refused("--files", value)

    def test_never_send_paths(self):
        _commit(self.repo, {"keep.txt": "k\n"})
        for flag in ("--files", "--new-file", "--require-path"):
            for bad in ("secrets/key.txt", "./secrets/new.txt", "deep/dir/cert.pem"):
                with self.subTest(flag=flag, bad=bad):
                    self.assert_refused(flag, bad, contains=(bad.removeprefix("./"),))

    def test_leading_dot_slash_normalises(self):
        code, _, err = self.run_cli("--files", "./src/a.py,src//b.py", "--new-file", "./pkg/x.py")
        self.assertEqual(code, 0, err)
        rec = state.list_runs(self.repo)[0]
        self.assertEqual(rec.scope_files, ["src/a.py", "src/b.py"])
        self.assertEqual(rec.new_files, ["pkg/x.py"])


class RequireScopeTests(PreflightBase):
    toml = MINIMAL_TOML + "require_scope = true\n"

    def test_worker_without_scope_refused(self):
        self.assert_refused(contains=("require_scope",))
        self.assert_refused("--require-path", "scripts/verify.sh", contains=("require_scope",))

    def test_refused_even_without_model_flag(self):
        self.assert_refused(contains=("require_scope",), model=False)

    def test_worker_with_files_or_new_file_passes(self):
        code, _, err = self.run_cli("--files", "src/a.py")
        self.assertEqual(code, 0, err)
        code, _, err = self.run_cli("--new-file", "pkg/new.py")
        self.assertEqual(code, 0, err)

    def test_reviewer_exempt(self):
        builder = state.RunRecord(run_id="run-builder", item_id="AP-X", state="done", branch="trunk", account="claude")
        with mock.patch.object(build, "_builder_run", return_value=(builder, "claude", None)):
            code, _, err = self.run_cli("--role", "reviewer", "--of", "run-builder")
        self.assertEqual(code, 0, err)
        rec = state.list_runs(self.repo)[0]
        self.assertEqual(rec.role, "reviewer")
        self.assertEqual((rec.scope_files, rec.new_files), ([], []))


class RequireScopeConfigTests(HermeticTestCase):
    def _load(self, body: str):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".agent-pipeline.toml").write_text(MINIMAL_TOML + body)
            return load_config(repo)

    def test_default_false_and_true(self):
        self.assertFalse(self._load("").project.require_scope)
        self.assertTrue(self._load("require_scope = true\n").project.require_scope)

    def test_must_be_bool(self):
        for bad in ('"yes"', "1", "0", "[true]"):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError) as cm:
                    self._load(f"require_scope = {bad}\n")
                self.assertIn("project.require_scope must be a boolean", str(cm.exception))


class OverlapTests(PreflightBase):
    def _live(self, run_id: str, scope=(), new=(), alive=True):
        rec = state.RunRecord(run_id=run_id, item_id=run_id, state="running", started=1.0,
                              supervisor_pid=os.getpid() if alive else None,
                              scope_files=list(scope), new_files=list(new), host=None)
        state.save_run(self.repo, rec)
        return rec

    def test_overlap_with_live_run_refused(self):
        self._live("run-live-1", scope=["src/a.py"])
        before = len(state.list_runs(self.repo))
        with mock.patch.object(build, "_resolve_model", side_effect=AssertionError("model selected")), \
                mock.patch("agent_pipeline.worktree.create", side_effect=AssertionError("worktree created")):
            code, out, err = self.run_cli("--files", "src/a.py,src/b.py")
        self.assertEqual(code, 2, err)
        self.assertIn("run-live-1", err)
        self.assertIn("src/a.py", err)
        self.assertNotIn("src/b.py", err)
        self.assertEqual(len(state.list_runs(self.repo)), before)
        self.assertEqual(git(self.repo, "for-each-ref", "--format=%(refname)", "refs/heads/task"), "")

    def test_overlap_on_new_files_and_scope_files(self):
        self._live("run-live-2", new=["pkg/new.py"])
        self._live("run-live-3", scope=["src/b.py"])
        for flag, path, rid in (("--new-file", "pkg/new.py", "run-live-2"), ("--files", "src/b.py", "run-live-3")):
            with self.subTest(path=path):
                code, _, err = self.run_cli(flag, path)
                self.assertEqual(code, 2, err)
                self.assertIn(rid, err)
                self.assertIn(path, err)

    def test_directory_scope_overlaps_files_beneath_it(self):
        self._live("run-live-dir", scope=["src"])
        code, _, err = self.run_cli("--files", "src/a.py")
        self.assertEqual(code, 2, err)
        self.assertIn("run-live-dir", err)
        self.assertIn("src/a.py", err)

    def test_shared_require_path_allowed(self):
        self._live("run-live-4", scope=["src/a.py"])
        code, _, err = self.run_cli("--files", "src/b.py", "--require-path", "scripts/verify.sh")
        self.assertEqual(code, 0, err)
        code, _, err = self.run_cli("--files", "src/b.py", "--require-path", "src/a.py")
        self.assertEqual(code, 0, err)

    def test_dead_or_terminal_runs_do_not_block(self):
        self._live("run-dead", scope=["src/a.py"], alive=False)
        rec = self._live("run-done", scope=["src/a.py"])
        rec.state = "done"
        state.save_run(self.repo, rec)
        code, _, err = self.run_cli("--files", "src/a.py")
        self.assertEqual(code, 0, err)

    def test_in_flight_is_consulted(self):
        other = state.RunRecord(run_id="run-mock", scope_files=["src/a.py"])
        with mock.patch.object(state, "in_flight", return_value=[other]) as inflight:
            self.assert_refused("--files", "src/a.py", contains=("run-mock", "src/a.py"))
        inflight.assert_called()


class CleanPassTests(PreflightBase):
    def test_valid_scope_persisted(self):
        code, out, err = self.run_cli("--files", "src/a.py", "--files", "src/b.py,src/a.py",
                                      "--new-file", "pkg/new.py", "--require-path", "scripts/verify.sh")
        self.assertEqual(code, 0, err)
        rec = state.list_runs(self.repo)[0]
        self.assertEqual(rec.scope_files, ["src/a.py", "src/b.py"])
        self.assertEqual(rec.new_files, ["pkg/new.py"])
        self.assertEqual(rec.base_sha, self.trunk_sha)
        self.assertEqual(state.load_run(self.repo, rec.run_id).scope_files, ["src/a.py", "src/b.py"])

    def test_no_declared_paths_still_runs(self):
        code, _, err = self.run_cli()
        self.assertEqual(code, 0, err)
        rec = state.list_runs(self.repo)[0]
        self.assertEqual((rec.scope_files, rec.new_files), ([], []))
