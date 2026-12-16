---
id: AP-998
title: "Update public metadata and container endpoints"
name: "Update public metadata and container endpoints"
status: cancelled
class: standard
depends: [AP-996]
files: [pyproject.toml, SECURITY.md, templates/devcontainer.json, tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: docs
scope: public-launch
source: "owner distribution and public repository decisions"
---

## Goal

Prepare correct public distribution details for the separate repository.

## Acceptance

- Use jkeaney/agents-agent-pipeline in metadata and security advisory links; pin devcontainer Git installation to v1.9.1, and update tests.
- The targeted verification command passes.

## Non-goals

- No external publication, tag creation or shared plugin changes.

## Context

- AP-990 and AP-991 remain owner-only launch checklists.

Superseded by the owner's agents-agent / aa rebrand.
