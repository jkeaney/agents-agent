import os
import subprocess
import tempfile
import unittest
from pathlib import Path

AP = Path(__file__).resolve().parent.parent / "bin" / "aa"


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name).resolve()

    def run_ap(self, exe, cwd, *args):
        return subprocess.run(
            [str(exe), *args], cwd=cwd, capture_output=True, text=True,
            env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        )

    def test_help_direct(self):
        res = self.run_ap(AP, self.tmp, "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("usage: aa", res.stdout)

    def test_help_through_symlink_from_other_cwd(self):
        link = self.tmp / "aa-link"
        link.symlink_to(AP)
        other = self.tmp / "elsewhere"
        other.mkdir()
        res = self.run_ap(link, other, "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("usage: aa", res.stdout)

    def test_help_through_chained_relative_symlink(self):
        d = self.tmp / "d"
        d.mkdir()
        (d / "one").symlink_to(AP)
        (d / "two").symlink_to("one")  # relative target
        res = self.run_ap(d / "two", self.tmp, "--help")
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_cli_importable(self):
        from agent_pipeline import cli
        self.assertEqual(cli.main([]), 0)


if __name__ == "__main__":
    unittest.main()
