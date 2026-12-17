---
id: AP-1032
title: "Prepare 2.1.1 patch release: move pins to @v2.1.1, bump version surfaces, and pass bare-PATH double gate"
name: "Prepare patch release for CI fix"
status: blocked
class: light
depends: [AP-1031]
files: [agent_pipeline/__init__.py, .claude-plugin/plugin.json, CHANGELOG.md, README.md, docs/install-and-update.md, references/devcontainer.md, templates/devcontainer.json, tests/test_install_entry.py]
verify: "python3 -m unittest tests.test_release_check tests.test_install_entry"
slot: none
priority: P1
type: chore
scope: 2.1-ci-hotfix
source: "docs/release-process.md patch rule after v2.1.0 CI failure (2026-12-17)"
---

## Goal

Prepare the `2.1.1` patch release candidate per `docs/release-process.md` (never moving or reusing the published `v2.1.0` tag): move current-release Git pins from `@v2.1.0` to `@v2.1.1`, bump all four version surfaces to `2.1.1`, record the CI fix honestly in `CHANGELOG.md`, and pass the full test gate under both standard and bare (`PATH=/usr/bin:/bin`) environments before owner approval to tag and push `v2.1.1`.

## Acceptance

1. Move current-release `@v2.1.0` install/container pins to `@v2.1.1` across `templates/devcontainer.json`, `references/devcontainer.md`, `docs/install-and-update.md`, `README.md`, and the three coupled pin assertions in `tests/test_install_entry.py` (preserving all `PublicDocsTests` and `DevcontainerTemplateTests` invariants).
2. Bump `agent_pipeline/__init__.py` (`__version__ = "2.1.1"`), `.claude-plugin/plugin.json` (`"version": "2.1.1"`), `README.md` (`## Version 2.1.1`), and add `## [2.1.1]` at the top of `CHANGELOG.md` documenting the `AP-1031` GitHub Actions bare-`PATH` `doctor --quick` test hermeticity fix (and noting honestly that `v2.1.0` was tagged and pushed, its GitHub Actions run exposed the non-hermetic host-`PATH` assumption in four `doctor --quick` tests, and `v2.1.1` awaits owner approval before tagging/pushing).
3. `skills/orchestrate/SKILL.md` stays `<= 380` words, `python3 tools/run_tests.py --budget 120` passes twice (including under `PATH=/usr/bin:/bin`), and `python3 tools/release_check.py --remote` passes once committed cleanly.

## Non-goals

- Never move, delete, or overwrite tag `v2.1.0`.
- Do not run `git tag` or `git push` without explicit owner approval.

## Context

- `docs/release-process.md:12, 18-39`.
- `tools/release_check.py:33-60`.
- `tests/test_install_entry.py:150, 173, 461`.
