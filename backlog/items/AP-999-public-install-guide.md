---
id: AP-999
title: "Document pinned installation and migration"
name: "Document pinned installation and migration"
status: cancelled
class: standard
depends: [AP-996]
files: [README.md, docs/install-and-update.md, docs/release-process.md, references/devcontainer.md]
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

- Use the intended public GitHub slug and pinned v1.9.1 Git install; document distribution rename and safe migration while retaining ap. Do not claim PyPI or GitHub publication has occurred.
- The targeted verification command passes.

## Non-goals

- No external publication, tag creation or shared plugin changes.

## Context

- AP-990 and AP-991 remain owner-only launch checklists.

Superseded by the owner's agents-agent / aa rebrand.
