---
id: AP-1016
title: "Name aa in remaining command docstrings and the delivery-profile template"
name: "Finish aa wording in commands"
status: done
class: light
depends: [AP-1014, AP-1015]
files: [agent_pipeline/commands/record.py, agent_pipeline/commands/stats.py, agent_pipeline/commands/doctor.py, agent_pipeline/init.py, templates/delivery-profile.md, tests/test_init_force.py]
verify: "python3 -m unittest tests.test_init_force tests.test_quickstart"
slot: none
priority: P1
type: fix
scope: rebrand
source: "2.0 rebrand audit"
---

## Goal

Replace remaining runnable `ap <verb>` mentions with `aa <verb>` in command docstrings, user-visible text and the delivery-profile template.

## Acceptance

- `grep -nE '`ap (run|wait|status|models|stats|record|doctor|init)' agent_pipeline templates/delivery-profile.md` finds nothing outside intentional compatibility code.
- `agent_pipeline/telemetry.py` polling prefixes keep matching both `ap` and `aa` transcripts (do not edit that file unless a test shows a gap).
- Config keys, AP_* env vars, state paths and ledger formats are unchanged.
- Targeted tests and the full gate pass.

## Non-goals

- No change to `docs/ap-profile.md` (project profile, historical name) or historical plans and retros.

## Context

- Found by the 2.0 audit after AP-1014 and AP-1015.
