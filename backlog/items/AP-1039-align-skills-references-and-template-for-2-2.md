---
id: AP-1039
title: "Update skills, references, the config template and README for 2.2 driver-meter, pool, family, retry and wait behaviour"
name: "Teach drivers the 2.2 signals"
status: blocked
class: standard
depends: [AP-1035, AP-1036, AP-1037]
files: [skills/orchestrate/SKILL.md, skills/review/SKILL.md, references/prompt-standard.md, references/providers.md, templates/pipeline.toml, README.md]
verify: "python3 -m unittest tests.test_install_entry tests.test_release_check"
slot: none
priority: P1
type: docs
scope: 2.2-skills
source: "2.1.1 soak AA-FB-1, 3, 4, 5, 6, 7 and the small-and-clear score, 2026-12-18"
---

## Goal

Several soak misses happened even though the guidance already existed. The retry example dropped `--model`, the template comment implied an exclusive reserve, and nothing explained agy pools or model families. Align every driver-facing text with the 2.2 mechanics, without duplicating a rule across files.

## Acceptance

1. `skills/orchestrate/SKILL.md` stays at 380 words or fewer (`wc -w`), and:
   - **Wait:** read `worker_status` and `attention` before `status`. `status` is transport only.
   - **Red:** the retry line says that a non-model cause keeps a prior pin, and that `--model auto` re-routes (OD-1 A).
   - **Stop rule:** before each dispatch, read `aa status --driver`. Stop or rotate on the live driver meter, never on a reading marked `stale`.
2. `references/prompt-standard.md`:
   - The Run Events section adds one rejected-then-fixed example. It names the reason codes (`summary_too_long`, `command_multiline`, `unknown_key`) and says `aa wait` reports `events_rejected_reasons` and the refused line numbers.
   - The `worker_status` paragraph describes `attention` and `evidence_events`.
   - The rework bullet (`:27`) states OD-1 A: aa keeps the pin itself, so the driver no longer re-passes `--model`.
   - Existing limits are stated once only.
3. `references/providers.md` adds an "Accounts, pools and families" section:
   - An account is billing, a pool is a sub-window (agy `gemini` and `3p`), and a family is the model vendor.
   - Independent review needs a different account and a different family.
   - The agy effort-suffix rule (`<id>-<effort>`).
   - `agy-claude-*` routes are on by default, and how to turn them off with `[models] disabled`.
   - How to read `pools` in `aa status`.
4. `skills/review/SKILL.md:8` says the reviewer differs from the builder in account and family unless `independent: false`.
5. In `templates/pipeline.toml`, `[roles]` replaces the misleading comment at `:58` with: "the reserve applies only from reserve_at; list workers to keep builds off the driver's account". It also adds a commented exclusive-driver example (`orchestrator = "codex"`, `workers = ["claude", "agy"]`, `reviewers = ["claude", "agy", "qwen"]`).
6. In `README.md`, the `aa wait` example and the bullet at `:95` show `worker_status` and `attention` first and mention `events_rejected_reasons`. The `aa status` bullet mentions sample age, `stale` and `pools`.
7. A consistency check passes: `grep` finds each new rule in exactly one reference file, and skills link to it rather than restating it.

## Non-goals

- No version or pin changes (`AP-1040`, `AP-1041`).
- No Python changes.

## Context

- `skills/orchestrate/SKILL.md:29-34` (349 words at 2.1.1).
- `references/prompt-standard.md:24-28,86-106`, `references/providers.md:10,56`, `templates/pipeline.toml:57-66`, `README.md:68,95`.
- `docs/design/2026-12-18-2.2-soak-alignment.md` (OD-1, OD-2, OD-3, R-1, R-2).
