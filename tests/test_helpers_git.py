"""The test process tells every git not to run background maintenance (AP-970)."""
import tempfile
import unittest
from pathlib import Path

from tests import helpers


class GitMaintenanceOffTests(unittest.TestCase):
    def test_fresh_repo_has_auto_maintenance_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "r"
            repo.mkdir()
            helpers.git(repo, "init", "-q")
            self.assertEqual(helpers.git(repo, "config", "--get", "gc.auto"), "0")
            self.assertEqual(helpers.git(repo, "config", "--get", "maintenance.auto"), "false")


if __name__ == "__main__":
    unittest.main()
