---
id: AP-1000
title: "Point marketplace repair advice at the public repository"
name: "Update marketplace repair advice"
status: cancelled
class: standard
depends: [AP-993]
files: [agent_pipeline/commands/doctor.py, tests/test_cli_and_doctor.py]
verify: "python3 -m unittest tests.test_cli_and_doctor"
slot: none
priority: P1
type: fix
scope: public-launch
source: "owner public repository decision"
---

## Goal

Make marketplace repair guidance point at the intended public repository.

## Acceptance

- Doctor marketplace registration advice names jkeaney/agents-agent-pipeline.
- Regression tests cover the advice and the targeted suite passes.

## Non-goals

- No marketplace installation changes, publication, or other behavior changes.

## Context

- See AP-990 for owner-only publication decisions.

Superseded by the owner's agents-agent / aa rebrand.
