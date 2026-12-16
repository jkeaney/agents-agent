---
id: AP-982
title: "Archive completed 1.8 backlog items and refresh backlog README and PARKING"
name: "Archive 1.8 items and tidy parking"
status: done
class: light
depends: [AP-978, AP-979, AP-980, AP-981]
files: [backlog/README.md, backlog/PARKING.md, backlog/items/, backlog/archive/]
verify: "python3 tools/run_tests.py --budget 120"
slot: none
priority: P1
type: chore
scope: 1.8.4-hygiene
source: "v1.8.3 review (2026-12-16)"
---

## Goal

Keep `backlog/items/` clean and scannable for 1.8.4 and 1.9 by moving all `done` and `cancelled` 1.7/1.8 item files (`AP-863` through `AP-977`, excluding the two `parked` items `AP-953` and `AP-955`) into `backlog/archive/`, removing promoted bug entries from `backlog/PARKING.md`, and updating `backlog/README.md`.

## Acceptance

1. Every `status: done` and `status: cancelled` file in `backlog/items/` up through `AP-977` is moved (`git mv`) to `backlog/archive/`.
2. `AP-953` and `AP-955` remain in `backlog/items/` with `status: parked`, alongside the 1.8.4 and 1.9 items (`AP-978` onward).
3. `backlog/PARKING.md` removes the four entries now resolved by `AP-978`, `AP-979`, `AP-980`, and `AP-981` (or notes them resolved) while keeping genuinely parked items (relative git worktrees, published container feature, roles per-class pools, Kimi budget/meter if still open).
4. `backlog/README.md` replaces the stale "Active 1.8 release" section with a brief pointer to the active 1.8.4 / 1.9 plan (`docs/plans/2026-12-16-1.8.4-and-1.9-scope.md`).
5. `python3 tools/run_tests.py --budget 120` passes.

## Non-goals

- No deletion of any backlog item file (only `git mv` to `backlog/archive/`).
- No edits to `agent_pipeline/` or `tests/`.

## Context

- `backlog/README.md:54-56` still points to 1.8 as active.
- `backlog/PARKING.md:7,14,15` are promoted to `AP-980`, `AP-978`, and `AP-979`.
- Runs after `AP-978..AP-981` land so their parking lines are accurate at landing time.
