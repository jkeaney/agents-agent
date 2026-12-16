---
id: AP-1012
title: "Wait for completed worker edits in SIGTERM safety test"
name: "Stabilize safety verification"
status: done
class: standard
depends: []
files: [tests/test_safety_guards.py]
verify: "python3 -m unittest tests.test_safety_guards"
slot: none
priority: P1
type: test
scope: safety
source: "full gate flaky under concurrent load"
---

## Goal

Prevent signalling before the test worker has completed its intended write.

## Acceptance

- The test observes completed expected file content before sending SIGTERM.
- All existing snapshot and process-kill assertions remain intact.
- Targeted tests pass.

## Non-goals

- No changes to production supervisor or safety mechanisms.

## Context

- A full gate saw the file exist before its content appeared; the isolated retry passed.
