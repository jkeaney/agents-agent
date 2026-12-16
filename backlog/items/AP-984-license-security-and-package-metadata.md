---
id: AP-984
title: "Add LICENSE, SECURITY.md, and complete pyproject.toml metadata for public distribution"
name: "Add license, security doc, package meta"
status: done
depends: [AP-983]
class: light
files: [LICENSE, SECURITY.md, pyproject.toml, tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P2
type: chore
scope: 1.9-packaging
source: "v1.8.3 public-readiness review (2026-12-16)"
---

## Goal

Add the open-source essentials required before flipping the repository public or publishing to PyPI: a root `LICENSE` file, a `SECURITY.md` documenting `ap`'s worker trust boundary and disclosure process, and complete `[project]` metadata in `pyproject.toml`.

## Acceptance

1. A root `LICENSE` file exists using the owner-approved license (default MIT unless owner specifies otherwise in Owner Call #1).
2. A root `SECURITY.md` file exists and clearly documents:
   - that workers execute with autonomous flags (`bypassPermissions`, `yolo`, or `danger-full-access` in containers);
   - the isolation layers (`git worktree`, `never_send` `sparse` vs `wall` mode, and dev container boundary);
   - how to report security vulnerabilities.
3. `pyproject.toml` `[project]` includes `description`, `readme = "README.md"`, `license`, `authors`, `classifiers` (Python 3.11+, OS POSIX/macOS/Linux), and `[project.urls]` (`Homepage`, `Repository`, `Issues`) using the owner-confirmed public repository URL (Owner Call #2).
4. `python3 -m unittest tests.test_install_entry` builds a clean wheel and passes; wheel metadata contains `License` and `Summary`.
5. `python3 tools/run_tests.py --budget 120` passes; `git diff --stat` lists only the files in `files:`.

## Non-goals

- No publishing to PyPI or changing `agent_pipeline/` runtime code.
- Do not dispatch before Owner Calls #1 (license) and #2 (public repo slug) in `docs/plans/2026-12-16-1.8.4-and-1.9-scope.md` are answered.

## Context

- `pyproject.toml:1-40` currently has only `name`, `dynamic = ["version"]`, `requires-python`, `dependencies`, and `scripts`.
- `tests/test_install_entry.py` already builds and verifies wheels in isolation.
- Overlap: `tests/test_install_entry.py` is shared with `AP-986`; run `AP-984` and `AP-986` serially.
