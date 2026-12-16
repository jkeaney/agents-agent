---
id: AP-980
title: "Honor CLAUDE_CONFIG_DIR in doctor plugin checks and telemetry transcript lookup"
name: "Honor CLAUDE_CONFIG_DIR everywhere"
status: done
class: light
depends: []
files: [agent_pipeline/commands/doctor.py, agent_pipeline/telemetry.py, tests/helpers.py, tests/test_cli_and_doctor.py, tests/test_telemetry.py]
verify: "python3 -m unittest tests.test_cli_and_doctor tests.test_telemetry"
slot: none
priority: P1
type: fix
scope: 1.8.4-claude-config
source: "v1.8.3 review & backlog/PARKING.md (2026-12-16)"
---

## Goal

Read `CLAUDE_CONFIG_DIR` (falling back to `Path.home() / ".claude"`) wherever `ap` inspects Claude Code's plugin registry, marketplace config, or session transcripts, so non-default Claude installations and custom containers work without silent misses.

## Acceptance

1. `agent_pipeline/commands/doctor.py` reads `installed_plugins.json` (`doctor.py:33`) and `known_marketplaces.json` (`doctor.py:105`) under `Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser()` when `CLAUDE_CONFIG_DIR` is set and non-empty, else `Path.home() / ".claude"`.
2. `agent_pipeline/telemetry.py` (`telemetry.py:410`) resolves Claude project transcripts under `CLAUDE_CONFIG_DIR / "projects"` when `AP_TRANSCRIPT_DIR` is unset and `CLAUDE_CONFIG_DIR` is set and non-empty, else `Path.home() / ".claude" / "projects"`.
3. `AP_TRANSCRIPT_DIR` still takes precedence over `CLAUDE_CONFIG_DIR` in `telemetry.py`.
4. Tests in `tests/test_cli_and_doctor.py` and `tests/test_telemetry.py` (red first) verify that setting `CLAUDE_CONFIG_DIR` to a temp directory causes doctor plugin/marketplace checks and telemetry transcript discovery to read from that directory instead of `~/.claude`.
5. `python3 -m unittest tests.test_cli_and_doctor tests.test_telemetry` and `python3 tools/run_tests.py --budget 120` pass; `git diff --stat` lists only the files in `files:`.

## Non-goals

- No change to `AP_CONFIG_HOME`, `AP_STATE_HOME`, or Codex/Qwen config paths.

## Context

- `agent_pipeline/commands/doctor.py:32-53` (`_plugin_entry`) and `doctor.py:103-114` (`_check_marketplace_path`).
- `agent_pipeline/telemetry.py:406-413` (`_find_session`).
- Origin: `backlog/PARKING.md:7`.
- Overlap: no other 1.8.4 item touches `doctor.py` or `telemetry.py`.
