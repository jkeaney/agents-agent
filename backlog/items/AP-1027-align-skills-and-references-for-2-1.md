---
id: AP-1027
title: "Update skills and references for critical-path triage, shaped readiness, 2.1 preflight/resources, and model selection"
name: "Align skills with critical-path rules"
status: blocked
class: standard
depends: [AP-1023, AP-1025, AP-1026]
files: [skills/orchestrate/SKILL.md, skills/triage/SKILL.md, skills/onboard/SKILL.md, skills/review/SKILL.md, references/prompt-standard.md, references/onboard.md]
verify: "python3 -m unittest tests.test_install_entry"
slot: none
priority: P1
type: docs
scope: 2.1-skills
source: "2.0.1 C++20 soak feedback 4.1, 4.4, 4.6, 4.14, Section 5, Q7.1 (2026-12-17)"
---

## Goal

Align `aa`'s four skills and two reference guides with the 2.1 execution mechanics and the 2.0.1 soak findings: critical-path and transitive-unblock wave ordering, `shaped` vs graph-ready separation, `--files` / `--resource` dispatch flags, `worker_status` and `--hold` handling, verifiable count commands, flexible Delivery Profile paths, and the 6-point empirical model-selection ruling.

## Acceptance

1. **Critical-path & shaped readiness (`skills/triage/SKILL.md`, `skills/onboard/SKILL.md`, `references/onboard.md`) (4.1, 4.4, Q7.1):**
   - `triage/SKILL.md` separates **graph-ready (`unblocked`)** from **dispatchable (`shaped`)** (requiring verified `Files:`, `Verify:`, testable `Acceptance`, `class`, and resource needs at live HEAD), and instructs orchestrators working with external JSON queues/adapters to persist a `shaped` / `triage` status on rows so unshaped rows are not re-read every turn.
   - `triage/SKILL.md` adds wave-ordering rules for large ready frontiers: compute or query `blocked_by` transitive unblock count and critical-path chain depth once per wave, dispatch high-fan-out blockers and critical-path heads first, and hold non-critical items that would take a file or `[limits.resources]` slot needed by a critical-path item this wave.
   - `onboard/SKILL.md` and `references/onboard.md` ask for and record the project's backlog ready/dependency command, `[limits.resources]` caps, `[project] require_scope`, and `[project] profile` path.
2. **Model-selection ruling (`skills/triage/SKILL.md`, `references/prompt-standard.md`) (Section 5):**
   - Codifies the 6 rules without duplicating prose across files: no brand rules; classify by cost of a wrong answer (high blast radius / subtle math/audio/architecture/review -> `large` or pinned strong model; low blast radius where gate catches misses cheaply -> `small`/`medium`); pick cheapest empirically reliable model by class; provider balance is a tie-break only; keep `--model` on rework when `--cause` is in `PACKAGE_CAUSES` or `environment`.
3. **2.1 loop, status, hold & verifiable counts (`skills/orchestrate/SKILL.md`, `references/prompt-standard.md`, `skills/review/SKILL.md`) (4.2, 4.3, 4.5, 4.6, 4.7, 4.8, 4.14):**
   - `orchestrate/SKILL.md` uses `delivery_profile` from `aa doctor --quick --json` (or `CLAUDE.md`), passes `--files` / `--new-file` / `--require-path` and `--resource` on `aa run`, checks `worker_status` (`blocked` / `stale_premise` fix the package rather than looping retries; `report_path` / `--full-report` when truncated), uses `aa record --hold <reason>` when waiting on gate/dependency/owner, and lists the expanded rework causes (`stale_premise`, `package_verify`, `package_scope`, `package`, `model`, `environment`, `other`).
   - `skills/orchestrate/SKILL.md` stays strictly **≤ 380 words** (`wc -w skills/orchestrate/SKILL.md` ≤ 380) and all relative backtick links in `skills/*/SKILL.md` resolve (`test_install_entry.py`).
   - `references/prompt-standard.md` documents the `$AP_RUN_EVENTS` `"evidence"` event (`command` + `summary`) for quoted counts/figures, and `skills/review/SKILL.md` adds a check requiring quoted counts/measurements to carry their command and be checked against the snapshot/gate output.

## Non-goals

- User-facing `README.md`, `docs/install-and-update.md`, and `templates/delivery-profile.md` edits belong to `AP-1028`.

## Context

- `CLAUDE.md:41-42` (`skills/orchestrate/SKILL.md` strictly ≤ 380 words; zero rule duplication across files).
- `skills/orchestrate/SKILL.md:1-39`, `skills/triage/SKILL.md:1-44`, `skills/onboard/SKILL.md:1-17`, `skills/review/SKILL.md:1-50`.
- `references/prompt-standard.md:1-106`, `references/onboard.md:1-43`.
- Coupled packaging/link check: `tests/test_install_entry.py:114-129, 295-302`.
