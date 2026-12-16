---
id: AP-993
title: "Correct marketplace compatibility advice"
name: "Correct marketplace compatibility advice"
status: done
class: standard
depends: []
files: [agent_pipeline/commands/doctor.py, tests/test_cli_and_doctor.py]
verify: "python3 -m unittest tests.test_cli_and_doctor"
slot: none
priority: P1
type: fix
scope: launch
source: "1.9 public launch review"
---

## Goal

Resolve a confirmed launch verification or compatibility defect.

## Acceptance

- Select applicable new or legacy plugin entries even when another registry entry is empty or malformed; provide advice appropriate to the selected marketplace. Cover legacy-only, new-only, mixed, empty and malformed states.
- The targeted verification command passes.

## Non-goals

- No publication or unrelated changes.

## Context

- See AP-990 and AP-991 for owner-only launch decisions.
