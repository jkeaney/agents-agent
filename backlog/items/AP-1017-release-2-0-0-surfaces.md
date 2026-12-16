---
id: AP-1017
title: "Set version 2.0.0 across package, plugin, changelog and README"
name: "Version 2.0.0 candidate"
status: done
class: light
depends: [AP-1002, AP-1015, AP-1016]
files: [agent_pipeline/__init__.py, .claude-plugin/plugin.json, CHANGELOG.md, README.md, tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_install_entry && python3 tools/release_check.py"
slot: none
priority: P1
type: chore
scope: rebrand
source: "owner rebrand decision: breaking command rename"
---

## Goal

Make the local candidate read as 2.0.0 everywhere the release check looks, without publishing anything.

## Acceptance

- `__version__`, `plugin.json`, the top CHANGELOG section and the README heading all say 2.0.0, and `tools/release_check.py` (local mode) passes.
- The 2.0.0 CHANGELOG entry states the breaking change (`ap` becomes `aa`, package and plugin renamed), what is intentionally unchanged (`.agent-pipeline.toml`, AP_* variables, state and ledger formats), and non-destructive migration; it does not claim any tag, release or PyPI upload exists.
- Full gate passes.

## Non-goals

- No tag, push, release or PyPI action (owner-only, AP-990 and AP-991).

## Context

- Devcontainer and docs already pin `@v2.0.0`; the tag stays pending publication.
