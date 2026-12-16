"""Where the bundled docs live: inside the package when installed, at the repository root in a checkout."""
from __future__ import annotations

from pathlib import Path

_PKG = Path(__file__).resolve().parent


def resource_dir(name: str) -> Path:
    """`skills`, `references` or `templates`: the installed copy under agent_pipeline/, else the checkout's."""
    inner = _PKG / name
    return inner if inner.is_dir() else _PKG.parent / name
