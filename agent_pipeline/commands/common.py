"""Helpers shared by the `ap` verb handlers."""
from __future__ import annotations

import sys
from pathlib import Path


def _fail(msg: str, code: int = 1, *, prefix: str = "aa") -> int:
    print(f"{prefix}: {msg}", file=sys.stderr)
    return code


def _resolve_run(repo: Path, ident: str):
    from .. import state
    try:
        return state.resolve_run(repo, ident), None
    except state.AmbiguousRun as exc:
        return None, _fail(str(exc), 2)
    except (OSError, ValueError, FileNotFoundError):
        return None, _fail(f"{ident}: no such run")


def _load(args, *, allow_missing: bool = True):
    from ..config import load_config
    repo = Path(args.repo)
    return repo, load_config(repo, allow_missing=allow_missing)


def _run_guarded(handler, args, *, prefix: str = "aa") -> int:
    """Run a verb handler; the shared driver errors print as `<prefix>: <msg>` and return their exit code."""
    from ..config import ConfigError
    from ..init import InitRefused
    from ..state import LockHeld
    from ..worktree import SetupFailed, WorktreeExists
    try:
        return handler(args)
    except (ConfigError, LockHeld, SetupFailed, WorktreeExists, InitRefused) as exc:
        return _fail(str(exc), getattr(exc, "code", 1), prefix=prefix)


def _driver_errors(handler):
    def run(args):
        return _run_guarded(handler, args, prefix="failure")
    return run
