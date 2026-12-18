---
id: AP-1038
title: "Rework runs show the prior model, basis and cause, inherit a non-model pin, and flag picks on the driver's account"
name: "Explain retry and driver-account routing"
status: ready
class: standard
depends: []
files: [agent_pipeline/commands/build.py, agent_pipeline/selection/route.py, agent_pipeline/commands/doctor.py, tests/test_route.py, tests/test_retry_routing.py]
verify: "python3 -m unittest tests.test_retry_routing tests.test_route tests.test_cli_and_doctor"
slot: none
priority: P2
type: feat
scope: 2.2-routing
source: "2.1.1 soak AA-FB-4 and AA-FB-1, 2026-12-18; owner decisions OD-1 and OD-3 in docs/design/2026-12-18-2.2-soak-alignment.md"
---

## Goal

After a `package_scope` rework of a pinned Opus run, the retry silently routed to another model. In a separate case, a routed medium build landed on the driver's own account while the reserve had not yet triggered. Both were coded behaviour, but neither said so. Make every rework and every driver-account pick explain itself, and apply the owner's ruling on inheriting a pin. The owner chose OD-1 A and OD-3 A on 2026-12-18.

## Acceptance

1. **Prior run in the payload:** when `aa run` resolves a prior rework (`_prior_rework`), the payload gains `"prior": {"run_id", "model", "basis", "cause"}` (`executor/model_id`, the prior `basis`, and the recorded cause or `null`).
2. **Route reason for reworks:**
   - Model cause and no `--model`: `route_reason` begins `excluded prior <model> after model rework; `.
   - Non-model cause (`NON_MODEL_CAUSES`), no `--model`, prior `basis` is `manual` or `inherited` (OD-1 A): the run reuses the prior model and effort with `basis = "inherited"`, and `route_reason` is `kept prior pin <model> after <cause> rework`. An explicit `--effort` still overrides the effort.
   - `--model auto` skips inheritance and routes as today. `route_reason` begins `prior pin <model> released by --model auto; `.
   - A routed prior (`basis` of `recommended` or `explore`) after a non-model cause routes as today. `route_reason` begins `prior <model> was routed; `.
   - Tests cover the model-cause case, the inherited pin, a chain of two non-model reworks, `--model auto`, and the routed-prior case.
3. **Driver-account flag (OD-3 A):** when the chosen model's account equals `[roles] orchestrator`, `recommend()` appends `; shares the orchestrator's quota (<used>% used, reserve at <reserve_at>%, sampled <age> ago)` to its reason, using `utilization_status` and `ts`. The candidate dict gains `"orchestrator_account": true`. `aa models recommend --json` and `aa run` both show it. A test asserts the suffix.
4. **Doctor note:** when `[roles] orchestrator` is set and that account is in the worker pool (`roles.pool(cfg, cat, "worker")`), `aa doctor` emits one `info` check: `orchestrator account <acct> also builds until reserve_at; list [roles] workers to keep builds off it`. A test asserts the note appears in that case and is absent when `workers` excludes the account.
5. Red-first tests are in `tests/test_retry_routing.py` and `tests/test_route.py`. The full gate passes.

## Non-goals

- No new `.agent-pipeline.toml` key (the owner chose OD-3 A).
- No change to demotion, exploration or price ranking.
- Skill and template wording belongs to `AP-1039`.

## Context

- `agent_pipeline/commands/build.py:140-160` (`_prior_rework`, `_rework_cause`), `:233-238` (exclusion only for model causes), `:282-292` (payload, `route_reason`).
- `agent_pipeline/selection/route.py:356-360,392-396` (the reserve triggers only at `reserve_at`), `:477-489` (unmeasured reason).
- `agent_pipeline/commands/models.py:66-68` (the worker pool is already applied).
- `agent_pipeline/commands/doctor.py:375-378` (existing reserve info note).
- `references/prompt-standard.md:27` (pass the same `--model` after a package cause) versus `skills/orchestrate/SKILL.md:34` (the retry example omits it).
