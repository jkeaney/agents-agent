---
id: AP-997
title: "Sanitize personal details in historical documents"
name: "Sanitize personal details in historical documents"
status: done
class: standard
depends: []
files: [docs/plans/2026-12-10-ap-update-prompt.md, docs/archive/plans/2026-11-19-v1.1-sprint-prompt.md, docs/archive/plans/pilot-prompts-1.1.0.md, docs/retros/ap19-review.md]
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

- Remove personal email addresses and personal home paths from all four scoped documents, including quoted audit findings; preserve useful non-sensitive context and avoid repeating personal details in reports.
- The targeted verification command passes.

## Non-goals

- No external publication or changes to private refs.

## Context

- AP-990 and AP-991 remain owner-only launch checklists.

Independent review objected to generic references to a removed path; inspection confirmed those references contain no personal path. Internal-project names remain subject to separate sanitation and final review.
