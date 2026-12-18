---
id: AP-1041
title: "Bump version surfaces to 2.2.0, write the CHANGELOG entry, and pass the double gate and release_check"
name: "Prepare next minor release surfaces"
status: ready
class: light
depends: [AP-1040]
files: [agent_pipeline/__init__.py, .claude-plugin/plugin.json, CHANGELOG.md, README.md, docs/install-and-update.md]
verify: "python3 -m unittest tests.test_release_check tests.test_install_entry && python3 tools/release_check.py"
slot: none
priority: P1
type: chore
scope: 2.2-release
source: "docs/release-process.md for the 2.2.0 candidate (2026-12-18)"
---

## Goal

Prepare the `2.2.0` candidate. Stop for owner approval before any tag or push.

## Acceptance

1. All four version surfaces read `2.2.0`: `agent_pipeline/__init__.py`, `.claude-plugin/plugin.json`, the README heading and a new `CHANGELOG.md` section.
2. The `CHANGELOG.md` section lists `AP-1033` to `AP-1039` by user effect:
   - fresh driver meter and pool states;
   - wait attention and rejection reasons;
   - retry and driver-account route reasons;
   - family-safe review;
   - agy third-party routes (stating the OD-2 default);
   - Codex activity attribution;
   - docs.
   It names any JSON key additions and states that no existing key changed meaning.
3. `python3 tools/run_tests.py --budget 120` passes twice, and passes once more under `PATH=/usr/bin:/bin`. `python3 tools/release_check.py --remote` reports ok.
4. Nothing is tagged or pushed without explicit owner approval.

## Non-goals

- No PyPI upload (parked).

## Context

- `docs/release-process.md`; the precedent is `backlog/items/AP-1030-release-2-1-0-surfaces.md` and `AP-1032`.
