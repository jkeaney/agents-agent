---
name: triage
description: Classify backlog items before dispatch so specialist, unshaped, creative, or human-gated work is not blasted through routine aa run.
---

# Triage: Readiness & Specialist Routing

Run this on a half-built/messy backlog, at wave boundaries, or whenever a task touches a complex or subjective domain. Read the project's Delivery Profile (project’s `docs/ap-profile.md`, `CLAUDE.md`, or `AGENTS.md`; template: `../../templates/delivery-profile.md`) first, and **re-verify candidate items against the live tree before classifying** — prior backlog reviews go stale.

## Classify Every Candidate Item

Assign one bucket before calling `aa run`:

1. **`READY_STANDARD`** — Clear acceptance, bounded scope (≤ 5–6 files and ≤ 2 behaviours changed), verifiable, routine domain.
   - **Action:** Dispatch via `aa run --task-class <small|medium>` (auto-routed).
2. **`READY_SPECIALIST`** — Clear acceptance, *but* high-stakes domain (deep technical, core architecture, security, performance).
   - **Action:** Dispatch via `aa run` with `--task-class large` and the model pinned per the Model pin check in `../../references/prompt-standard.md`, include the project's Never-Cheat rules in the prompt, and require `../review/SKILL.md`.
3. **`NEEDS_SPEC`** — Intent is clear, but missing acceptance criteria, `Files:`, `Verify:`, or too large (> 5–6 files or > 2 behaviours).
   - **Action:** Shape or split into bounded, verifiable tasks (`../../references/prompt-standard.md`) before calling `aa run`.
4. **`SPIKE_FIRST`** — Real problem, but root cause, feasibility, design, or an unmeasured numeric target is unproven.
   - **Action:** Do **not** dispatch a production edit. If the item requires hitting a numeric target/threshold nobody has measured on the live tree, measure floors first. Run a bounded **measurement or diagnostic spike** (see `../../references/prompt-standard.md`) whose output is evidence + options, then decide and split into implementation tasks.
5. **`DESIGN_LOOP`** — Creative, UI/UX, or multi-option architectural work where tests alone cannot judge quality.
   - **Action:** Exit routine `aa run`. Invoke the designated specialist skill (e.g., `/impeccable`, `brainstorming`, `spec-driven-development`) to produce a spec, mock, or visual render. Loop with the human until approved, *then* convert the approved design into bounded `aa run` tasks.
6. **`NEEDS_HUMAN` / `NEEDS_SOURCE`** — Taste call, scope trade-off, credentials, or missing primary source/datasheet.
   - **Action:** Park the item; never let a worker guess. Add it to a batched **Owner Decision Sheet** and move on to the next clear item.
7. **`DEFERRED` / `HELD`** — Clear and ready on paper, but intentionally parked until a milestone or external trigger (e.g., release packaging).
   - **Action:** Do not dispatch; record the wake-up condition so it is not picked accidentally.

Before any `aa run`, apply the dispatch checks in `../../references/prompt-standard.md`.

## Owner Decision Sheet Format

Batch human-gated items so the owner answers once instead of being interrupted per ticket:

```text
### <ITEM_ID>: <short title>
- Context: <1–2 lines of verified fact>
- Options: (A) ... | (B) ... | (C) ...
- Recommendation: <option + 1-line rationale grounded in project North Star>
```

## Switching Loops Mid-Flight

If an in-flight `aa run` task fails 2 rework rounds or hits a fundamental technical/design wall (e.g. a measurement shows the assumed approach cannot meet the target), **reclassify it** into `SPIKE_FIRST`, `DESIGN_LOOP`, or `NEEDS_HUMAN` rather than retrying the same approach.
