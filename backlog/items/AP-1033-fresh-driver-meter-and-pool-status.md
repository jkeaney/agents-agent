---
id: AP-1033
title: "aa status refreshes the driver meter, shows the age of every quota sample, and reports per-pool state"
name: "Show live driver quota and pool states"
status: ready
class: standard
depends: []
files: [agent_pipeline/status.py, agent_pipeline/commands/status.py, tests/test_status_driver_quota.py, tests/test_core.py, agent_pipeline/telemetry.py]
verify: "python3 -m unittest tests.test_status_driver_quota tests.test_resource_slots tests.test_roles"
slot: none
priority: P1
type: fix
scope: 2.2-quota
source: "2.1.1 soak AA-FB-6 and AA-FB-7 (per-pool availability), 2026-12-18"
---

## Goal

In the soak, `aa status` reported the Codex driver at 4% used (`codex:open(96%)`) while the live meter read 57% and later 91%. A driver relying on that figure could spend through its reserve. Make `aa status` read a fresh driver meter, label the age of every reading, and stop hiding an open quota pool behind an account-wide `paused`.

## Acceptance

1. **Driver refresh (ruling R-1):** every `aa status` form (plain, `--json`, `--quota`, `--driver`) refreshes usage for the orchestrator account through `QuotaBook(...).refresh_usage(now, accounts={acct}, cfg=cfg, respect_probe_switches=True)`, but only when that account's newest reading is older than `quota.USAGE_PROBE_INTERVAL_S`. The orchestrator account is `[roles] orchestrator`; when that is unset it is the account of the host from `telemetry.driver_session`. No other account is probed. A test with a fake reader proves that a stored 0.04 reading from 2 h ago becomes 0.57 after `status.status(...)`, and that a second call within 600 s does not probe again.
2. **Probe off:** with `AP_CODEX_USAGE_PROBE=off`, nothing is probed. The stale reading is returned with `stale: true`. A test asserts both.
3. **Sample age everywhere:** each window in `quota.<account>.windows[]` gains `sampled_at` (ISO-8601 UTC or `null`), `age_s` (float or `null`) and `source` (the reader source string, or `null`). It gains `stale: true` when `age_s > DRIVER_STALE_S`. Each account gains `stale: true` when any of its live readings is stale. Existing keys and values are unchanged.
4. **Compact text:** `format_compact` shows staleness on the account token, for example `codex:open(96%, sampled 2h10m ago)`. Fresh readings print exactly as they do today. A test pins both strings.
5. **Per-pool state (AA-FB-7):** for an account whose windows carry pool suffixes (`5h:gemini`, `weekly:3p`), `quota.<account>.pools` maps each pool name to `{"status": ..., "headroom": ...}`, computed with `QuotaBook.status(..., groups=(pool,))` and `headroom(..., groups=(pool,))`. The account-wide `status` stays unchanged. Compact text renders such an account as `agy:paused[3p:open(100%)]`, listing only the pools whose state differs from the account state. A test with `5h:gemini` at 0.986 and `5h:3p` at 0.0 asserts the JSON and the text.
6. Red-first tests in `tests/test_status_driver_quota.py` cover items 1 to 5. The full gate passes.

## Non-goals

- Does not change routing, reserve semantics or the `recommend` refresh path. `AP-1038` owns the route reason for the driver account.
- Does not add model families or agy catalogue rows (`AP-1034`, `AP-1035`).
- Does not add driver model or context fill to `--driver` (`AP-1037`).

## Context

- `agent_pipeline/status.py:49-62` (`_quota_section`: read-only, no `ts`), `:76-94` (`DRIVER_STALE_S`, `_driver_section` marks staleness but never refreshes), `:164-175` (`format_compact`).
- `agent_pipeline/quota.py:14` (`USAGE_PROBE_INTERVAL_S = 600`), `:174-179` (`status` takes the worst state across all groups), `:256-288` (`utilization_status`, `_live` keeps a reading until `resets_at`), `:290-318` (`refresh_usage`).
- `agent_pipeline/selection/route.py:344-351,383-391`: the only routine refresh, skipped for role-excluded accounts, so an exclusive driver account is never re-read.
- `agent_pipeline/usage/agy.py:52` (pool `3p`), `agent_pipeline/usage/codex.py:117-121`.
