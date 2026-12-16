---
id: AP-1013
title: "Update model commands and error prefixes for aa"
name: "Correct command guidance"
status: cancelled
class: standard
depends: [AP-1001]
files: [agent_pipeline/commands/models.py, agent_pipeline/models_check.py, tests/test_models_refresh.py]
verify: "python3 -m unittest tests.test_models_refresh"
slot: none
priority: P1
type: fix
scope: rebrand
source: "aa command rename review"
---

## Goal

Ensure model and CLI error guidance names the installed aa command.

## Acceptance

- Runnable model advice uses aa; shared error prefixes are AP-1014.
- Generated configuration and historical formats remain compatible.
- Targeted tests pass with meaningful regression coverage.

## Non-goals

- No routing, model, provider or telemetry behavior changes.

## Context

- AP-1001 removed the installed ap executable.

Repackage after full gate exposed additional shared-error-prefix readers. Preserve rework branch task/run-20261216-030543-5c8c1a; split model guidance from the prefix change before redispatch.

Scope split: model guidance only; AP-1014 owns the shared prefix and its coupled readers.

Superseded by separate AP-1014 and AP-1015 to avoid inheriting the combined rework branch.
