# Security Policy

## Autonomous Worker Execution

Workers launched by `aa run` execute headless coding CLIs with autonomous permission flags, for example Claude Code `--permission-mode bypassPermissions`, Qwen `--approval-mode yolo`, and Codex with `danger-full-access` in the dedicated AA dev container (`workspace-write` by default elsewhere). A worker can run arbitrary commands, including your project's test gates and hooks.

Never point untrusted prompts, or untrusted repositories with malicious test gates or hooks, at an unisolated host environment.

## Isolation Layers

1. **Git worktree isolation.** Each worker runs in a dedicated external worktree (`$AP_WORKTREE_ROOT/<run_id>`). Trunk stays untouched until the orchestrator verifies and merges the result.
2. **`never_send` path protection.** `[project] never_send` in `.agent-pipeline.toml` withholds sensitive repository paths from worker checkouts. `never_send_mode = "sparse"` is the default; `"wall"` strips withheld blobs and history by using an isolated mirror object store. `scrub_env` removes `*TOKEN*`, `*KEY*`, `*SECRET*`, `*PASSWORD*`, and `*CREDENTIAL*` environment variables from worker processes unless they are listed in `keep_env`.
3. **Dev container boundary.** Running `aa` inside a dedicated dev container (`templates/devcontainer.json`, with capped CPU, init, and scoped volume mounts) makes the container the outer OS boundary for autonomous workers.

## Rename note

The command was renamed from `ap` to `aa` (Agents Agent). Config (`.agent-pipeline.toml`) and `AP_*` environment variables keep their names, so the isolation settings above apply unchanged. Reports about an older `ap` release are still welcome through the same channel.

## Reporting a Vulnerability

Do **not** open a public GitHub issue for a security vulnerability.

Report it privately through GitHub Security Advisories:
<https://github.com/jkeaney/agents-agent/security/advisories/new>

Include reproduction steps and the affected version (`aa --version`).
