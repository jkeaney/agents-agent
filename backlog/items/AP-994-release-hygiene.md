---
id: AP-994
title: "Correct the release runbook link and ignore build outputs"
name: "Tidy release documentation"
status: done
class: light
depends: []
files: [README.md, .gitignore]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P2
type: docs
scope: launch
source: "1.9 public launch review"
---

## Goal

Make release documentation point to the current process and keep normal build output out of the working tree.

## Acceptance

- README links to docs/release-process.md as its release runbook.
- Root build/ and dist/ outputs are ignored.
- The targeted tests pass.

## Non-goals

- No distribution channel or publication decisions.

## Context

- The previous review records both issues in docs/retros/ap19-review.md.
