---
id: AP-1005
title: "Recognize aa polling while retaining historical telemetry"
name: "Preserve polling telemetry"
status: done
class: heavy
depends: [AP-1001]
files: [agent_pipeline/telemetry.py, tests/test_telemetry.py]
verify: "python3 -m unittest tests.test_telemetry"
slot: none
priority: P1
type: fix
scope: rebrand
source: "aa command rename review"
---

## Goal

Recognize polling under both the new and historical executable names without corrupting telemetry.

## Acceptance

- Poll-only turns and double-read exclusions recognize aa wait and aa status, including absolute executable paths.
- Existing ap telemetry remains readable and unchanged.
- Targeted regression tests pass.

## Non-goals

- No changes to telemetry formats or unrelated behavior.

## Context

- The executable was renamed in AP-1001; historical transcripts continue to contain ap.
