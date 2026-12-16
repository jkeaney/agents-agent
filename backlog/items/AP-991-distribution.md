---
id: AP-991
title: "Resolve the existing PyPI project name before distributing the CLI"
name: "Choose a safe package install path"
status: parked
depends: []
class: standard
files: [backlog/items/AP-991-distribution.md]
verify: "python3 tools/release_check.py --remote && python3 tools/run_tests.py --budget 180"
slot: none
priority: P1
type: chore
scope: 1.9-release
source: "2026-12-16 review of v1.8.4 and v1.9.0"
---

## Goal

Choose Git-only delivery or establish a distinct, authorized distribution identity before upload. Parked for owner execution only. Resume on explicit owner approval and record the outcome here without sensitive data.

## Acceptance

- Record the owner decision. For Git-only delivery, verify the pinned Git install and document that bare pip or pipx installation by the current name can fetch a different project. Close without uploading.
- For PyPI, confirm project identity and publishing rights. If unrelated, select an available distribution name and track metadata, tests, upgrade instructions and docs in a new patch release. Test coexistence with the old Git install and the ap command.
- For an approved upload, complete AP-990 privacy review first. Build wheel and sdist from the clean approved tag, run twine check --strict, inspect contents and metadata, install both in isolation and check bundled assets, version and doctor. Record hashes.
- Only with explicit upload approval publish those artifacts, compare index hashes, then install the exact version from PyPI in a fresh environment and record the project URL and smoke results.

## Non-goals

No overwrite or reuse of an unrelated project. AP-990 owns GitHub visibility. Implementation changes require separate scope.

## Context

pyproject.toml:6 and https://pypi.org/project/agent-pipeline/ use the same name. On 2026-12-16 the index described a fluent builder API at 0.1.0. Ownership is unverified. tests/test_install_entry.py:1 covers local installation.

On 2026-12-16 the owner requested a new distribution name while retaining the `ap` executable. The name is pending; a PyPI lookup is not a reservation or upload authorization.

The owner subsequently chose the distribution name `agents-agent` and executable `aa`; PyPI returned 404 on 2026-12-16, which is not a reservation. The release is being reshaped as a breaking 2.0.0 candidate; upload remains unapproved.
