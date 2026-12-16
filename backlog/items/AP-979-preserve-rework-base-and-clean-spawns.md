---
id: AP-979
title: "Keep rework base branches across abandoned runs and clean up failed supervisor spawns"
name: "Preserve rework base and clean spawns"
status: done
class: standard
depends: []
files: [agent_pipeline/commands/record.py, agent_pipeline/commands/build.py, tests/test_wait_and_run_edges.py]
verify: "python3 -m unittest tests.test_wait_and_run_edges"
slot: none
priority: P1
type: fix
scope: 1.8.4-rework
source: "v1.8.3 review & backlog/PARKING.md (2026-12-16)"
---

## Goal

Stop `ap record --outcome abandoned` from deleting earlier `rework` branches for the same item, let `ap run` auto-base on the latest surviving `rework` branch even if a later attempt was abandoned, and avoid leaving orphaned `starting` records and worktrees when `supervisor.spawn` raises an error.

## Acceptance

1. In `agent_pipeline/commands/record.py` (`record.py:157-162`), cleaning up prior `rework` runs for `rec.item_id` occurs only when `args.outcome == "landed"`, not when `args.outcome == "abandoned"`.
2. In `agent_pipeline/commands/build.py` (`build.py:91-98`), `_prior_rework(repo, item_id)` scans runs for `item_id` in newest-first order: it skips intervening `abandoned` runs, stops and returns `None` if it encounters a `landed` run first, and returns the newest `rework` run whose branch still exists.
3. In `agent_pipeline/commands/build.py` (`build.py:163-181`), if `supervisor.spawn(repo, rec)` raises `OSError` or `RuntimeError`, `ap run` cleans up the newly created worktree/branch, marks or removes the failed `starting` record so it is not left live/orphaned, and returns exit code 2 with an error message.
4. Regression tests in `tests/test_wait_and_run_edges.py` (red first) cover:
   - recording a second run for an item `abandoned` preserves the earlier `rework` run's `task/<run_id>` branch;
   - a subsequent `ap run --item <id>` auto-bases on that `rework` branch (and inherits its rework notes);
   - recording `landed` still cleans up prior `rework` branches for the item;
   - a failing `supervisor.spawn` does not leave a `starting` run or stray worktree behind.
5. `python3 -m unittest tests.test_wait_and_run_edges` and `python3 tools/run_tests.py --budget 120` pass; `git diff --stat` lists only the files in `files:`.

## Non-goals

- No change to `ap record --keep-worktree`, foreign-run rules, or reviewer landing refusals.

## Context

- `agent_pipeline/commands/record.py:48-63` (`_cleanup_worktree`) and `record.py:154-163`.
- `agent_pipeline/commands/build.py:91-98` (`_prior_rework`) and `build.py:160-185`.
- Origin: `backlog/PARKING.md:15` (observed on AP-965 attempt 2) and v1.8.3 code review.
- Overlap: no other 1.8.4 item touches `record.py`, `build.py`, or `tests/test_wait_and_run_edges.py`.
