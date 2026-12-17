# Onboarding Guide

Use this guide during `${CLAUDE_PLUGIN_ROOT}/skills/onboard/SKILL.md` to turn a messy or legacy repo into a safe `aa` workspace in one short Q&A, or run Steps 3–4 as a re-alignment pass on an already-onboarded repo that lacks a Delivery Profile.

## Step 1: Inspect Candidate Backlogs
- Read `candidate_backlogs` from `aa doctor --quick --json` (e.g., `TODO.md`, `ROADMAP.md`, `backlog/*.json`, GitHub export files).
- Summarize what exists and ask the user to confirm:
  - Which backlog file is authoritative (do not invent a new `backlog/items/` directory unless requested).
  - Whether stale or duplicate items should be archived or ignored.
  - The command that lists graph-ready items and their `blocked_by` dependencies (e.g. a backlog script's `ready` / `deps` mode). Record it in the Delivery Profile; triage uses it for readiness and wave ordering. If none exists, note that dependencies are read by hand.

## Step 2: Seams, Hotspots & `never_send`
- Validate `detected_gate`: run it once or inspect it to ensure it fails on broken code and passes on clean trunk (not a no-op or lint-only stub).
- Identify a safe, documented test discovery or collection command and how it reports selected case counts. Record any unavailable discovery as a limitation; use the dispatch checks in [Worker Prompt Standard](prompt-standard.md) to validate selectors at dispatch HEAD. Inspect commands before running them, including backlog Verify text.
- Scan for high-churn/slop hotspots (oversized god-files, missing test seams, flaky tests) so initial tasks stay ≤ 5–6 files.
- Ask the user for paths/patterns that must never enter worker worktrees (`never_send`, e.g. `.env*`, `secrets/`, `docs/REF/**`). Choose how they are withheld with `[project] never_send_mode`:
  - `"sparse"` (default) hides matching paths from the worker's checkout only. The blobs stay in the shared git object store, so a worker can still read them with `git show`.
  - `"wall"` gives the worker a separate repository with no withheld blob, so the content itself is withheld. Its edits come back as `task/<run_id>`.
  - Wall limits: a withheld path the worker writes is restored from the base on return, so that edit is dropped; a new file the worker creates under a `never_send` pattern is dropped too, never carried back. `create` refuses a base with Git LFS (a `.gitattributes` setting `filter=lfs`) or a submodule (a `.gitmodules` file or a gitlink) - use the default (sparse) mode for those repositories. `worktree_setup` runs in the worker directory, which is a standalone repository, not a linked worktree (`{common_dir}` still points at the main repository's `.git`). With no `never_send` patterns, wall mode makes an ordinary linked worktree.
- If the repo needs a per-worktree bootstrap command (e.g. symlinking a build dir), configure `[project] worktree_setup = "..."` (placeholders: `{id}`, `{path}`, `{repo}`, `{common_dir}`).

## Step 3: Objectives, Specialist Lanes & External Skills
- Ask the user: *"What are the project's non-negotiable quality objectives, and what shortcuts would ruin it?"*
- Ask which work types must **not** go through blind routine dispatch:
  - **Deep technical / core domain** work (needs spike/measurement first, `large` class, mandatory cross-family review).
  - **UI / UX / craft** work (needs design skill such as `/impeccable` + visual render approval before coding).
  - **Owner / source gates** (taste calls, credentials, missing primary sources).
- Ask which commands must run after each merge (e.g. regenerate, re-pin, restamp). Record them in the profile's Landing steps section, format in the Delivery Profile template.
- Record the answers in a compact Delivery Profile from `${CLAUDE_PLUGIN_ROOT}/templates/delivery-profile.md` (a file `aa doctor` auto-discovers — `docs/aa-profile.md`, `docs/delivery-profile.md`, or `docs/ap-profile.md` — or any other path set as `[project] profile`, or a section in `CLAUDE.md` / `AGENTS.md`). `aa doctor --quick --json` reports the resolved path as `delivery_profile` and list any installed specialist skills the orchestrator should invoke around `aa`. If stored in a separate file, link it from `CLAUDE.md` / `AGENTS.md` (or ask the owner if those files are owner-approved) and refresh any stale `aa` blocks in root/handoff docs.

## Step 4: Priority, Triage & Minimal Config
- Ask the user: *"What is the #1 outcome you want landed first?"*
- On half-built or messy backlogs, run `${CLAUDE_PLUGIN_ROOT}/skills/triage/SKILL.md` on the candidate items first so unshaped, creative, or human-gated rows are not dispatched raw; then size 1–3 ready tasks using `${CLAUDE_PLUGIN_ROOT}/references/prompt-standard.md`.
- Write `.agent-pipeline.toml` from `${CLAUDE_PLUGIN_ROOT}/templates/pipeline.toml` with `[accounts]`, `[models]`, `[limits]`, and `[project]` (`gate`, `never_send`).
- Ask which shared resources cannot run concurrently (a single build dir, device, emulator, licence). Write each as a named cap under `[limits.resources]` (e.g. `build = 1`); runs then queue for it with `aa run --resource build`.
- Ask whether every worker run must declare its files. If yes, set `[project] require_scope = true` so `aa run` refuses a worker run without `--files` or `--new-file`.
- If the Delivery Profile is not at an auto-discovered path, set `[project] profile = "<repo-relative path>"`.
- Ask one question about roles: which account drives, which providers build, which review. Write `[roles]` from the answer; a single-provider project may leave `[roles]` out:
  ```toml
  [roles]
  orchestrator = "claude"
  workers = ["qwen", "claude-kimi"]
  reviewers = ["codex", "opus"]
  ```
- Re-run `aa doctor --quick --json` to confirm `needs_onboarding` is `false`.

`gate_written` patterns exclude matching paths from worker snapshots. `/device/` matches only at the repository root; `device/` matches at any depth.
