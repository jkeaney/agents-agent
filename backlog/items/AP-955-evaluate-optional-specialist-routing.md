---
id: AP-955
title: "Test optional lane recommendations"
name: "Evaluate optional specialist routing"
status: parked
class: heavy
depends: [AP-953, AP-954]
files: [references/prompt-standard.md, docs/ap-profile.md, docs/plans/harness-replay.md, docs/retros/ap18-lanes.md]
verify: "python3 tools/run_tests.py --budget 120"
slot: none
priority: P2
type: test
scope: H-harness
source: "Owner-directed ap 1.8 release, 2026-12-13"
---

## Goal

Find out whether letting the orchestrator override a lane recommendation (advisory routing) gives better results or lower cost than the fixed lane pins, and keep that question apart from the prompt-length question in AP-953.

**What it is for.** Objective 2 of `docs/ap-profile.md` (right model for each task at the lowest real cost). Today Deep Technical work is pinned to the strongest model and cross-family review (`docs/ap-profile.md` section 3, pin policy AP-933). If the data showed those pins cost more without better first-pass results, this item would produce a written proposal. It would not change routing: mandatory pins, audio slots and investigator pins stay, and nothing relaxes automatically.

**History.** Planned as package H2 of the 1.8 harness review (`docs/plans/2026-12-13-harness.md:161`), after G1 and H1. H1 (AP-954) shipped in 1.8: `ap run --lane` and `--reason` record a lane and a reason code whenever a model is named by hand, and `ap stats` groups outcomes by class, lane and override. That is the measurement hook this item needs. On 2026-12-15 the scope review parked H2 with G1 (owner decision D5): it is a paired live replay and no spend is approved. The 1.8 notes say lane flexibility was not measured.

**Status of dependencies.** AP-954 is done. AP-953 is parked, so this item stays parked until AP-953 has run, or the owner decides to run them as one replay.

**Unpark when** the owner approves replay spend and AP-953 is done or deliberately merged into the same budget. Also needed: explicit owner supersession of the AP-933 pin policy before any proposal can be adopted (an Owner Call, not dispatchable). Rewrite the Acceptance as yes/no statements first.

**How it would work in ap once the vision is met.** Same replay as AP-953 on the same task list, changing only the model choice. One arm follows the fixed pin. The other arm names the model the orchestrator would prefer, with `ap run --model ... --lane <lane> --reason <code>`. After landing, `ap stats` shows override results and cost by class, with `overrides` against `router` rows. The result is a section in `docs/retros/ap18-lanes.md` and, if the numbers support it, a proposal in `docs/ap-profile.md` that the owner accepts or rejects.

## Acceptance

1. Repeat paired protocol varying only advisory routing.
2. Keep one worker per row, audio slots and investigator pins.
3. Compare override results and cost by class.
4. Document proposal separately pending explicit supersession of AP-933 pin policy.
5. No automatic relaxation.
6. Use the orchestrator for replay dispatch. Record paired results, exclusions and decision in the assigned retrospective. If live inputs or spend are unavailable, document the gap and retain existing defaults without claiming a win.

## Non-goals

No change to mandatory pins or production policy without owner decision.

## Context

- Source of intent: H2 in `docs/plans/2026-12-13-harness.md:161`; recording hook H1 is AP-954 (done). Replay protocol: `docs/plans/harness-replay.md`. Park decision: D5 in `docs/plans/2026-12-15-1.8-scope.md`.
- Lane definitions and pin policy: `docs/ap-profile.md` section 3.
- Depends on AP-953; overlaps it on `references/prompt-standard.md` and `docs/plans/harness-replay.md`, so never run both at once.
