---
id: AP-1028
title: "Document 2.1 preflight, resource classes, plugin session reload, dual-plugin safety, and Delivery Profile template"
name: "Document plugin reload and setup rules"
status: blocked
class: light
depends: [AP-1027]
files: [README.md, docs/install-and-update.md, templates/delivery-profile.md]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: docs
scope: 2.1-docs
source: "2.0.1 C++20 soak feedback 4.1–4.15, Section 5 (2026-12-17)"
---

## Goal

Update user-facing documentation and the Delivery Profile template for `aa` 2.1 features, plugin session-reload visibility, coexistence alongside legacy `ap` plugins, and cost-of-wrong-answer / resource-class project setup.

## Acceptance

1. `docs/install-and-update.md` (4.14):
   - notes under **Install** and **Migrating from `ap`** (not only **Update**) that Claude Code discovers newly installed or updated plugin skills only after starting a new session / reloading plugins;
   - explains how to tell apart `agents-agent` and legacy `agent-pipeline` skills (`agents-agent:<skill>`) when both plugins remain installed on a shared config volume, preserving all non-destructive migration invariants tested by `PublicDocsTests` (never recommending `pipx uninstall`, `plugin uninstall`, `marketplace remove`, or `rm -rf` in `## Migrating from ap`).
2. `templates/delivery-profile.md` (4.1, 4.2, 4.4, 4.14, Section 5):
   - updates header instructions to note configurable `[project] profile` / `docs/aa-profile.md` / `docs/delivery-profile.md` / `docs/ap-profile.md`;
   - adds a **Backlog Readiness & Resource Classes** section recording the project's ready/dependency-graph command, `shaped` dispatch criteria (`Files`, `Verify`, testable `Acceptance`), and `[limits.resources]` slots (`build`, `audio`, `gate`, etc.);
   - aligns the **Specialist Lanes** table with cost-of-wrong-answer classification and no-brand-rule empirical routing.
3. `README.md`:
   - documents 2.1 CLI capabilities (`aa run --files/--new-file/--require-path` and `--resource`, `aa wait` `worker_status` / `report_path` / `--full-report` / `window_share`, `aa record --hold` / expanded `--cause` / `--gate-status`, `aa stats` orchestrator activity breakdown, and `aa doctor` binary & dual-plugin checks) without altering `@v2.0.1` install pins or `## Version 2.0.1` yet (owned by `AP-1029` and `AP-1030`).
4. `python3 -m unittest tests.test_install_entry` passes (including `PublicDocsTests` personal-path/email and non-destructive migration checks).

## Non-goals

- Do not change `@v2.0.1` tag pins (`AP-1029`) or `## Version` / `CHANGELOG.md` (`AP-1030`).

## Context

- `docs/install-and-update.md:18-91`, `templates/delivery-profile.md:1-44`, `README.md`.
- Coupled doc tests: `tests/test_install_entry.py:432-460` (`PublicDocsTests`).
