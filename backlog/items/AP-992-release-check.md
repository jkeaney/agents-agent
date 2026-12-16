---
id: AP-992
title: "Harden remote release verification"
name: "Harden remote release verification"
status: done
class: standard
depends: []
files: [tools/release_check.py, tests/test_release_check.py]
verify: "python3 -m unittest tests.test_release_check"
slot: none
priority: P1
type: fix
scope: launch
source: "1.9 public launch review"
---

## Goal

Resolve a confirmed launch verification or compatibility defect.

## Acceptance

- Report Git command failures; distinguish missing remote tags from failures and compare peeled remote annotated and lightweight tags with HEAD. Add regression tests for missing, matching, divergent, annotated and failed queries.
- The targeted verification command passes.

## Non-goals

- No publication or unrelated changes.

## Context

- See AP-990 and AP-991 for owner-only launch decisions.
