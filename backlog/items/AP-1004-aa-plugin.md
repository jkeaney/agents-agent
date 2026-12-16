---
id: AP-1004
title: "Register the renamed plugin with legacy detection"
name: "Migrate the Claude plugin"
status: done
class: heavy
depends: [AP-1001]
files: [.claude-plugin/plugin.json, .claude-plugin/marketplace.json, agent_pipeline/commands/doctor.py, tests/test_cli_and_doctor.py, tests/test_ap18_upgrade.py]
verify: "python3 -m unittest tests.test_cli_and_doctor tests.test_ap18_upgrade"
slot: none
priority: P1
type: fix
scope: rebrand
source: "owner aa rebrand"
---

## Goal

Give the renamed plugin a consistent identity and detect previous installations without touching shared state.

## Acceptance

- Plugin and marketplace identify as agents-agent.
- Doctor detects new and legacy entries and gives appropriate update or migration advice.
- The intended public marketplace slug is used, and regression tests pass.

## Non-goals

- No shared plugin installation changes or publication.

## Context

- Maintain compatibility with both previous marketplace names; AP-990 owns live installation checks.
