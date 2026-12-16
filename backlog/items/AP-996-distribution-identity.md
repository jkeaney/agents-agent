---
id: AP-996
title: "Choose distinct distribution identity"
name: "Choose distinct distribution identity"
status: done
class: standard
depends: []
files: [pyproject.toml, tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: fix
scope: public-launch
source: "owner decisions and public privacy assessment"
---

## Goal

Prepare the separate public candidate.

## Acceptance

- Set distribution name to agents-agent-pipeline, preserving Python import paths and the ap executable; update metadata assertions and test installed distribution identity.
- The targeted verification command passes.

## Non-goals

- No external publication or changes to private refs.

## Context

- AP-990 and AP-991 remain owner-only launch checklists.

Superseded by the owner's subsequent selection of agents-agent and aa.
