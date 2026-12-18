---
id: AP-1037
title: "Attribute Codex driver tokens per turn, recognise argv-list and wrapped commands, and report driver model and context fill"
name: "Split Codex driver tokens by activity"
status: ready
class: standard
depends: [AP-1034]
files: [agent_pipeline/telemetry.py, agent_pipeline/status.py, agent_pipeline/commands/stats.py, tests/test_telemetry.py, tests/fixtures/codex-rollout-turns.jsonl, tests/test_stats_labels.py]
verify: "python3 -m unittest tests.test_telemetry tests.test_stats_labels"
slot: none
priority: P2
type: fix
scope: 2.2-telemetry
source: "2.1.1 soak AA-FB-2 and the driver-model and context observations, 2026-12-18"
---

## Goal

On a Codex driver, `aa stats` put all 6.7M orchestrator tokens in one `other` turn, so the 2.1 activity split told the driver nothing. Book Codex token deltas to the turns whose tool calls produced them, recognise how Codex actually records shell calls, and say plainly what cannot be attributed. Also show which model and how much context the driver is really using.

## Acceptance

1. **Per-turn join:** `_read_codex` assigns a turn id at each turn boundary (`turn_context`, or `event_msg` of type `task_started`/`user_message`, whichever the fixture shows). Each `last_token_usage` delta and every tool call in that segment share the id. Cumulative `total_token_usage` is used only for the conservation check.
2. **Explicit remainder:** when the cumulative total exceeds the sum of the deltas, the difference goes to a new `unattributed` activity (`turns: 0`). The activity totals plus `unattributed` equal `roles.orchestrator.total` exactly. `aa stats` text prints `unattributed=<n>` only when it is non-zero. The five existing bucket keys stay.
3. **Codex shell shapes:** for `shell` calls whose `command` is an argv list such as `["bash", "-lc", X]`, X is the command. A plain list is joined with `shlex.join`.
4. **Wrapped scripts:** when every simple command in a bash call is `bash <file>`, `sh <file>`, `source <file>`, `. <file>` or `./<file>`, and the file is a regular file of at most 64 KiB, its text is scanned once (no recursion) with the existing classifiers. A missing or oversized file adds to `telemetry.wrapped_unreadable` (an int) instead of being guessed.
5. **Driver model and context:** `driver_session` also returns `model` and `effort` from the latest `turn_context`. It returns `context_used` (latest turn's input tokens) and `context_window` (`model_context_window`) when present, otherwise `null`. `format_driver` prints `model=<m>@<effort> ctx=<used>/<window>`.
6. A sanitized fixture `tests/fixtures/codex-rollout-turns.jsonl`, derived from a real local Codex rollout (no prompts, paths or ids), drives red-first tests: the synthetic 3-turn case books `aa run` to `dispatch` and `aa wait` to `wait_poll` with exact conservation. Provider Drift rule: if no real rollout can be inspected, stop with `NEEDS_SOURCE` rather than guess field names. The full gate passes.

## Non-goals

- No time-join against `runs.jsonl` start events for deleted wrapper scripts (parked).
- Claude and Qwen readers stay unchanged apart from shared helper fixes.

## Context

- `agent_pipeline/telemetry.py:473-513` (`_read_codex`; `:509-510` books the cumulative total as one synthetic turn), `:343-355` (`add_orchestrator` without `turn_id`), `:380-383` (a list-form `command` becomes `None`), `:563-572` (`driver_session` tokens only), `:873-904` (`_classify_turn`, `_orchestrator_activities`).
- Reproduced 2026-12-18: a 2-turn synthetic rollout with `aa run` and `aa wait` produced `other: [1, 3100]`, `dispatch: [0, 0]`.
- `agent_pipeline/status.py:97-105` (`format_driver`).
