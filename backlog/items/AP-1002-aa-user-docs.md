---
id: AP-1002
title: "Rebrand public installation and usage docs"
name: "Rebrand public installation and usage docs"
status: done
class: standard
depends: []
files: [README.md, docs/install-and-update.md, docs/release-process.md, SECURITY.md, tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: docs
scope: rebrand
source: "owner rebrand decision"
---

## Goal

Prepare the public candidate for the aa command.

## Acceptance

- Use Agents Agent and aa, the intended public repository, pinned Git installs and honest migration guidance. Do not claim publication.
- Targeted tests pass.

## Non-goals

- No publication, changes to private refs or unrelated refactoring.

## Context

- AP-990 and AP-991 retain owner-only publication decisions.
