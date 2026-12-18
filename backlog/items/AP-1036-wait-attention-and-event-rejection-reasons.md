---
id: AP-1036
title: "aa wait puts the worker's own status first, explains rejected run events by reason and line, and counts evidence"
name: "Explain rejected worker evidence"
status: ready
class: standard
depends: []
files: [agent_pipeline/supervisor.py, agent_pipeline/state.py, agent_pipeline/commands/wait.py, tests/test_wait_status_and_events.py, tests/test_wait_attention.py, tests/test_supervisor_fail.py]
verify: "python3 -m unittest tests.test_wait_status_and_events tests.test_wait_attention tests.test_supervisor_fail"
slot: none
priority: P1
type: feat
scope: 2.2-wait
source: "2.1.1 soak AA-FB-5 and AA-FB-3, 2026-12-18"
---

## Goal

One soak run returned `"events":[],"events_rejected":11`, and nobody could tell why. Another returned transport `"status":"ok"` above `"worker_status":"partial"`. The driver has to see the semantic result first and know exactly which event lines were refused, without any worker text being echoed back.

## Acceptance

1. **Reason codes:** `_parse_event_line` returns a reason code instead of a bare `None` on every refusal. `read_run_events` returns `(accepted, rejected, reasons)`, where `reasons` is a list of `{"line": <1-based line>, "reason": <code>}` capped at 20 entries, while `rejected` still counts all refusals. The codes are a fixed set: `bad_json`, `not_object`, `missing_key`, `unknown_key`, `bad_category`, `summary_empty`, `summary_too_long`, `summary_multiline`, `blocking_not_bool`, `seconds_invalid`, `command_missing`, `command_too_long`, `command_multiline`, `command_not_evidence`, `paths_invalid`, `path_absolute`, `path_parent`, `path_never_send`, `over_count`, `duplicate_silence`, `file_truncated` and `unreadable`. No reason includes worker-supplied text, keys or paths. A test feeds one line per code and asserts the code and line number.
2. Every caller of `read_run_events` (`supervisor.py:511`, `commands/wait.py` `_live_events`) is updated. `RunRecord` gains `events_rejected_reasons: list` (default `[]`), persisted alongside `events_rejected`. Old run records without the field still load.
3. **Wait output:** whenever `events_rejected > 0`, finished and timeout payloads add `events_rejected_reasons` (a `{code: count}` map) and `events_rejected_lines` (up to 20 `[line, code]` pairs). `events_rejected` stays an int.
4. **Semantic first:** the finished payload's JSON key order begins `run_id`, `item_id`, `worker_status`, `attention`, `status`. `attention` is a sorted list built from these codes: `worker_<status>` for any `worker_status` other than `done`; `no_status_line` when `worker_status` is `null`; `events_rejected`; `out_of_scope`; `snapshot_failed`; `no_evidence` when `worker_status` is `done` or `partial` and no `evidence` event was accepted. It is `[]` when nothing applies. A new `evidence_events` int counts accepted `evidence` events. The existing keys keep their values. A test pins the key order and each code.
5. Red-first tests in `tests/test_wait_attention.py` and the extended `tests/test_wait_status_and_events.py` cover items 1 to 4, including a `never_send` path refusal whose reason does not reveal the path. The full gate passes.

## Non-goals

- Does not change event validation rules or limits, and accepts nothing that is rejected today.
- Does not parse reviewer `APPROVE`/`REJECT` lines (parked policy in `backlog/PARKING.md`).
- Docs and the prompt-standard example belong to `AP-1039`.

## Context

- `agent_pipeline/supervisor.py:31-37` (limits), `:295-347` (`_parse_event_line` returns `None` on every failure), `:380-462` (`read_run_events` counts only), `:511`.
- `agent_pipeline/commands/wait.py:17-25` (`_worker_status`), `:86-97` (`_events_fields`, `_live_events`), `:134-150` (payload starts with transport `status`).
- `agent_pipeline/state.py:289` (`events_rejected`), `:424` (persisted fields).
- `references/prompt-standard.md:88,102` already state the 200 and 500 character limits.
