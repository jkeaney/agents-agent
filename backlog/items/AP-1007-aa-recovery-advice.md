---
id: AP-1007
title: "Update recovery commands shown by doctor"
name: "Correct recovery advice"
status: done
class: standard
depends: [AP-1001]
files: [agent_pipeline/status.py, tests/test_stale_runs.py]
verify: "python3 -m unittest tests.test_stale_runs"
slot: none
priority: P1
type: fix
scope: rebrand
source: "aa command rename review"
---

## Goal

Ensure stale-run recovery guidance uses the installed aa command.

## Acceptance

- Doctor findings recommend aa doctor --fix instead of the removed ap command.
- Existing process safety and recovery behavior are preserved and tested.

## Non-goals

- No changes to signalling, liveness, state formats, or publication.

## Context

- AP-1001 renamed the executable.
