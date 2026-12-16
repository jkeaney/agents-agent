---
id: AP-978
title: "Worker environment scrub preserves GIT_CONFIG_KEY_* so git works on GIT_CONFIG_COUNT hosts"
name: "Preserve git config keys in worker env"
status: done
class: light
depends: []
files: [agent_pipeline/executors.py, tests/test_core.py]
verify: "python3 -m unittest tests.test_core"
slot: none
priority: P1
type: fix
scope: 1.8.4-executors
source: "v1.8.3 review & backlog/PARKING.md (2026-12-16)"
---

## Goal

Prevent `scrub_env` from breaking `git` inside worker processes when the host or CI environment exports `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_n`, and `GIT_CONFIG_VALUE_n`. Today `"KEY"` in `CREDENTIAL_PATTERNS` strips `GIT_CONFIG_KEY_n` while leaving `GIT_CONFIG_COUNT` and `GIT_CONFIG_VALUE_n`, causing every `git` call in the worker to fail with `fatal: unable to parse command-line config`.

## Acceptance

1. In `agent_pipeline/executors.py`, `scrub_env` does not strip `GIT_CONFIG_KEY_*` (case-insensitive) when scrubbing credential-like environment variables, while still stripping arbitrary `*KEY*` secrets (such as `API_KEY`, `OPENAI_API_KEY`, `MY_SECRET_KEY`).
2. `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_0`, and `GIT_CONFIG_VALUE_0` all survive `scrub_env` together and are not listed in the `removed` list.
3. A regression test in `tests/test_core.py` (red first) verifies that `scrub_env` preserves `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0`/`GIT_CONFIG_VALUE_0` while still removing `TEST_API_KEY` and `SECRET_TOKEN`.
4. `python3 -m unittest tests.test_core` and `python3 tools/run_tests.py --budget 120` pass; `git diff --stat` lists only the files in `files:`.

## Non-goals

- No weakening of `CREDENTIAL_PATTERNS` for actual API keys, tokens, secrets, passwords, or credentials.
- No change to `CLAUDE_KEEP_ENV` or project `keep_env` schema.

## Context

- `agent_pipeline/executors.py:310` (`CREDENTIAL_PATTERNS`) and `agent_pipeline/executors.py:329-338` (`scrub_env`).
- Origin: `backlog/PARKING.md:14` (found by AP-970 worker).
- Overlap: no other 1.8.4 item touches `agent_pipeline/executors.py` or `tests/test_core.py`.
