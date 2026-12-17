---
id: AP-1022
title: "Add held run state with reason, granular package rework causes, and remote gate provenance to aa record"
name: "Hold finished runs and split causes"
status: blocked
class: standard
depends: [AP-1020]
files: [agent_pipeline/commands/record.py, agent_pipeline/state.py, agent_pipeline/status.py, tests/test_record_hold_and_causes.py]
verify: "python3 -m unittest tests.test_record_hold_and_causes"
slot: none
priority: P1
type: feat
scope: 2.1-record
source: "2.0.1 C++20 soak feedback 4.5, 4.8, 4.15, 3.5 (2026-12-17)"
---

## Goal

Let the orchestrator place a finished run on hold with an explicit reason (waiting on a gate, stacked dependency, or owner), break down the dominant `package` rework bucket into actionable sub-causes, and record external/remote gate provenance in the ledger.

## Acceptance

1. **Granular rework causes (4.8 & 3.5):** `agent_pipeline/commands/record.py` expands `REWORK_CAUSES` to `("package", "stale_premise", "package_verify", "package_scope", "model", "environment", "other")`, exports `PACKAGE_CAUSES = ("package", "stale_premise", "package_verify", "package_scope")`, persists `rec.cause = cause` on `RunRecord`, and adds optional `--subtag <TAG>` (matching `^[a-z0-9_-]{1,32}$`) recorded on the ledger event and `RunRecord.subtag`.
2. **Prepared, held state (4.5):** `aa record <run_id>` makes `--outcome` mutually exclusive with `--hold <REASON>` (non-empty single-line reason, ≤ 200 chars). Passing `--hold <REASON>` on a non-live, non-terminal run (`state` in `("exited", "held")`; refuses live or already terminal `landed`/`rework`/`abandoned` runs with exit code 2):
   - sets `rec.state = "held"` and `rec.hold_reason = <REASON>`;
   - leaves the worktree and `task/<run_id>` snapshot branch untouched (`cleaned: false`);
   - appends a `"held"` event to `runs.jsonl` carrying `hold_reason`;
   - allows a later `aa record <run_id> --outcome <landed|rework|abandoned>` to transition the held run to terminal state and clean up its worktree normally.
3. **Status separation (4.5):** `state.pending_record(repo)` excludes `r.state == "held"`, `state.held_runs(repo)` returns runs with `r.state == "held"`, and `status.py` includes `"held"` (with `hold_reason` and `age_s`) separately from `"pending_record"` in `aa status --json` and compact output (`held=N`). Because `wait.py` only emits unreported `"exited"` / `"failed"` runs, held runs are not re-emitted by `aa wait --next`.
4. **External / remote gate provenance (4.15):** `aa record` accepts optional `--gate-status` (`pass`, `fail`, `remote_pass`, `remote_fail`, `skipped`) and `--gate-note <TEXT>` (≤ 200 chars) alongside either `--hold` or `--outcome`, storing `gate_status` and `gate_note` on `RunRecord` and in the `runs.jsonl` event.
5. Red-first tests in `tests/test_record_hold_and_causes.py` cover holding an exited run, updating its hold reason, verifying `aa status` separates `held` from `pending_record` and `aa wait --next` stays idle, transitioning `held` -> `landed` (cleaning worktree), refusing `--hold` on live or terminal runs, recording each new `PACKAGE_CAUSES` value + `--subtag`, and recording `remote_pass` / `remote_fail` gate status.

## Non-goals

- Router consumption of `PACKAGE_CAUSES` belongs to `AP-1023`.

## Context

- `agent_pipeline/commands/record.py:14, 17-32, 96-177` (`REWORK_CAUSES`, `register`, `run`).
- `agent_pipeline/state.py:12-13, 270-293, 341-343, 441-442` (`TERMINAL_STATES`, `RunRecord`, `RECORD_FIELDS`, `pending_record`).
- `agent_pipeline/status.py:66-73, 119-168` (`_run_row`, `status`, `format_compact`).
