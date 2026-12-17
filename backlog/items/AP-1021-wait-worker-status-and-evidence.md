---
id: AP-1021
title: "Surface structured worker status, full report retrieval, evidence events, and ceiling basis in aa wait"
name: "Separate worker status and full report"
status: done
class: standard
depends: [AP-1020]
files: [agent_pipeline/commands/wait.py, agent_pipeline/supervisor.py, agent_pipeline/scoring/tokens.py, tests/test_wait_status_and_events.py, tests/test_supervisor_fail.py]
verify: "python3 -m unittest tests.test_wait_status_and_events"
slot: none
priority: P1
type: feat
scope: 2.1-wait
source: "2.0.1 C++20 soak feedback 4.6, 4.7, 4.9, 3.1 (2026-12-17)"
---

## Goal

Stop `aa wait` from hiding `BLOCKED` or `STALE_PREMISE` reports behind a plain `"status": "ok"` or a 4000-character truncation cut, record reproducible command+count evidence events, check diff paths against declared `--files`, and expose the exact cache-weighted token count compared against `ceiling`.

## Acceptance

1. **Structured worker status (4.7 & 3.1):** `aa wait` (`agent_pipeline/commands/wait.py`) keeps `"status"` as the supervisor/process outcome (`"ok"`, `"error"`, `"timeout"`, etc.) for backwards compatibility and adds `"worker_status"` (`"done"`, `"blocked"`, `"stale_premise"`, `"partial"`, `"needs_source"`, or `null`), parsed case-insensitively from a structured `STATUS:` line in `rec.report` (or derived from blocking `$AP_RUN_EVENTS`). When `worker_status` is `"blocked"`, `"stale_premise"`, or `"needs_source"`, `payload["blocked"]` is `True`. No automatic retry occurs.
2. **Full report retrieval & scope diff check (4.7 & 4.3):** When `rec.report` is non-empty, `supervisor.py` / `wait.py` writes the untruncated UTF-8 report atomically to `<state_dir>/runs/<run_id>.report.txt` and includes `"report_path"` in `aa wait` JSON. Default `aa wait` keeps `REPORT_MAX_CHARS = 4000` truncation (`"report_truncated": True`), while `aa wait <run_id> --full-report` returns the untruncated `"report"` (`"report_truncated": False`). When `rec.scope_files` or `rec.new_files` is non-empty, `aa wait` includes `"out_of_scope_paths"` listing any `diff_stat["paths"]` outside `set(rec.scope_files) | set(rec.new_files)`.
3. **Command-backed evidence events (4.6):** `supervisor.py` (`EVENT_CATEGORIES`, `_parse_event_line`) accepts category `"evidence"` with `blocking: false`, `summary` (quoted figure/count, ≤ 200 chars), and required `command` (single-line command string without control chars, 1–500 chars). Accepted `"evidence"` events flow through `rec.events` into `aa wait` JSON.
4. **Token ceiling clarity (4.9):** `scoring/tokens.py` exposes `CEILING_BASIS = "fresh+0.1*cache_read"`. `supervisor.py` records `"ceiling_used"` (rounded `ceiling_tokens(rec.usage_norm)`) and `"ceiling_basis": CEILING_BASIS` inside `rec.usage_norm` and `<worktree>/.ap-run/status.json` `ceiling`, so `aa wait` `"tokens"` clearly explains why high-cache-read runs remain below `ceiling`.
5. Red-first tests in `tests/test_wait_status_and_events.py` cover `STATUS: STALE_PREMISE` and `STATUS: BLOCKED` setting `worker_status` and `blocked: true` with `status == "ok"`, `report_path` + `--full-report` on >4000-char reports (keeping existing `REPORT_MAX_CHARS` default tests green), `out_of_scope_paths`, `"evidence"` event validation and rejection of malformed/multiline commands, and `ceiling_used` / `ceiling_basis` on a 17.3M-token (98% cache-read) run under a 10M ceiling.

## Non-goals

- Do not automatically execute worker `evidence` commands in Python (`CLAUDE.md` boundary); reviewers and orchestrators re-run them per `AP-1027`.
- Per-run `window_share` and `cost_source` fields in `aa wait` belong to `AP-1023`.

## Context

- `agent_pipeline/commands/wait.py:14, 51-120, 214-219` (`REPORT_MAX_CHARS`, `_finalize`, `register`).
- `agent_pipeline/supervisor.py:31-36, 254-302, 422-429, 638-643` (`EVENT_CATEGORIES`, `_parse_event_line`, `run_status`, `usage_norm` ceiling fields).
- `agent_pipeline/scoring/tokens.py:82-91` (`fresh_tokens`, `ceiling_tokens`).
- Coupled tests to keep green: `tests/test_cli_and_doctor.py:817-835` and `tests/test_wait_and_run_edges.py:350-365`.
