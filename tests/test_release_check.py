"""tools/release_check.py: the release checklist catches the mistakes that already happened once."""
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import git

SPEC = importlib.util.spec_from_file_location("release_check", Path(__file__).resolve().parents[1] / "tools" / "release_check.py")
rc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rc)


class ReleaseCheckTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "agent_pipeline").mkdir()
        (self.root / ".claude-plugin").mkdir()
        self.write("2.0.0", "2.0.0")
        (self.root / "CHANGELOG.md").write_text("# Changelog\n\n## [2.0.0]\n")
        (self.root / "README.md").write_text("## Version 2.0.0\n")
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.invalid")
        git(self.root, "config", "user.name", "t")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "a")
        patch = mock.patch.object(rc, "ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, init, plugin):
        (self.root / "agent_pipeline" / "__init__.py").write_text(f'__version__ = "{init}"\n')
        (self.root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": plugin}))

    def test_clean_tree_with_agreeing_versions_is_ready(self):
        self.assertEqual(rc.check(), [])

    def test_mismatched_plugin_version_changelog_and_readme_are_reported(self):
        self.write("2.0.1", "2.0.0")
        text = " ".join(rc.check())
        for needle in ("plugin.json", "CHANGELOG.md", "README.md", "not clean"):
            self.assertIn(needle, text)

    def test_tag_on_an_older_commit_means_the_version_was_not_bumped(self):
        git(self.root, "tag", "v2.0.0")
        (self.root / "README.md").write_text("## Version 2.0.0\nmore\n")
        git(self.root, "commit", "-qam", "b")
        self.assertIn("not on HEAD", " ".join(rc.check()))

    def _remote(self):
        remote_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(remote_tmp.cleanup)
        bare = Path(remote_tmp.name) / "remote.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        git(self.root, "remote", "add", "origin", str(bare))
        return bare

    def test_remote_missing_tag_is_acceptable(self):
        self._remote()
        self.assertEqual(rc.check(remote=True), [])

    def test_matching_remote_tag_is_acceptable(self):
        bare = self._remote()
        git(self.root, "tag", "v2.0.0")
        git(self.root, "push", "origin", "v2.0.0")
        self.assertEqual(rc.check(remote=True), [])

    def test_remote_tag_without_local_tag_is_rejected(self):
        self._remote()
        git(self.root, "tag", "v2.0.0")
        git(self.root, "push", "origin", "v2.0.0")
        git(self.root, "tag", "-d", "v2.0.0")
        self.assertIn("already has", " ".join(rc.check(remote=True)))

    def test_divergent_remote_tag_is_rejected(self):
        self._remote()
        git(self.root, "tag", "v2.0.0")
        git(self.root, "push", "origin", "v2.0.0")
        git(self.root, "tag", "-d", "v2.0.0")
        git(self.root, "commit", "--allow-empty", "-qm", "diverge")
        git(self.root, "tag", "v2.0.0")
        self.assertIn("does not point to HEAD", " ".join(rc.check(remote=True)))

    def test_annotated_remote_tag_resolves_to_head(self):
        self._remote()
        git(self.root, "tag", "-a", "v2.0.0", "-m", "release")
        git(self.root, "push", "origin", "v2.0.0")
        self.assertEqual(rc.check(remote=True), [])

    def test_git_failure_fails_closed(self):
        original = rc.subprocess.run
        def fail_status(args, **kwargs):
            if args[3:5] == ["status", "--short"]:
                return subprocess.CompletedProcess(args, 2, "", "failure")
            return original(args, **kwargs)
        with mock.patch.object(rc.subprocess, "run", side_effect=fail_status):
            self.assertTrue(rc.check())

    def test_head_and_local_tag_lookup_failures_are_reported(self):
        original = rc.subprocess.run
        def fail_query(args, **kwargs):
            if args[3:5] == ["rev-parse", "HEAD"] or args[3:5] == ["rev-parse", "--verify"]:
                return subprocess.CompletedProcess(args, 2, "", "query failed")
            return original(args, **kwargs)
        with mock.patch.object(rc.subprocess, "run", side_effect=fail_query):
            text = " ".join(rc.check())
        self.assertIn("failed", text)

    def test_remote_query_failure_is_reported(self):
        self._remote()
        original = rc.subprocess.run
        def fail_remote(args, **kwargs):
            if "ls-remote" in args:
                return subprocess.CompletedProcess(args, 2, "", "remote failed")
            return original(args, **kwargs)
        with mock.patch.object(rc.subprocess, "run", side_effect=fail_remote):
            self.assertIn("ls-remote failed", " ".join(rc.check(remote=True)))

    def test_local_tag_that_is_not_a_commit_is_an_error_not_absent(self):
        blob = git(self.root, "hash-object", "-w", "README.md").strip()
        git(self.root, "tag", "v2.0.0", blob)
        problems = " ".join(rc.check())
        self.assertIn("v2.0.0", problems)
        self.assertNotEqual(rc.check(), [])

    def test_annotated_remote_tag_on_another_commit_is_rejected(self):
        self._remote()
        git(self.root, "tag", "-a", "v2.0.0", "-m", "release")
        git(self.root, "push", "origin", "v2.0.0")
        git(self.root, "commit", "--allow-empty", "-qm", "later")
        git(self.root, "tag", "-d", "v2.0.0")
        git(self.root, "tag", "v2.0.0")
        self.assertIn("does not point to HEAD", " ".join(rc.check(remote=True)))
