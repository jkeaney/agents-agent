---
id: AP-1024
title: "Report orchestrator tokens by activity and flat-plan per-run quota draw in aa stats"
name: "Split driver tokens by activity"
status: ready
class: standard
depends: []
files: [agent_pipeline/telemetry.py, agent_pipeline/commands/stats.py, tests/test_telemetry.py, tests/test_stats_labels.py]
verify: "python3 -m unittest tests.test_telemetry tests.test_stats_labels"
slot: none
priority: P1
type: feat
scope: 2.1-telemetry
source: "2.0.1 C++20 soak feedback 4.10, 4.11 (2026-12-17)"
---

## Goal

Break down `orchestrator_tokens` and `tokens_per_landing` in `aa stats` by actual orchestrator activity (`shaping_repair`, `dispatch`, `wait_poll`, `gate_verify`, `other`) so shaping overhead is separated from dispatch and landing mechanics, and surface per-run flat-plan quota draw (`window_share`) and pricing status in `aa stats --runs`.

## Acceptance

1. **Disjoint orchestrator activity attribution (4.10):** `agent_pipeline/telemetry.py` tracks per-turn `(total, cache_read)` on `_Tracker` and classifies each orchestrator turn into exactly one disjoint bucket so the 5 buckets sum to `roles["orchestrator"]["total"]`:
   - `wait_poll`: turns whose tool calls are all polling/waiting commands (`_poll_kind`: `aa wait`, `aa status`, `ap wait`, `ap status`, `sleep`);
   - `dispatch`: turns invoking `aa run` / `aa build` (or `ap run` / `ap build`) in bash tool calls;
   - `gate_verify`: turns (not in `dispatch`) running the configured `gate`, `aa record` / `ap record`, `git merge`, `git diff`, or test runners (`pytest`, `unittest`, `ctest`, `cargo test`, `go test`, `npm test`);
   - `shaping_repair`: remaining turns with file read/grep/glob/edit/write or backlog/script bash calls;
   - `other`: turns with no tool calls (pure conversation/reasoning).
2. `summarize_detail` returns `orchestrator_activities` mapping each of the 5 buckets to `{"turns": int, "total": int, "cache_read": int | None, "remaining": int | None, "per_landed_builder": float | None}`, exposed in `aa stats --json` under `telemetry.orchestrator_activities` and printed as a compact `orchestrator activities:` breakdown in `aa stats` text output.
3. **Flat-plan per-run quota draw & unpriced flag (4.11):** `_per_run_rows` in `agent_pipeline/commands/stats.py` attaches `"window_share"` (cleaned numeric window deltas from `runs.jsonl`, e.g. `{"5h": 0.012, "weekly": 0.003}`, or `None` when unmeasured) and `"unpriced"` (`True` when the resolved catalogue model has no `price` table and `measured_cost_usd` is `None`), rendering `share=<window_share>` and `unpriced` in `aa stats --runs` text output. Also recognizes `aa reject` / `aa record --outcome rework` alongside `ap` in `_AP_REJECT_RE` (`telemetry.py:15`).
4. Red-first tests in `tests/test_telemetry.py` and `tests/test_stats_labels.py` verify that a multi-turn synthetic session splits tokens across `shaping_repair`, `dispatch`, `wait_poll`, `gate_verify`, and `other` with exact sum conservation (`sum(bucket.total) == orchestrator.total`), verifies `per_landed_builder` ratios, and verifies `aa stats --runs` JSON and text outputs show `window_share` and `unpriced`.

## Non-goals

- Do not alter historical `legacy_tokens_per_landing` or existing top-level `telemetry` keys.

## Context

- `agent_pipeline/telemetry.py:15, 331-395, 567-621, 628-698` (`_AP_REJECT_RE`, `_Tracker`, `_poll_kind`, `_overhead`, `summarize_detail`).
- `agent_pipeline/commands/stats.py:20-50, 52-84, 172-200, 234-279` (`_per_run_rows`, `_window_shares`, `run`).
