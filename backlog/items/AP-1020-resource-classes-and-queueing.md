---
id: AP-1020
title: "Add named resource concurrency limits, max_parallel enforcement, and supervisor slot queueing"
name: "Queue runs by named resource limits"
status: blocked
class: heavy
depends: [AP-1019]
files: [agent_pipeline/config.py, agent_pipeline/state.py, agent_pipeline/supervisor.py, agent_pipeline/commands/build.py, agent_pipeline/status.py, tests/test_resource_slots.py]
verify: "python3 -m unittest tests.test_resource_slots"
slot: none
priority: P1
type: feat
scope: 2.1-resources
source: "2.0.1 C++20 soak feedback 4.2, Q7.2 (2026-12-17)"
---

## Goal

Prevent resource collisions (such as two concurrent C++ builds in a 3-CPU / 3 GB container) by letting projects declare named resource caps in `.agent-pipeline.toml`, enforcing `max_parallel` on dispatch, and queueing resource-contended runs in the supervisor before spawning the executor subprocess.

## Acceptance

1. `agent_pipeline/config.py` accepts optional `[limits.resources]` mapping resource names (`[a-z0-9_-]{1,32}`, e.g. `build = 1`, `audio = 1`, `gate = 1`) to positive integers (`LimitsCfg.resources: dict[str, int]`), rejecting non-positive or non-integer values and unknown keys under `[limits]`.
2. `aa run` (`agent_pipeline/commands/build.py`) accepts repeatable/comma-separated `--resource <NAME>`, validates each name against `cfg.limits.resources` (failing with exit code 2 if undeclared in `[limits.resources]`), enforces `len(state.in_flight(repo)) < cfg.limits.max_parallel` before creating a worktree (exiting 3 with a clear `max_parallel` capacity message when full), and persists sorted deduplicated `resources: list[str]` on `RunRecord`.
3. `LIVENESS_STATES` in `agent_pipeline/state.py` includes `"queued"` (`("starting", "queued", "running")`). When `rec.resources` is non-empty, `supervisor.py` transitions to `state = "queued"` after handshake and acquires deterministic file locks / slot leases under `<state_dir>/resources/<name>.slot.<k>.lock` (`0 <= k < cap`, ordered by resource name to prevent deadlock) before spawning the provider CLI subprocess.
4. While waiting in `"queued"`, no provider CLI process runs (`0` tokens, `0` worker CPU), `aa record <id> --stop --outcome abandoned` can cleanly cancel the queued supervisor, and upon slot acquisition `supervisor.py` resets the active execution `started`, `deadline`, and `runaway_at` (`no_signal_s`) timestamps to the actual spawn clock so queue wait time never consumes worker wall-clock or silence budgets.
5. `agent_pipeline/status.py` includes `resources` on run rows and reports `queued` count plus configured resource occupancy (`{"build": {"used": 1, "limit": 1}}`) in `aa status --json` and compact output (`resources=[build:1/1]`).
6. Red-first tests in `tests/test_resource_slots.py` verify config validation, undeclared `--resource` refusal, `max_parallel` refusal, two `--resource build` runs with `build = 1` queueing and executing serially without timeout/runaway budget loss, deadlock-free multi-resource ordering (`--resource audio --resource build`), `--stop` cancellation while queued, and `aa status` occupancy output.

## Non-goals

- Do not update `templates/pipeline.toml` here (`AP-1025` owns `templates/pipeline.toml` alongside `[project] profile`).
- No cross-repository global resource broker; `[limits.resources]` is scoped per repository `state_dir`.

## Context

- `agent_pipeline/config.py:71-75, 140-141, 195-214, 349-356` (`LimitsCfg`, `_validate_project`, `load_config`).
- `agent_pipeline/state.py:13, 270-293, 433-434` (`LIVENESS_STATES`, `RunRecord`, `in_flight`).
- `agent_pipeline/supervisor.py:515-607` (`_Run.run`, `deadline`, `runaway_at`, `_kill_group`).
- `agent_pipeline/commands/build.py:22-37, 165-210` and `agent_pipeline/status.py:66-73, 119-168`.
