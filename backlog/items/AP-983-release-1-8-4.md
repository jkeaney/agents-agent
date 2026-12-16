---
id: AP-983
title: "Version 1.8.4 release bump, changelog, and release check"
name: "Prepare 1.8.4 release"
status: done
depends: [AP-978, AP-979, AP-980, AP-981, AP-982]
class: light
files: [agent_pipeline/__init__.py, .claude-plugin/plugin.json, CHANGELOG.md, README.md]
verify: "python3 tools/release_check.py && python3 tools/run_tests.py --budget 120"
slot: none
priority: P1
type: chore
scope: 1.8.4-release
source: "v1.8.3 review & docs/release-process.md (2026-12-16)"
---

## Goal

Cut the `1.8.4` maintenance release containing the four correctness fixes (`AP-978`–`AP-981`) and backlog hygiene (`AP-982`), verified cleanly against `tools/release_check.py` before the owner approves push and tag.

## Acceptance

1. `agent_pipeline/__init__.py` sets `__version__ = "1.8.4"` and `.claude-plugin/plugin.json` sets `"version": "1.8.4"`.
2. `CHANGELOG.md` has a `## [1.8.4]` section summarizing `AP-978`, `AP-979`, `AP-980`, `AP-981`, and `AP-982`.
3. `README.md` updates its version heading to `## Version 1.8.4`.
4. `python3 tools/release_check.py` exits 0 on a clean tree (once committed), and `python3 tools/run_tests.py --budget 120` passes twice.
5. No tag or push is executed by the worker or orchestrator (owner-only per `docs/release-process.md`).

## Non-goals

- No 1.9 public-launch changes (those start at `AP-984`).
- No `git push` or `git tag` without explicit owner approval.

## Context

- Release checklist: `docs/release-process.md` and `tools/release_check.py:20-37`.
- Unlocks `AP-984` through `AP-987`.
