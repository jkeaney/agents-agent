---
name: onboard
description: Interactive onboarding Q&A when aa doctor --quick --json reports needs_onboarding is true.
---

# Onboard

Run this once when `aa doctor --quick --json` returns `needs_onboarding: true` on an unconfigured or messy/legacy repository. You can also run Steps 3–4 as a **re-alignment pass** on an already-onboarded repo (`needs_onboarding: false`) that lacks a Delivery Profile or has drifted. Follow `../../references/onboard.md` for the detailed checklist.

## Workflow (Interactive Q&A)

1. **Backlog discovery:** inspect `candidate_backlogs` (`.md` / `.json` files reported by `aa doctor`) and ask the user which file(s) are the source of truth, what backlog format to keep, and which command lists ready items and dependencies.
2. **Codebase, gate & secrets check:** review architecture and slop/coupling hotspots, confirm or refine `detected_gate` so the test gate is real and non-trivial, and identify sensitive files or secrets paths for `never_send`.
3. **Objectives, specialist lanes & skills:** ask what "good" means, what shortcuts are forbidden (Never-Cheat rules), which domains need specialist models, external skills (e.g., `/impeccable`, `brainstorming`), or human sign-off, and record them using `../../templates/delivery-profile.md` at a discoverable profile path.
4. **Top priority & config:** ask the user for the single top priority to tackle first, triage its initial tasks via `../triage/SKILL.md` (and size them per `../../references/prompt-standard.md`), and write the project’s minimal `.agent-pipeline.toml` (only `[accounts]`, `[models]`, `[limits]` with any `[limits.resources]` caps, and `[project]` with `gate`, `never_send`, and optionally `require_scope` and `profile`).

Stop once `.agent-pipeline.toml` and the Delivery Profile are written, the user confirms the gate and backlog source of truth, and the first task is ready for `../orchestrate/SKILL.md`.
