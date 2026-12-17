---
id: AP-1029
title: "Move install and devcontainer Git pins from @v2.0.1 to @v2.1.0 across templates, docs, and pin tests"
name: "Move install and container version pins"
status: blocked
class: light
depends: [AP-1024, AP-1028]
files: [templates/devcontainer.json, references/devcontainer.md, docs/install-and-update.md, README.md, tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: chore
scope: 2.1-release
source: "docs/release-process.md for 2.1.0 candidate (2026-12-17)"
---

## Goal

Advance pinned Git installation examples and the devcontainer template from `@v2.0.1` to `@v2.1.0` atomically with their coupled assertions in `tests/test_install_entry.py` once all 2.1 feature and documentation items have landed.

## Acceptance

1. `templates/devcontainer.json`, `references/devcontainer.md`, `docs/install-and-update.md`, and `README.md` update current-release `@v2.0.1` install pins to `@v2.1.0` while keeping honest pre-tag/PyPI status wording (`PyPI` not published; pinned tag install requires the pushed `v2.1.0` tag on `origin`).
2. `tests/test_install_entry.py` (`DevcontainerTemplateTests` and `PublicDocsTests`, lines 138, 161, 449) updates `@v2.0.1` assertions to `@v2.1.0`.
3. `python3 -m unittest tests.test_install_entry` and `python3 tools/run_tests.py --budget 120` pass.

## Non-goals

- Package version bump (`agent_pipeline/__init__.py`, `.claude-plugin/plugin.json`, `CHANGELOG.md`, `README.md` `## Version 2.1.0`) belongs to `AP-1030`.
- Never create git tags or push to `origin` without explicit owner approval.

## Context

- `templates/devcontainer.json`, `references/devcontainer.md`, `docs/install-and-update.md:14-35, 78, 106-108`, `README.md`.
- Coupled assertions: `tests/test_install_entry.py:135-170, 447-454`.
