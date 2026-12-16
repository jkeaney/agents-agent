---
id: AP-989
title: "Version 1.9.0 public release candidate, independent audit, and launch checklist"
name: "Release 1.9.0 public candidate"
status: done
depends: [AP-984, AP-985, AP-986, AP-987, AP-988]
class: standard
files: [agent_pipeline/__init__.py, .claude-plugin/plugin.json, CHANGELOG.md, README.md, docs/retros/ap19-review.md]
verify: "python3 tools/release_check.py && python3 tools/run_tests.py --budget 120"
slot: none
priority: P2
type: chore
scope: 1.9-release
source: "v1.8.3 public-readiness review & docs/release-process.md (2026-12-16)"
---

## Goal

Cut the `1.9.0` public-launch release candidate, run an independent cross-family pre-public audit (checking safety invariants, zero secret/personal/internal-project leaks, clean wheel + isolated `pipx` install, and `tools/release_check.py`), and hand the owner a GO/NO-GO decision sheet to push, tag, flip the repo public, and optionally publish to PyPI.

## Acceptance

1. `agent_pipeline/__init__.py` sets `__version__ = "1.9.0"` and `.claude-plugin/plugin.json` sets `"version": "1.9.0"`.
2. `CHANGELOG.md` has a `## [1.9.0]` section covering all 1.9 public-launch changes and honest provider verification status.
3. `README.md` updates its version heading to `## Version 1.9.0`.
4. `docs/retros/ap19-review.md` records an independent cross-family audit (`--role reviewer` or external-family auditor) verifying:
   - zero secrets, API keys, private emails, personal paths (`dev/tools`, `/Users/`), or internal project references (`<private-codename>`, `Trap-12`) in tracked public files;
   - `LICENSE`, `SECURITY.md`, `.github/workflows/ci.yml`, and `pyproject.toml` metadata present and valid;
   - clean wheel build + isolated `pipx` install succeeds and `ap --version` prints `1.9.0`;
   - all core safety invariants pass (`tests.test_safety_guards`, `tests.test_wall`, `tests.test_roles`, `tests.test_ap18_recovery`);
   - explicit GO / NO-GO recommendation.
5. `python3 tools/release_check.py` exits 0 on a clean tree, and `python3 tools/run_tests.py --budget 120` passes twice.
6. No `git push`, `git tag`, repo visibility change, or PyPI upload is executed without explicit owner approval.

## Non-goals

- No automatic public flip or PyPI publish (owner-only).

## Context

- Model the audit structure on `docs/retros/ap18-review.md` (AP-960).
- Release checklist: `docs/release-process.md` and `tools/release_check.py`.
