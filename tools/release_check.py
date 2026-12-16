#!/usr/bin/env python3
"""Read-only release checklist for ap: do the version strings, CHANGELOG, README and tag agree?

Usage: python3 tools/release_check.py [--remote]   (exit 0 = ready to push, 1 = something to fix)
Stdlib only. Changes nothing; --remote also asks origin which tags it has.
"""
from __future__ import annotations

import json, re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(*args: str) -> str:
    res = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    if res.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout.strip()


def _remote_tag(tag: str) -> str | None:
    res = subprocess.run(["git", "-C", str(ROOT), "ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"], capture_output=True, text=True)
    if res.returncode:
        raise RuntimeError(f"git ls-remote failed: {res.stderr.strip()}")
    refs = {}
    for line in res.stdout.splitlines():
        oid, ref = line.split("\t", 1)
        refs[ref] = oid
    return refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")


def check(remote: bool = False) -> list[str]:
    """Return a list of problems; empty means the tree is ready to push."""
    problems: list[str] = []
    init = re.search(r'__version__\s*=\s*"([^"]+)"', (ROOT / "agent_pipeline" / "__init__.py").read_text())
    ver = init.group(1) if init else ""
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text()).get("version")
    if not ver: problems.append("no __version__ in agent_pipeline/__init__.py")
    if plugin != ver: problems.append(f"plugin.json version {plugin!r} != __version__ {ver!r}")
    if f"## [{ver}]" not in (ROOT / "CHANGELOG.md").read_text(): problems.append(f"CHANGELOG.md has no '## [{ver}]' section")
    if f"## Version {ver}" not in (ROOT / "README.md").read_text(): problems.append(f"README.md has no '## Version {ver}' heading")
    try:
        if _git("status", "--short"): problems.append("working tree is not clean")
    except RuntimeError as e: problems.append(str(e))
    tag = f"v{ver}"
    try:
        head = _git("rev-parse", "HEAD")
        exists = _git("for-each-ref", "--format=%(refname)", f"refs/tags/{tag}")
        tagged = _git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}") if exists == f"refs/tags/{tag}" else None
        if tagged and tagged != head: problems.append(f"tag {tag} exists but is not on HEAD (bump the version instead of moving a tag)")
    except RuntimeError as e:
        problems.append(str(e)); tagged = None; head = None
    if remote:
        try:
            pushed = _remote_tag(tag)
            if pushed and not tagged: problems.append(f"origin already has {tag}: bump the version")
            elif pushed and head and pushed != head: problems.append(f"origin tag {tag} does not point to HEAD")
        except (RuntimeError, ValueError) as e: problems.append(str(e))
    return problems


def main(argv: list[str]) -> int:
    problems = check(remote="--remote" in argv)
    for p in problems: print(f"FIX: {p}")
    if not problems: print("release check: ok (tag it after the push is approved)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
