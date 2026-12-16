---
id: AP-995
title: "Prepare version 1.9.1 for the launch fixes"
name: "Prepare patch release"
status: done
class: light
depends: [AP-992, AP-993, AP-994]
files: [agent_pipeline/__init__.py, .claude-plugin/plugin.json, CHANGELOG.md, README.md]
verify: "python3 -m unittest tests.test_release_check"
slot: none
priority: P1
type: chore
scope: launch
source: "release process and post-1.9.0 fixes"
---

## Goal

Give the changes after the immutable 1.9.0 tag a new patch version.

## Acceptance

- Version metadata and the README heading agree on 1.9.1.
- Changelog describes the release verification, marketplace and documentation fixes without claiming unperformed launch checks.
- Targeted tests pass.

## Non-goals

- No tags, pushes, public repository creation or package uploads.
- Distribution naming and privacy sanitation remain separate owner-guided work.

## Context

- Follow docs/release-process.md and preserve v1.8.4 and v1.9.0.
