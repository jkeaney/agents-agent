---
id: AP-1023
title: "Align model router with per-class reliability: package-fault immunity, tier pricing, provider tie-break, and reviewer class"
name: "Fair per-class model routing rules"
status: done
class: heavy
depends: [AP-1021, AP-1022]
files: [agent_pipeline/selection/route.py, agent_pipeline/commands/build.py, agent_pipeline/commands/models.py, agent_pipeline/commands/wait.py, tests/test_route.py, tests/test_learning_records.py, tests/test_usage.py, tests/test_usage_routing.py]
verify: "python3 -m unittest tests.test_route"
slot: none
priority: P1
type: fix
scope: 2.1-routing
source: "2.0.1 C++20 soak feedback Section 5, 4.11, Q7.4 (2026-12-17)"
---

## Goal

Fix four router distortions exposed in the 2.0.1 soak: models demoted despite zero model faults because `package` reworks counted against demotion; unpriced frontier models (`gpt-6.3-astra`) given a `$2/1M` fallback rate 16x cheaper than `gpt-6.2-astra`; a single in-flight run forcing parallel work onto a 50x dearer provider because `busy_executors` outranked cost; and `--role reviewer` defaulting to `medium` (excluding frontier models) even when reviewing a `large` build.

## Acceptance

1. **Package & environment fault immunity (Section 5 & 4.8):** In `agent_pipeline/selection/route.py`, `_fold_stats` and `_demotion_status` exclude runs whose rework `cause` is in `(*PACKAGE_CAUSES, "environment")` from model-capability failure / `no_diff` demotion strikes and compute routing `first_pass_rate` from non-package/non-environment trials (`first_pass_excl_package` covers all `PACKAGE_CAUSES`). In `agent_pipeline/commands/build.py`, automatic rework (`args.model is None`) does **not** add `prior.model` to `exclude` when `prior.cause` (or the latest rework ledger event's `cause`) is in `(*PACKAGE_CAUSES, "environment")`.
2. **Purpose-tier reference pricing & unpriced model flags (4.11 & Q7.4):**
   - `_ref_price(m)` in `route.py` derives unpriced fallback rates from tags instead of flat `2.0`: `20.0` when `m.cost == "api"` or `"frontier"` / `"cost-high"` is in tags; `8.0` when `"coding"` / `"cost-mid"` is in tags; `1.0` when `"fast"` / `"cheap"` / `"cost-low"` is in tags; `8.0` otherwise.
   - `_fold_stats` tracks `priced: bool(m and m.price)` and sets `effective_cost_per_landed` to list-price USD only for priced models (or explicit `cost_usd`), keeping unpriced models out of the `measured` USD-winner fast path unless priced, while routing 0-trial unpriced models only via explicit `--model` pin or bounded exploration.
   - `aa models list` (`commands/models.py`) adds `"unpriced": not bool(price)` and `"unmeasured": len(hist) == 0` in JSON and flags unpriced/0-run rows in table output (`unpriced`, `0*`).
   - `aa wait` (`commands/wait.py`) adds `"window_share": rec.window_share` (flat-plan quota draw per run) and `"cost_source"` (`"list_price"` when `m.price` is set, `"unpriced"` otherwise).
3. **Provider balance as tie-break only (Section 5 Rule 6):** In `route.py`, an executor at or above `spec_for(m.executor, cfg).max_concurrent` live local runs is ineligible (`"executor at max_concurrent"`), while below `max_concurrent` `m.executor in busy_executors` moves **after** `effective_cost_per_landed` and `first_pass_rate` in `measured.sort` (tie-break only), and forced `"exploring untried provider"` overrides in `medium` class are removed once a measured non-demoted model exists.
4. **Reviewer inherits builder class (Section 5):** In `commands/build.py` and `commands/models.py` (`recommend`), when `--role reviewer --of <run>` is passed without an explicit `--task-class`/`--class`, `task_class` defaults to `normalize_task_class(builder.cls)` instead of `cfg.models.default_class` (`"medium"`), so `large` builds get `large` (frontier-eligible) reviewers.
5. Red-first tests in `tests/test_route.py` cover: 4 `stale_premise`/`package` reworks never demoting `gpt-6.1-terra` or auto-excluding it on rework; unpriced `gpt-6.3-astra` ranking at `$20/1M` tier rather than undercutting priced `gpt-6.2-sol`; second parallel small run picking a `$0.01` model on a partially busy provider (1 of 2 concurrent) over a `$1.97` idle provider while respecting `max_concurrent`; `--role reviewer --of <large_run>` routing at `large`; and `aa models list` / `aa wait` emitting `unpriced`, `unmeasured`, `window_share`, and `cost_source`.

## Non-goals

- Do not add brand/provider preference rules (`Section 5`: no brand rules).
- `aa stats` activity and per-run `window_share` display belong to `AP-1024`.

## Context

- `agent_pipeline/selection/route.py:67-106, 157-244, 403-464`.
- `agent_pipeline/commands/build.py:138-163` (`role == "reviewer"`, `task_class`, `exclude`).
- `agent_pipeline/commands/models.py:48-73, 118-158` (`_recommend`, `_models_list`).
- `agent_pipeline/commands/wait.py:34-42, 97-105` (`_estimate_cost`, `_finalize`).
