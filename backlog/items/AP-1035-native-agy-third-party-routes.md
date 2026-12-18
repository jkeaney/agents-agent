---
id: AP-1035
title: "Discover and catalogue agy's third-party Claude routes with their pool, family and effort suffixes"
name: "Route agy's separate Claude allowance"
status: ready
class: standard
depends: [AP-1034]
files: [agent_pipeline/models.toml, agent_pipeline/models_check.py, agent_pipeline/commands/models.py, tests/test_models_refresh.py, tests/test_models_agy_3p.py, tests/test_model_family.py, tests/test_route.py, tests/test_usage_routing.py, tests/test_usage_routing_last.py]
verify: "python3 -m unittest tests.test_models_agy_3p tests.test_models_refresh tests.test_usage_agy"
slot: none
priority: P1
type: feat
scope: 2.2-providers
source: "2.1.1 soak AA-FB-7, 2026-12-18; owner decision OD-2 B"
---

## Goal

The agy listing offers `claude-opus-5-5-{low,medium,high}` and `claude-sonnet-5-5-{low,medium,high}` on a `3p` pool that is separate from Gemini. `aa models check` reported `new: none` because discovery drops every `claude-` id. The soak needed a hand-written six-key user override to route there while Gemini was paused. Make these routes native, with their pool and family, and keep them clearly distinct from direct Claude.

## Acceptance

1. **Discovery:** `models_check` stops filtering the `claude-` prefix from agy listings. `gpt-oss-` and `orchestrator` stay skipped. `aa models check` lists agy `claude-*` bases as new until they are catalogued. A test uses a recorded listing fixture.
2. **Catalogue rows:** `models.toml` adds `agy-claude-opus` (`model_id = "claude-opus-5-5-high"`) and `agy-claude-sonnet` (`model_id = "claude-sonnet-5-5-high"`). Each row has:
   - `executor = "agy"` and `account = "agy"`;
   - `usage_groups = ["3p"]` and `family = "anthropic"`;
   - `efforts = ["low", "medium", "high"]` and `default_effort = "high"`;
   - `cost = "plan"`;
   - a `context_k` that a comment marks as a conservative planning value (unmeasured);
   - purpose tags matching their direct-Claude counterparts;
   - enabled by default (OD-2 B, "the tokens are there to be used").
   The chosen effort maps to the matching id suffix through the existing agy effort path. A test asserts that `--effort medium` launches `claude-opus-5-5-medium`.
3. **Pool-safe routing:** with `5h:gemini` at 1.0 (paused; 0.99 classifies `near` by existing quota semantics) and `5h:3p` at 0.0, `recommend` marks Gemini models `quota paused` and keeps `agy-claude-*` eligible. With `5h:3p` full, the reverse holds. Both are tested.
4. **Listing labels:** `aa models list` (text and `--json`) shows `pool` (the `usage_groups` joined, or `account`) and `family` for each model, so agy-Claude never reads as direct Claude.
5. **Refresh:** `aa models refresh` writes no duplicate rows for these bases and keeps the shipped keys. A test covers this.
6. Red-first tests in `tests/test_models_agy_3p.py`. The full gate passes. Provider Drift lane: field names and listing format must come from a real `agy models` listing captured read-only. Stop with `NEEDS_SOURCE` if none is available.

## Non-goals

- Does not measure the actual `3p` debit per run. The next soak will collect it through the existing `window_share`.
- No new account, executor or provider CLI flag.

## Context

- `agent_pipeline/models_check.py:16` (`AGY_SKIP_PREFIXES = ("claude-", "gpt-oss-")`), `:70-85` (`_agy_skipped`, `_tab_listing`), `:160-175` (`_agy_base`, `compare`), `:332-342` (`_agy_efforts`).
- `agent_pipeline/usage/agy.py:44-58` (the pool parser already yields `5h:3p` and `weekly:3p`).
- `agent_pipeline/models.toml:51-130` (agy rows use `usage_groups = ["gemini"]`).
- `agent_pipeline/selection/route.py:385-391` (`usage_groups` are already honoured per model).
