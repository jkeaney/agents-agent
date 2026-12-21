# Providers Quick Reference

Agents Agent (`aa`) drives headless executor CLIs. Run `aa doctor` at session start to probe logins/keys (`aa doctor --quick` skips network and CLI checks), and `aa models check` / `aa models refresh` to sync the catalogue.

## Supported Providers

| Provider | Executor | Default | Maturity | Auth / Setup |
|---|---|---|---|---|
| Claude | `claude` | on | **Verified** | Install Claude Code; run `claude auth login` (or `claude` → `/login`). `claude auth status` confirms. |
| Agy (Gemini) | `agy` | on | **Verified** | Install `agy`; run `agy login` (or `agy` → `/login`). `agy login --status` confirms. |
| Codex | `codex` | opt-in | **Verified** | Install Codex CLI; run `codex login` (`codex login status` confirms). Add `codex` to `[accounts] enabled`. |
| Qwen | `qwen` | on | **Experimental** | Install Qwen Code; run `qwen` → `/auth` in an interactive terminal (subscription). No read-only login check; no usage meter; pauses on refusal. Not verified in a live container run. |
| Kimi | `claude-kimi` | opt-in | **Experimental** | Uses Claude Code and a Kimi Code API key. See [Kimi Code setup](#kimi-code) and [Usage readings](#usage-readings). |

**Verified** means login probe, usage/quota handling, and live worker runs were exercised end to end (Codex: run `run-20261216-010931-629f51`, `codex/gpt-6-luna`, 2026-12-16). **Experimental** means supported in code but not verified end to end.

## Accounts, pools and families

An account is the billing identity; a pool is a quota sub-window, such as agy's `gemini` and `3p`; a family is the model vendor. Independent review requires a different account and a different family from the builder.

Agy model IDs use `<id>-<effort>`; select effort through `--effort`. The `agy-claude-*` routes are enabled by default; disable them with `disabled = ["agy-claude-opus", "agy-claude-sonnet"]` under `[models]`. In `aa status` JSON, each account's `pools` maps pool names to `status` and `headroom`; text output shows pools whose status differs from the account. Window `sampled_at` and `age_s` show sample age; `stale` marks old readings. `aa status --driver` adds driver windows, their `used_fraction`, `age_s`, and reserve information.

## Adding a CLI executor

Add one `Provider` entry to `PROVIDERS` in `agent_pipeline/executors.py`. Its key is the executor and account name. Set `program` and `argv_template` as individual arguments. Use `{model}`, `{prompt}` for argv input, and `{effort}` to insert `effort_flag`. Prompts use stdin by default.

Choose `stream_format` from `qwen`, `agy`, `claude`, or `codex`. Set `signals` regexes for `quota`, `auth`, `reset` (with a named `reset` group), and optional `busy`. Use `token_shape="qwen"` if input includes cached tokens.

Set a read-only `auth_command` for doctor. Agy uses its existing `/usage` probe. For listings, set `model_probe` to `tab` or `json` with `model_probe_args`, or use `models.dev` with `models_dev_providers`. A new `usage_reader` module registers itself under its name.

Enable the executor in `[accounts]` and add its model rows to the catalogue as usual.

## Storing Keys & Account Limits

- **Never paste API keys** into chats, prompts, or repo files. Store them in `~/.zshenv` (zsh) or `~/.bashrc` (bash) with restrictive permissions (`umask 077`, e.g. `export KIMI_API_KEY=...`), then open a new shell or `source` the file.
- `key_env` for custom profiles must not start with `ANTHROPIC_` or `CLAUDE_`.
- Personal plan limits live outside the repo in `$AP_STATE_HOME/accounts.toml` (default `~/.local/state/agent-pipeline/accounts.toml`). Project `.agent-pipeline.toml` overrides per-machine plan metadata and quota settings through `[accounts.<account>]` and `[quota.<account>]`. See [the project config template](../templates/pipeline.toml).

## Usage readings

- Qwen’s local usage log provides monthly token and request totals with an unknown limit.
- The Kimi reader uses the profile key at `base_url/v1/usages` for 5-hour and monthly total and code windows.
- **Kimi meter limitation (unreconciled):** in live testing on 2026-12-15, `/v1/usages` reported open 5-hour headroom (92% open) while the Kimi Code console budget was already exhausted. Do not rely on the Kimi meter alone. Runtime quota-limit detection still pauses the account when Kimi refuses a request.

## Common Errors

| Symptom | Cause | Fix |
|---|---|---|
| `CLI not found` / `missing` | Binary not on `PATH` | Install CLI or add its bin dir to `~/.zshenv` / `~/.bashrc`. |
| `not logged in` | Expired or missing CLI auth | Re-run `/login`, `/auth`, or `codex login`. |
| `401` / `key rejected` on Kimi | Wrong key (`sk-ms-*`) or host | Use a Kimi Code key with the endpoint for your account region. |
| `key_env` missing/empty | Not exported in `aa`'s shell | Export in `~/.zshenv` / `~/.bashrc` and restart shell. |
| `You've hit your limit` | Quota window exhausted | `aa` pauses that account until reset; route to another enabled model. |

## In a dev container

Verified 2026-12-16 from inside the dev container.

- **Claude**: install: dev container feature (preinstalled). Config directory: `$CLAUDE_CONFIG_DIR` (default `~/.claude`). Headless login: `claude auth login` (`--claudeai`, `--console`, `--sso`, `--email <email>`) prints an OAuth URL to open in a browser; or run `claude` → `/login`. `claude auth status` (`--json` / `--text`) confirms. Verified as orchestrator, worker, and cross-family reviewer.
- **Codex**: install: `npm install -g @openai/codex`. Config directory: `$CODEX_HOME` (default `~/.codex`). Headless login: `codex login --device-auth` (device-code flow), or `printenv OPENAI_API_KEY | codex login --with-api-key` (`--with-access-token` also exists). `codex login status` confirms. See [Codex sandbox setup](devcontainer.md#codex-sandbox) for dedicated containers. Doctor probe, quota reader, and a live worker run (`codex/gpt-6-luna`, `AP_CODEX_SANDBOX=danger-full-access`, run `run-20261216-010931-629f51`) verified.
- **Qwen** (Experimental): install: `npm install -g @qwen-code/qwen-code`. Config directory: `~/.qwen`. Headless login: none. `qwen auth` is removed; run `qwen` in an interactive terminal and complete `/auth`, or set `--openai-api-key` / `--auth-type` through Qwen settings. No read-only login check (`aa doctor` reports `unknown (no read-only login check)`). Not exercised in a live authenticated container run.
- **Agy**: install: `curl -fsSL https://antigravity.google/cli/install.sh | bash` (installs to `~/.local/bin/agy`; add that directory to `PATH`). Config directory: `~/.gemini/antigravity-cli`. Headless login: `agy login --no-browser` (prints a URL and code); `agy login --status` exits 0 when signed in. Verified as worker and cross-family reviewer.
### Kimi Code

Create an API key in the [Kimi Code console](https://www.kimi.ai/code/console) with an active Kimi Code membership. AA uses the key through Claude Code. Set `KIMI_API_KEY` in the environment that starts `aa`. In the AA container, store the assignment in [`$AP_CONFIG_HOME/keys.env`](devcontainer.md#keys) and load it in the shell that launches the driver.

Enable `claude-kimi` in `[accounts].enabled` and add the `[profiles.kimi]` block from the [config template](../templates/pipeline.toml). Match the Anthropic-compatible URL to your account region. Kimi documents `https://api.kimi.ai/coding/` for global accounts and `https://api.kimi.com/coding/` for China. [Kimi Code setup](https://www.kimi.com/code/docs/en/third-party-tools/claude-code.html) · [Regional endpoints](https://www.kimi.com/code/docs/en/kimi-code/faq.html)

AA defaults to `kimi-for-coding` (K2.8 Preview) at low effort for routine work. The K3.1 flagships, the high-speed variants and the retiring K3 IDs require a named model or an explicit project opt-in under `[models].enabled`. K3.1 Pro Highspeed uses about twice the quota of standard K3.1 Pro. A profile with a `models` allowlist must include every Kimi model you intend to dispatch. [Kimi Code model configuration](https://www.kimi.com/code/docs/en/kimi-code/models.html)

Run `aa doctor --json` for the credential probe. Then, in a disposable Git repo configured for the profile, run:

```sh
aa run --model claude-kimi/k3.1-pro --new-file kimi-smoke.txt 'Write KIMI_OK to kimi-smoke.txt. Change only that file.'
aa wait <run_id>
```

Check that the worker snapshot contains `kimi-smoke.txt` with `KIMI_OK`. This exercises the same launch path as a normal AA task. See [Usage readings](#usage-readings) for the quota meter limitation.
