---
id: AP-1026
title: "Make aa init --agents portable without absolute paths and prevent workers from running orchestrate"
name: "Write portable worker-safe instructions"
status: ready
class: light
depends: []
files: [agent_pipeline/init.py, tests/test_install_entry.py, tests/test_init_force.py]
verify: "python3 -m unittest tests.test_install_entry tests.test_init_force"
slot: none
priority: P1
type: fix
scope: 2.1-init
source: "2.0.1 C++20 soak feedback 4.13 (2026-12-17)"
---

## Goal

Stop `aa init --agents` from embedding a machine-specific absolute filesystem path into committed `AGENTS.md` files and stop the managed `AGENTS.md` block from instructing headless Codex/agent workers inside task worktrees to drive delivery with the `orchestrate` skill.

## Acceptance

1. `write_agents(repo)` in `agent_pipeline/init.py` keeps the existing `<!-- BEGIN agent-pipeline -->` / `<!-- END agent-pipeline -->` markers so re-running `aa init --agents` upgrades legacy blocks in place, and still verifies `ORCHESTRATE_SKILL.is_file()` before writing.
2. The written block contains **no absolute filesystem path** (no `ORCHESTRATE_SKILL.resolve()`, user-home, workspace-mount, or virtual-environment paths) and explicitly separates worker and orchestrator roles using `AP_RUN_ID`:
   - **Worker rule (`AP_RUN_ID` is set in the environment):** states that this process is an isolated `aa` worker in a task worktree; it must execute only its assigned prompt within declared files, run the requested verification command, report `STATUS:`, and **never** invoke `aa`, run the `orchestrate` loop, edit the backlog, or commit/merge/push to trunk.
   - **Orchestrator rule (`AP_RUN_ID` is unset, when asked to drive backlog delivery):** directs the driver to use the installed `agents-agent` `orchestrate` skill (`agents-agent:orchestrate`) and read the project's Delivery Profile (`[project] profile`, `docs/aa-profile.md`, `docs/ap-profile.md`, or `CLAUDE.md`).
3. Coupled test `InstallEntryTests.test_agents_create_and_idempotence` in `tests/test_install_entry.py` (`test_install_entry.py:46-60`) and tests in `tests/test_init_force.py` are updated (red first) to assert:
   - zero absolute paths or `str(ROOT)` appear in `AGENTS.md`;
   - both the `AP_RUN_ID` worker prohibition and `agents-agent` `orchestrate` driver instruction are present;
   - idempotence (`unchanged`), CRLF/surrounding-byte preservation (`updated` / `appended`), symlink-outside refusal, and missing-skill fallback continue to pass.

## Non-goals

- Do not rename `AGENTS_BEGIN` / `AGENTS_END` HTML comment markers, which would duplicate blocks in already-initialized repositories.

## Context

- `agent_pipeline/init.py:12-14, 116-141` (`ORCHESTRATE_SKILL`, `AGENTS_BEGIN`, `write_agents`).
- `agent_pipeline/supervisor.py:28, 234` (`RUN_MARKER_ENV = "AP_RUN_ID"` exported to every worker).
- Coupled test: `tests/test_install_entry.py:46-95`.
