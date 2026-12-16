---
id: AP-1003
title: "Rebrand orchestrator and onboarding instructions"
name: "Rebrand orchestrator and onboarding instructions"
status: done
class: standard
depends: []
files: [skills/orchestrate/SKILL.md, skills/onboard/SKILL.md, skills/triage/SKILL.md, references/onboard.md, references/prompt-standard.md, references/providers.md]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: docs
scope: rebrand
source: "owner rebrand decision"
---

## Goal

Prepare the public candidate for the aa command.

## Acceptance

- Change runnable command examples to aa, preserve configuration compatibility, and keep the orchestrate skill at 380 words or fewer.
- Targeted tests pass.

## Non-goals

- No publication, changes to private refs or unrelated refactoring.

## Context

- AP-990 and AP-991 retain owner-only publication decisions.
