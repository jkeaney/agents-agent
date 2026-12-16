---
id: AP-1014
title: "Update shared error prefix and its callers' tests"
name: "Correct aa error messages"
status: done
class: standard
depends: [AP-1001]
files: [agent_pipeline/commands/common.py, tests/test_cli_and_doctor.py, tests/test_usage_routing_last.py, tests/test_wait_and_run_edges.py]
verify: "python3 -m unittest tests.test_cli_and_doctor tests.test_usage_routing_last tests.test_wait_and_run_edges"
slot: none
priority: P1
type: fix
scope: rebrand
source: "AP-1013 failed full gate and independent review"
---

## Goal

Use aa as the default error prefix while preserving error and cleanup behavior.

## Acceptance

- Default error output uses aa, and existing precise prefix assertions match the new command.
- All error, routing, and cleanup assertions remain effective; targeted tests pass.

## Non-goals

- No changes to execution, routing or cleanup behavior.

## Context

- AP-1013's earlier combined diff exposed readers in two additional test modules.
