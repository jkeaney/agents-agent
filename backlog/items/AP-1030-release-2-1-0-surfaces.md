---
id: AP-1030
title: "Bump version surfaces to 2.1.0, write CHANGELOG entry, and pass double gate and release_check"
name: "Prepare next minor release surfaces"
status: blocked
class: light
depends: [AP-1029]
files: [agent_pipeline/__init__.py, .claude-plugin/plugin.json, CHANGELOG.md, README.md]
verify: "python3 -m unittest tests.test_release_check tests.test_install_entry && python3 tools/release_check.py"
slot: none
priority: P1
type: chore
scope: 2.1-release
source: "docs/release-process.md for 2.1.0 candidate (2026-12-17)"
---

## Goal

Prepare the local `2.1.0` release commit across all four version surfaces verified by `tools/release_check.py`, summarizing every 2.1 soak improvement honestly in `CHANGELOG.md` and verifying the full test gate twice before requesting owner approval to tag and push.

## Acceptance

1. `agent_pipeline/__init__.py` (`__version__ = "2.1.0"`), `.claude-plugin/plugin.json` (`"version": "2.1.0"`), `README.md` (`## Version 2.1.0`), and `CHANGELOG.md` (`## [2.1.0]`) all agree on `2.1.0`.
2. `CHANGELOG.md` `## [2.1.0]` summarizes in plain words:
   - `aa run` path preflight (`--files`, `--new-file`, `--require-path`, `[project] require_scope`) and in-flight file-overlap refusal;
   - `[limits.resources]` concurrency slots, `max_parallel` enforcement, and supervisor `"queued"` slot waiting;
   - `aa wait` structured `worker_status`, `report_path` / `--full-report`, `out_of_scope_paths`, `"evidence"` run events, `ceiling_used` / `ceiling_basis`, and `window_share`;
   - `aa record --hold <reason>`, granular `PACKAGE_CAUSES` (`stale_premise`, `package_verify`, `package_scope`) + `--subtag`, and `--gate-status` / `--gate-note`;
   - empirical per-class router fixes (package/environment fault immunity, purpose-tier reference pricing and `unpriced`/`unmeasured` flags, `busy_executors` tie-break, reviewer class inheritance);
   - `aa stats` orchestrator activity token breakdown and per-run flat-plan quota draw;
   - `aa doctor` `--quick` binary detection, full provider listing, dual-plugin warning, `[project] profile` discovery, and portable worker-safe `aa init --agents`;
   - critical-path wave triage and `shaped` readiness guidance in skills and Delivery Profile template;
   - honest statement of any checks not yet exercised (no tag/push/PyPI upload claimed prior to owner approval).
3. `skills/orchestrate/SKILL.md` is verified at **≤ 380 words**, `python3 tools/run_tests.py --budget 120` passes twice consecutively with zero `FLAKY` units, and `python3 tools/release_check.py --remote` passes once committed cleanly.

## Non-goals

- Do **not** run `git tag`, `git push`, GitHub release creation, or PyPI upload; stop and present the release decision sheet for explicit owner approval per `docs/release-process.md`.

## Context

- `docs/release-process.md:18-39` and `tools/release_check.py:33-60`.
- `agent_pipeline/__init__.py`, `.claude-plugin/plugin.json`, `CHANGELOG.md`, `README.md`.
