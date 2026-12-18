---
id: AP-1040
title: "Move install and devcontainer Git pins from @v2.1.1 to @v2.2.0 across templates, docs, and pin tests"
name: "Move install and container version pins"
status: blocked
class: light
depends: [AP-1039]
files: [templates/devcontainer.json, references/devcontainer.md, docs/install-and-update.md, README.md, tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: chore
scope: 2.2-release
source: "docs/release-process.md for the 2.2.0 candidate (2026-12-18)"
---

## Goal

Move every current-release Git pin to `@v2.2.0` so that fresh installs and dev containers get the 2.2 fixes, following `docs/release-process.md`.

## Acceptance

1. `grep -rn "@v2.1.1"` across the listed files returns nothing. Each former pin reads `@v2.2.0`.
2. Historical `CHANGELOG.md` entries and the published tags are untouched.
3. `python3 -m unittest tests.test_install_entry` passes, with its pin assertions updated to `v2.2.0`.

## Non-goals

- No version-surface bump (`AP-1041`).

## Context

- The precedent is `backlog/items/AP-1029-move-pins-to-v2-1-0.md` and `AP-1032`.
