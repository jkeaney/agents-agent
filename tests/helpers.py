"""Shared test helpers. No network, no real executors."""
import atexit
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_pipeline import executors

MINIMAL_TOML = """[project]
trunk = "trunk"
gate = "true"
"""


def git(repo, *args) -> str:
    """Run git in `repo` with an argv list; return stripped stdout."""
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )
    return res.stdout.strip()


def make_repo(tmp: Path, name: str = "repo with space") -> Path:
    """git init, one commit on branch `trunk`, and a minimal config."""
    repo = Path(tmp) / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "trunk")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / ".agent-pipeline.toml").write_text(MINIMAL_TOML)
    (repo / "README.md").write_text("test repo\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial commit")
    return repo


# --- hermetic user-level directories -----------------------------------------
# The quota book and the model catalogue live under the user's home (spec 5.4a).
# No test may touch the real ~/.local/state or ~/.config, so importing this module
# points both override variables at a throwaway tree for the whole process. Child
# processes (the supervisor) inherit it. Classes that read or write user-level
# state also derive from HermeticTestCase, which gives each test fresh directories.

_PROCESS_HOME = tempfile.mkdtemp(prefix="ap-test-home-")
atexit.register(shutil.rmtree, _PROCESS_HOME, ignore_errors=True)
os.environ["AP_STATE_HOME"] = str(Path(_PROCESS_HOME) / "state")
os.environ["AP_CONFIG_HOME"] = str(Path(_PROCESS_HOME) / "config")
os.environ["AP_WORKTREE_ROOT"] = str(Path(_PROCESS_HOME) / "worktrees")
# Git's automatic background maintenance writes into temporary repos while tests copy or delete
# them (AP-970). A system gitconfig survives the worker-environment scrub (GIT_CONFIG_KEY_n does
# not). An existing GIT_CONFIG_SYSTEM is kept.
if "GIT_CONFIG_SYSTEM" not in os.environ:
    _SYSTEM_GITCONFIG = Path(_PROCESS_HOME) / "gitconfig-system"
    _SYSTEM_GITCONFIG.write_text("[gc]\n\tauto = 0\n[maintenance]\n\tauto = false\n")
    os.environ["GIT_CONFIG_SYSTEM"] = str(_SYSTEM_GITCONFIG)
# Contention tests opt in to waiting for the orchestrator lock.
os.environ["AP_LOCK_WAIT_DEFAULT_S"] = "0"
# The agy `/usage` window probe runs a real `agy`. It is off for every test; a test that
# wants it sets AP_AGY_USAGE_PROBE=on together with AP_EXECUTOR_AGY=<the fake>.
os.environ["AP_AGY_USAGE_PROBE"] = "off"
os.environ["AP_CLAUDE_USAGE_PROBE"] = "off"
os.environ["AP_CODEX_USAGE_PROBE"] = "off"
os.environ["AP_KIMI_USAGE_PROBE"] = "off"
os.environ["CODEX_HOME"] = str(Path(_PROCESS_HOME) / "codex")
# The dev container exports AP_CODEX_SANDBOX (AP-962); tests must not inherit the host's value.
os.environ.pop("AP_CODEX_SANDBOX", None)
os.environ.pop("CLAUDE_CONFIG_DIR", None)  # dev containers export it; HOME-fallback tests must not inherit it
# `ap doctor` and `ap models check` ask real CLIs and models.dev what they offer (AP-198). Off for
# every test; tests/test_models_check.py turns it back on where it checks the probes.
os.environ["AP_MODELS_CHECK"] = "off"
# `ap report` and `ap stats` look for the orchestrator's Claude Code transcripts (AP-142). The
# suite never reads a real one: the directory is an empty temp one unless a test fills it.
_EMPTY_TRANSCRIPTS = Path(_PROCESS_HOME) / "transcripts"
_EMPTY_TRANSCRIPTS.mkdir()
os.environ["AP_TRANSCRIPT_DIR"] = str(_EMPTY_TRANSCRIPTS)

_TEMPLATES: dict[str, Path] = {}


def template_repo(key: str = "base", setup=None, base=None) -> Path:
    """Build template repo `key` once per process and return its path."""
    repo = _TEMPLATES.get(key)
    if repo is None:
        src = base() if base is not None else (template_repo() if setup is not None else None)
        root = Path(_PROCESS_HOME) / "templates" / key
        try:
            if src is None:
                repo = make_repo(root, "template")
            else:
                repo = root / "template"
                root.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src, repo)
                if setup is not None:
                    setup(repo)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            raise
        _TEMPLATES[key] = repo
    return repo


def copy_repo(tmp: Path, name: str = "repo with space", template: Path | None = None) -> Path:
    """Copy `template` (default: the process template repo) to `tmp / name`."""
    repo = Path(tmp) / name
    repo.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(template or template_repo(), repo)
    return repo


def _stub_program_installed(program: str) -> bool:
    override = os.environ.get(f"AP_EXECUTOR_{program.upper()}")
    return override is None or shutil.which(override) is not None


class HermeticTestCase(unittest.TestCase):
    """Fresh `AP_STATE_HOME`, `AP_CONFIG_HOME`, `AP_WORKTREE_ROOT` and an empty
    `AP_TRANSCRIPT_DIR` per test (`self.state_home`, `self.config_home`,
    `self.worktree_root`, `self.transcript_dir`)."""

    def setUp(self):
        super().setUp()
        td = tempfile.TemporaryDirectory(prefix="ap-test-user-")
        self.addCleanup(td.cleanup)
        self.state_home = Path(td.name) / "state"
        self.config_home = Path(td.name) / "config"
        self.state_home.mkdir()
        self.config_home.mkdir()
        self.worktree_root = Path(td.name) / "worktrees"
        self.transcript_dir = Path(td.name) / "transcripts"
        self.transcript_dir.mkdir()
        patch = mock.patch.dict(os.environ, {"AP_STATE_HOME": str(self.state_home),
                                             "AP_CONFIG_HOME": str(self.config_home),
                                             "AP_WORKTREE_ROOT": str(self.worktree_root),
                                             "AP_LOCK_WAIT_DEFAULT_S": "0",
                                             "AP_MODELS_CHECK": "off",
                                             "AP_KIMI_USAGE_PROBE": "off",
                                             "AP_QWEN_USAGE_DIR": str(Path(td.name) / "qwen-usage"),
                                             "AP_TRANSCRIPT_DIR": str(self.transcript_dir),
                                             "CODEX_HOME": str(Path(td.name) / "codex")})
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("AP_CODEX_SANDBOX", None)  # restored by patch.stop
        os.environ.pop("CLAUDE_CONFIG_DIR", None)  # likewise
        # Selection skips a provider whose CLI is missing; tests have no real CLIs, so a program
        # counts as installed unless its AP_EXECUTOR_<NAME> override points at a missing file.
        stub = mock.patch.object(executors, "program_installed", _stub_program_installed)
        stub.start()
        self.addCleanup(stub.stop)
