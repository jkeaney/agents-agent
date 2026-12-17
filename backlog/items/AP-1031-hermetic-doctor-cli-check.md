---
id: AP-1031
title: "Route doctor binary check through executors.program_installed so hermetic CI runners without provider CLIs pass"
name: "Fix doctor binary check on bare CI"
status: ready
class: light
depends: [AP-1025]
files: [agent_pipeline/commands/doctor.py, tests/test_cli_and_doctor.py]
verify: "PATH=/usr/bin:/bin python3 -m unittest tests.test_cli_and_doctor tests.test_ap18_upgrade"
slot: none
priority: P1
type: fix
scope: 2.1-ci-hotfix
source: "GitHub Actions runs 50181661810 and 50181660087 failure on v2.1.0 (2026-12-17)"
---

## Goal

Fix the `v2.1.0` GitHub Actions failure (`tests.test_ap18_upgrade` and `tests.test_cli_and_doctor` failing on `ubuntu-latest` where no provider CLIs are installed on `PATH`) by routing `doctor._cli_installed` through the canonical `executors.program_installed` seam that `HermeticTestCase` stubs, while testing real empty-`PATH` binary detection explicitly.

## Acceptance

1. In `agent_pipeline/commands/doctor.py`, `_cli_installed(program)` clears `executors._INSTALLED` (or checks fresh when unpatched) and calls `executors.program_installed(program)` instead of calling `shutil.which(_binary(program))` directly, so `HermeticTestCase`'s `executors.program_installed` patch (`tests/helpers.py:152`) applies uniformly across `route.py` and `doctor.py`.
2. In `tests/test_cli_and_doctor.py`, `_doctor_without` works hermetically even when `PATH` has zero real provider CLIs installed (e.g. `PATH="/usr/bin:/bin"`), and a dedicated test exercises the unpatched `executors.program_installed` against an empty `PATH` to prove `aa doctor --quick --json` still reports `CLI not installed` and `ok: false` in real life when an enabled provider binary is missing.
3. Both `PATH=/usr/bin:/bin python3 -m unittest tests.test_cli_and_doctor tests.test_ap18_upgrade` and `PATH=/usr/bin:/bin python3 tools/run_tests.py --budget 120` pass completely.

## Non-goals

- Do not weaken any `AP-1025` missing-binary check in real `aa doctor` runs.
- Version bump and pin updates to `2.1.1` belong to `AP-1032`.

## Context

- `agent_pipeline/commands/doctor.py:12, 231-233`.
- `agent_pipeline/executors.py:311, 354-357` (`_INSTALLED`, `program_installed`).
- `tests/helpers.py:116-119, 150-154` (`_stub_program_installed`).
- `tests/test_cli_and_doctor.py:34-55`, `tests/test_ap18_upgrade.py:215-227`.
