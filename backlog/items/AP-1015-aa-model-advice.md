---
id: AP-1015
title: "Update aa model command advice"
name: "Correct model guidance"
status: done
class: standard
depends: [AP-1001]
files: [agent_pipeline/commands/models.py, agent_pipeline/models_check.py, tests/test_models_refresh.py]
verify: "python3 -m unittest tests.test_models_refresh"
slot: none
priority: P1
type: fix
scope: rebrand
source: "AP-1013 split after full gate"
---

## Goal

Replace obsolete runnable model guidance with aa.

## Acceptance

- Model command usage and drift advice name aa and targeted tests pass.
- Model routing, telemetry and historical data remain unchanged.

## Non-goals

- Shared error-prefix changes belong to AP-1014.

## Context

- The former combined item was repackaged after its full gate failed coupled reader tests.
