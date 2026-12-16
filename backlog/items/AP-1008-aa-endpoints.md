---
id: AP-1008
title: "Set public metadata and reproducible devcontainer install"
name: "Set public endpoints"
status: done
class: standard
depends: [AP-1001]
files: [pyproject.toml, templates/devcontainer.json, references/devcontainer.md, tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: fix
scope: rebrand
source: "owner public repository decision"
---

## Goal

Point package metadata and devcontainer onboarding at the planned separate public repository.

## Acceptance

- Project metadata URLs use jkeaney/agents-agent.
- The devcontainer installs from that repository at the proposed v2.0.0 tag.
- Regression tests pass without claiming the tag already exists.

## Non-goals

- No publication, release tagging or shared container changes.

## Context

- The old private repository and its tags remain unchanged.

Reclassified after repeated rework: specify and verify isolated-first plugin setup before redispatch. Rework branch is task/run-20261216-030445-cabc74.

Specification: show isolated configuration installation and verification first; describe shared configuration setup separately and only on explicit user intent. The local isolated CLI smoke succeeded at preparation version 1.9.1.
