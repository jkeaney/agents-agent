---
id: AP-1018
title: "Remove private project names and personal absolute paths from historical docs"
name: "Sanitize historical docs"
status: cancelled
class: light
depends: []
files: [backlog/archive/AP-24-class-deadline-cap-test.md, backlog/archive/AP-342-concurrent-verifies-of-one-run-agree.md, backlog/archive/AP-435-profile-a-project-before-work-starts.md, backlog/archive/AP-685-start-a-new-measurement-at-each-release.md, backlog/archive/AP-963-one-dev-container-recipe.md, backlog/items/AP-986-depersonalize-docs-and-container-template.md, backlog/items/AP-989-release-1-9-0-public-candidate.md, docs/archive/research/2026-11-22-recommendations.md, docs/retros/2026-12-15-devcontainer-review.md, docs/retros/ap18-integration.md, docs/retros/ap19-review.md]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: docs
scope: privacy
source: "2.0 privacy scan of the preparation tree"
---

## Goal

Make the public tree free of private project names and personal absolute paths in historical docs, without rewriting meaning.

## Acceptance

- a scan for the private project name finds nothing; each hit is replaced by a neutral phrase such as "a client project" so sentences still read correctly.
- No file in the list contains a `/home/<user>` or `/Users/<user>` path; container paths such as `/workspaces/...` that describe the dev-container layout stay.
- Ticket ids, numbers, hashes, run ids and quoted tool output are not altered other than the removed names and paths.
- The report names the files changed and counts replacements, without repeating the removed values.
- Targeted and full gates pass.

## Non-goals

- No history rewrite, no change to owner-chosen public identity (`jkeaney/agents-agent`), no code changes.

## Context

- Final clean-root export and full-ref audit remain owner-gated (AP-990).

- Cancelled 2026-12-16: scan found only generic idioms (an idiom) and the generic `/home/vscode` container user; no private names or personal paths remain in the listed files.
