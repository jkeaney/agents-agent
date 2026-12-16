---
id: AP-1001
title: "Rename the distribution and command to agents-agent and aa"
name: "Install the aa command"
status: done
class: standard
depends: [AP-996]
files: [pyproject.toml, agent_pipeline/cli.py, bin/ap, bin/aa, tests/test_install_entry.py, tests/test_launcher.py]
verify: "python3 -m unittest tests.test_install_entry tests.test_launcher"
slot: none
priority: P1
type: feat
scope: rebrand
source: "owner rebrand decision"
---

## Goal

Install the aa command from the agents-agent distribution while retaining internal data compatibility.

## Acceptance

- The distribution metadata is agents-agent and installs aa as its command.
- The source launcher and help identify aa; targeted installation tests pass.
- Existing Python import and configuration/state formats remain compatible.

## Non-goals

- No publishing, changes to existing user installations, or unrelated refactoring.
- Public documentation and plugin migration are separate work.

## Context

- The owner changed the public brand after AP-996; AP-990 and AP-991 retain owner-only publication decisions.
