---
id: AP-1019
title: "Preflight target, new, and required paths at base ref and refuse overlapping in-flight files on aa run"
name: "Check task paths before worker spawn"
status: ready
class: standard
depends: []
files: [agent_pipeline/commands/build.py, agent_pipeline/worktree.py, agent_pipeline/state.py, agent_pipeline/config.py, tests/test_preflight_scope.py]
verify: "python3 -m unittest tests.test_preflight_scope"
slot: none
priority: P1
type: feat
scope: 2.1-preflight
source: "2.0.1 C++20 soak feedback 4.3, 4.4, Q7.3 (2026-12-17)"
---

## Goal

Refuse stale or overlapping task packages in `aa run` before creating a worktree or spending model tokens. Workers in the 2.0.1 soak had 8 of 12 reworks caused by stale packages (missing `Files:` or `Verify:` paths at the base commit), caught only after spawning an executor.

## Acceptance

1. `aa run` (`agent_pipeline/commands/build.py`) accepts repeatable/comma-separated `--files <PATHS>` (existing repo-relative paths in scope), `--new-file <PATHS>` (repo-relative paths the task may create), and `--require-path <PATHS>` (additional existing paths such as verify scripts or fixtures that must exist at base ref).
2. `[project]` in `.agent-pipeline.toml` (`agent_pipeline/config.py`) accepts optional boolean `require_scope = false` (default `false`); when `true`, worker dispatches (`--role worker`) without at least one `--files` or `--new-file` path fail with exit code 2 before model selection or worktree creation.
3. Before creating a worktree or spawning a supervisor, `aa run` resolves `base_sha` (`worktree._resolve_base`) and validates all declared paths:
   - rejects absolute paths, `..` traversal, `.ap-run` paths, and any path matching `cfg.never_send` with exit code 2;
   - checks via git tree lookup at `base_sha` (`worktree.py`) that every path in `--files` and `--require-path` exists in `base_sha`, and for nested `--new-file` paths that no file already exists at `base_sha` when exclusively declared new (or normalizes cleanly) and that any required parent path is not a blob; missing paths fail with exit code 2 naming the exact missing path and base ref/SHA;
   - compares `--files` + `--new-file` against `scope_files` + `new_files` of every live local run (`state.in_flight(repo)`) and fails with exit code 2 naming the conflicting `run_id` and overlapping path(s) when any overlap exists.
4. `RunRecord` (`agent_pipeline/state.py`) persists `scope_files: list[str]` and `new_files: list[str]`, and failed preflight checks leave zero new worktrees, branches, briefs, or run records behind.
5. Red-first tests in `tests/test_preflight_scope.py` cover missing `--files` at trunk and stacked `--base` refs, missing `--require-path` verify script, `never_send` path refusal, `[project] require_scope = true` enforcement, in-flight file-overlap refusal, and clean pass for valid `--files` + `--new-file`.

## Non-goals

- Never parse project backlog markdown/JSON files or execute shell `Verify:` commands inside Python (`CLAUDE.md` boundary).
- Out-of-scope diff reporting in `aa wait` belongs to `AP-1021`; resource-class slot queueing belongs to `AP-1020`.

## Context

- `agent_pipeline/commands/build.py:22-37` (`register`) and `build.py:165-186` (`base_ref`, `worktree.create`, `RunRecord`).
- `agent_pipeline/worktree.py:53-57` (`_resolve_base`) and `worktree.py:98-115` (`_never_send_matches`).
- `agent_pipeline/state.py:270-293` (`RunRecord`) and `state.py:433-434` (`in_flight`).
- `agent_pipeline/config.py:78-83, 142, 359-363` (`ProjectCfg`, `_PROJECT_KEYS`).
