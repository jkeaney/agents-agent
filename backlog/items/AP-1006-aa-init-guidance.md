---
id: AP-1006
title: "Update initialization guidance for aa"
name: "Correct setup guidance"
status: done
class: standard
depends: [AP-1001]
files: [agent_pipeline/init.py, tests/test_init_force.py]
verify: "python3 -m unittest tests.test_init_force"
slot: none
priority: P1
type: fix
scope: rebrand
source: "aa command rename review"
---

## Goal

Ensure initialization guides users to an installed executable.

## Acceptance

- Initial and repeated initialization output and JSON recommend aa doctor.
- Existing config and AGENTS markers remain compatible and regression tests pass.

## Non-goals

- No change to config schema, state files, or publication.

## Context

- AP-1001 renamed the executable.
