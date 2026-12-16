---
id: AP-990
title: "Approve the public history and verify the GitHub release"
name: "Publish the reviewed GitHub release"
status: parked
depends: []
class: standard
files: [backlog/items/AP-990-public-launch.md]
verify: "python3 tools/release_check.py --remote && python3 tools/run_tests.py --budget 180"
slot: none
priority: P1
type: chore
scope: 1.9-release
source: "2026-12-16 review of v1.8.4 and v1.9.0"
---

## Goal

Decide which content can become public before changing visibility. Parked for owner execution only. Resume on explicit owner approval and record the outcome here without sensitive data.

## Acceptance

- Review the actual tagged tree including the audit itself, archived prompts, backlog, author metadata, deleted files and all exposed branches and tags. Scan reachable history for secrets and review CI logs and artifacts. Resolve any exposures before launch.
- Record acceptance of the existing trail or prepare a separately approved sanitized source and rescan it. A squash retains current files and old public refs can retain history.
- In a clean candidate checkout run the verify command, independently compare origin main and both tags to the reviewed hashes with git ls-remote, and confirm Actions passed on Python 3.11 and 3.12. Investigate missing or failed jobs.
- With explicit approval for the chosen repository, make it public and verify anonymous clone and tag resolution. Publish GitHub release notes against the approved tag with the tested Git install URL and AP-991 channel decision.
- From a fresh environment install the tagged Git URL via pipx, check ap --version and ap doctor --quick --json, and exercise the container template. Verify fresh Claude marketplace installation and migration from the legacy name in isolated configs. Record URLs, versions and results.

## Non-goals

No automated visibility changes, history rewrites, tag moves or package uploads. AP-991 owns PyPI.

## Context

docs/retros/ap19-review.md:43-44,99,131 repeats personal details in the committed report. Removing only the three prompts leaves those details visible. See docs/release-process.md:24-34 and .github/workflows/ci.yml:14-41.

Owner selected a separately sanitized public history on 2026-12-16; keep the existing repository and its refs private. Public destination and publication operations remain undecided. A fresh audit must cover the final public tree and its new history. Anonymous Actions API access returned 404; hosted jobs, logs and artifacts remain unverified.

The owner selected `jkeaney/agents-agent` as the intended separate public repository. This preparation repository contains unsanitized history and must not be pushed. A clean public root has not yet been created.
