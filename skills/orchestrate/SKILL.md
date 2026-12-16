---
name: orchestrate
description: Drive backlog delivery with thin aa: preflight, triage, dispatch, wait, verify, merge, and record.
---

# Orchestrate

Plugin paths are relative to each skill’s directory; project paths to the user’s repository.

You drive; Agents Agent (`aa`) isolates workers. Never edit trunk for workers.

## 1. Preflight (1 call)

Run `aa doctor --quick --json`.
- If `needs_onboarding` is `true`, follow `../onboard/SKILL.md` first.
- On provider auth/quota errors, see `../../references/providers.md`.
- Read the project's Delivery Profile (`docs/ap-profile.md` or `CLAUDE.md`) once per session for North Star rules and Specialist Lanes.

## 2. Pre-Dispatch Gate

Before dispatch, classify non-routine work with `../triage/SKILL.md`.

## 3. Delivery Loop

For each ready task (`../../references/prompt-standard.md`): dispatch independent items together up to `[limits] max_parallel`, checking file overlap first; collect each with `aa wait --next`.
1. **Dispatch:** write a self-contained prompt (no `never_send` paths/secrets), then:
   `aa run --task-class <small|medium|large> --item <id> --prompt <file>`
   - Pin `--model` per the prompt standard; else the router picks. `effort: "none"` means `qwen` has no effort flag.
2. **Wait:** `aa wait --next` (or `aa wait <id> --timeout <below_shell_cap>`, e.g. `540` for a 600s cap, or background it). `stop_reason: "result_grace"` is a clean exit-0 finish.
3. **Verify:** check `diff_stat` against scope and run the gate. For risky/specialist changes, write a review prompt per `../review/SKILL.md` and run `aa run --role reviewer --of <run_id> --prompt <file>`, wait, and record it `abandoned`. If it exits 2 (no independent reviewer; `review_gaps` names the builder's account), Routine: pin another provider's `--model`, verdict not independent; Deep Technical: stop and ask the owner. Cases: "Review walkthroughs" in `../../references/prompt-standard.md`.
4. **Land or Rework:**
   - **Green:** merge (`git merge`, or `--squash` and re-gate) `task/<run_id>` into clean trunk, run the Landing steps in the Delivery Profile, then `aa record <id> --outcome landed`.
   - **Red:** `aa record <id> --outcome rework --cause <package|model|environment|other> --notes <file>`, then re-run `aa run --item <id> --prompt <file>`. `aa` auto-bases on the failed branch and inherits `--notes`.

## 4. Discipline & Loop-Switching

- **Never read full diffs on green routine runs or `gate_written` artifacts:** trust `diff_stat` + gate; skip review on docs/trivial edits.
- Reclassify failed rework via `../triage/SKILL.md`.
- **Keep landing until the backlog is done or blocked.** Rotate the session only when context is heavy: write a handover ending in the exact resume command (e.g. `aa status`).
