---
id: AP-953
title: "Measure a shorter worker brief"
name: "Measure shorter worker instructions"
status: parked
class: heavy
depends: [AP-943, AP-945, AP-947, AP-948, AP-949, AP-951, AP-952, AP-954]
files: [references/prompt-standard.md, docs/plans/harness-replay.md, docs/retros/ap18-prompts.md]
verify: "python3 tools/run_tests.py --budget 120"
slot: none
priority: P2
type: test
scope: G-harness
source: "Owner-directed ap 1.8 release, 2026-12-13"
---

## Goal

Find out whether a shorter worker brief (`references/prompt-standard.md`) costs less per landed task without lowering first-pass quality. Today nobody knows: the brief grew over many releases and no run has compared it with a trimmed one on identical starting states.

**What it is for.** Objective 4 of `docs/ap-profile.md` (fast and cheap to drive) and objective 3 (quality measured). The deliverable is a retro, `docs/retros/ap18-prompts.md`, and at most a trimmed `references/prompt-standard.md`. It must never remove Never-Cheat rules, constraints 1 to 18 or traps 1 to 13.

**History.** Planned as package G1 of the 1.8 harness review (`docs/plans/2026-12-13-harness.md:143`). On 2026-12-15 the scope review parked it (owner decision D5, `docs/plans/2026-12-15-1.8-scope.md`): it is a paired live replay and nobody has approved replay spend, so without money it could only write "nothing was measured". It no longer gates 1.8. The 1.8 retro and changelog say prompt length was not measured and make no claim.

**Status of dependencies.** Every item it depends on is done (AP-943, 945, 947, 948, 949, 951, 952, 954), so the only thing holding it is the spend decision. AP-955 depends on it.

**Unpark when** the owner sets a dollar cap and a per-arm ceiling for a replay (`docs/plans/harness-replay.md`: cap first, stop both arms when the next call could exceed it, never infer dollars from tokens). Then set `status: ready`, and rewrite the Acceptance so each bullet is a yes/no statement (the "Promoting a blocked item" rules in the scope plan).

**How it would work in ap once the vision is met.** The orchestrator, not Python, runs the replay with the verbs that already exist. For each of the seven tasks in `docs/plans/harness-replay.md`: clone the repo twice at the task's base commit into disposable directories, install the old brief in one arm and the shorter brief in the other, and dispatch one worker per arm with the same `--model`, `--effort` and gate, alternating which arm goes first. Collect with `ap wait`, record each run with `ap record`, and read first pass, wall time and role tokens from `ap stats` (telemetry from AP-947 and AP-948). A shorter brief wins only if the paired median usage is lower with no new failures. Any other result keeps the current brief and says so.

## Acceptance

1. Inventory ap skills and a pilot project's config, profile, brief and handoff.
2. Check installed audit command availability and record manual equivalent if absent.
3. Pair 6–8 landed tasks at original bases in isolated disposable repos with fixed model, effort and gate, alternating order under approved spend.
4. Record hashes, first pass, wall time, role tokens and priced cost.
5. Keep Never-Cheat, constraints 1–18 and traps 1–13.
6. Remove only redundant checks with lower paired median usage and no new failures.
7. Publish limitations and separate <private-codename> patch recommendations.
8. Use the orchestrator for replay dispatch. Record paired results, exclusions and decision in the assigned retrospective. If live inputs or spend are unavailable, document the gap and retain existing defaults without claiming a win.

## Non-goals

No simultaneous lane change or writes to consumer projects.

## Context

- Source of intent: G1 in `docs/plans/2026-12-13-harness.md:143`. Task list, isolation and stop rules: `docs/plans/harness-replay.md`. Park decision: D5 in `docs/plans/2026-12-15-1.8-scope.md`. Dispatch and landing rules: `docs/plans/2026-12-13-drive-1.8.md`.
- 1.8 evidence that already exists: `docs/retros/ap18-baseline.md`, `docs/retros/ap18-integration.md` (no per-landing uncached baseline, small samples) and the audit `docs/retros/ap18-review.md`.
- Unlocks AP-955. Overlap with AP-955 on `references/prompt-standard.md` and `docs/plans/harness-replay.md`: run AP-953 first.
