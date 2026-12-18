---
name: orchestrate
description: Drive backlog delivery with thin aa: preflight, triage, dispatch, wait, verify, merge, and record.
---

# Orchestrate

Plugin paths are relative to each skill’s directory; project paths to the user’s repository.

You drive; Agents Agent (`aa`) isolates workers. Never edit trunk for workers.

## 1. Preflight

Run `aa doctor --quick --json`.
- `needs_onboarding: true`: follow `../onboard/SKILL.md` first.
- Provider auth/quota errors: `../../references/providers.md`.
- Read the Delivery Profile at `delivery_profile` (else `CLAUDE.md`) once per session.

## 2. Pre-Dispatch Gate

Shape and order the wave with `../triage/SKILL.md`.

## 3. Delivery Loop

Per `../../references/prompt-standard.md`, dispatch shaped items together up to `[limits] max_parallel`.
1. **Dispatch:** read `aa status --driver`; stop or rotate on the live meter, never a `stale` reading. See `../../references/providers.md`. Use a self-contained prompt (no `never_send` paths/secrets), then:
   `aa run --task-class <small|medium|large> --item <id> --prompt <file> --files <paths> [--new-file <paths>] [--require-path <paths>] [--resource <name>]`
   - Pin `--model` per the prompt standard; else the router picks. `effort: "none"` means `qwen` has no effort flag.
2. **Wait:** `aa wait --next` (or `aa wait <id> --timeout <below_shell_cap>`). Read `worker_status` and `attention` before `status` (transport only): `done`/`partial` → verify; `blocked`/`stale_premise`/`needs_source` → fix or re-triage, never blind-retry. If `report_truncated`, read `report_path` or `--full-report`.
3. **Verify:** check `diff_stat` and `out_of_scope_paths`, run the gate. For risky/specialist changes, review per `../review/SKILL.md` via `aa run --role reviewer --of <run_id> --prompt <file>`, record it `abandoned`. Exit 2 (no independent reviewer): Routine pins another provider's `--model`, verdict not independent; Deep Technical asks the owner.
4. **Land, Hold or Rework:**
   - **Green:** merge `task/<run_id>` into clean trunk (`--squash` needs re-gating), run the Profile's Landing steps, then `aa record <id> --outcome landed`.
   - **Waiting** on an external gate, dependency or owner: `aa record <id> --hold <reason>`.
   - **Red:** `aa record <id> --outcome rework --cause <package|stale_premise|package_verify|package_scope|model|environment|other> --notes <file>`, then `aa run --item <id> --prompt <file>` (auto-bases on the failed branch). A non-model cause keeps a prior pin; `--model auto` re-routes. See `../../references/prompt-standard.md`.

## 4. Discipline

- Never read full diffs on green routine runs or `gate_written` artifacts; skip review on docs/trivial edits.
- Reclassify failed rework via `../triage/SKILL.md`.
- **Keep landing until the backlog is done or blocked.** When context is heavy, write a handover ending in the exact resume command (e.g. `aa status`).
