---
id: AP-1025
title: "Check missing provider CLIs on aa doctor --quick, list all providers, warn on dual plugins, and discover profile path"
name: "Check missing binaries and dual plugins"
status: done
class: standard
depends: [AP-1020]
files: [agent_pipeline/commands/doctor.py, agent_pipeline/config.py, templates/pipeline.toml, tests/test_cli_and_doctor.py, tests/test_ap18_upgrade.py, tests/test_provider_record.py]
verify: "python3 -m unittest tests.test_cli_and_doctor"
slot: none
priority: P1
type: fix
scope: 2.1-doctor
source: "2.0.1 C++20 soak feedback 4.12, 4.14, 4.2 (2026-12-17)"
---

## Goal

Fix `aa doctor` reporting `ok: true` with `problems: []` when an executor CLI is missing, include every built-in and configured provider with its `enabled` state so `aa doctor` and `aa status` agree, warn when both legacy `agent-pipeline` and `agents-agent` plugins are installed, and support a configurable/auto-discovered Delivery Profile path.

## Acceptance

1. **Fast binary check & full provider table (4.12):**
   - `agent_pipeline/commands/doctor.py` checks local binary installation (`shutil.which(_binary(program))`) for every built-in provider in `PROVIDERS` plus every configured `[profiles.<name>]`, **including under `--quick`** (skipping only subprocess/network auth probes when `--quick` is set).
   - Every provider row in `providers` carries `"enabled": bool`, `"installed": bool`, `"executor"`, `"status"`, `"action"`, and `"ok"`.
   - When an **enabled** executor's CLI binary is missing (including executors without `auth_command`, such as `qwen`, or `codex` when enabled), `p["ok"]` is `False`, a `"problem"` finding is recorded in `findings` / `problems`, and top-level `payload["ok"]` is `False`. Disabled providers with missing binaries appear in `providers` with `"enabled": false` without turning top-level `ok` false.
2. **Dual-plugin & session-reload advice (4.14):** `_check_installed_skills` in `doctor.py` checks `installed_plugins.json` for simultaneous `agents-agent@*` and legacy `agent-pipeline@*` installations applicable to the repo/user scope and emits a `"warn"` finding advising how to avoid skill mix-ups (`agents-agent:<skill>`) and noting that plugin installs/updates require a session restart / reload to become visible. Also updates the stale `"differ from ap CLI"` wording at `doctor.py:120` to `"differ from aa CLI"`.
3. **Configurable & auto-discovered Delivery Profile (4.14 & 4.2 template):**
   - `agent_pipeline/config.py` accepts optional `[project] profile = "path/to/profile.md"` (`ProjectCfg.profile: str | None = None`).
   - `repo_readiness` in `doctor.py` returns `"delivery_profile"`: the configured `[project] profile` if set (emitting a `"problem"` finding if configured but missing on disk), else the first existing file among `("docs/aa-profile.md", "docs/delivery-profile.md", "docs/ap-profile.md")`, else `None`.
   - `templates/pipeline.toml` documents `[project] require_scope`, `[project] profile`, and `[limits.resources]`.
4. Red-first tests in `tests/test_cli_and_doctor.py` cover: `aa doctor --quick --json` failing (`ok: false`, non-empty `problems`) when an enabled executor binary (`codex` or `qwen`) is absent from `PATH`; `providers` listing `claude`, `codex`, `agy`, and `qwen` with `enabled` flags; dual `agent-pipeline` + `agents-agent` plugin warning and reload note; `[project] profile` config loading and `delivery_profile` discovery; and `templates/pipeline.toml` parsing cleanly.

## Non-goals

- Do not probe network endpoints or launch provider auth subprocesses when `--quick` is passed (keep `IsolatedInstallTests.test_installed_quick_doctor_in_clean_non_python_project` fast and side-effect-free; when no `.agent-pipeline.toml` exists yet, missing default CLIs on an unconfigured repo are reported in `providers` without breaking clean unconfigured `needs_onboarding` checks unless configured/enabled).

## Context

- `agent_pipeline/commands/doctor.py:40-124, 142-203, 264-330`.
- `agent_pipeline/config.py:78-83, 142, 359-363`.
- `templates/pipeline.toml:18-50`.
- Coupled test to verify: `tests/test_install_entry.py:309-325` (`test_installed_quick_doctor_in_clean_non_python_project`, where `PATH` may lack provider CLIs and `has_config` is `False`).
