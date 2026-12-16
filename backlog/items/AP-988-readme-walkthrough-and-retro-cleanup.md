---
id: AP-988
title: "Add end-to-end terminal walkthrough to README and clean up internal project retros"
name: "Add README walkthrough and scrub retros"
status: done
depends: [AP-986, AP-987]
class: light
files: [README.md, docs/retros/, docs/plans/, docs/archive/plans/]
verify: "python3 tools/run_tests.py --budget 120"
slot: none
priority: P2
type: docs
scope: 1.9-onboarding
source: "v1.8.3 public-readiness review (2026-12-16)"
---

## Goal

Give first-time public users a concrete 60-second picture of what running `ap` looks like (real CLI output from `ap init` through `ap stats`) and remove or archive private internal-project retros (`<private-codename>-live-run-*`) per the owner's visibility decision before the repo goes public.

## Acceptance

1. `README.md` includes a concise end-to-end example showing realistic (non-fabricated, captured from a real disposable repo run) output for `ap init`, `ap doctor --quick --json`, `ap run`, `ap wait --next`, `ap record --outcome landed`, and `ap stats`.
2. Private internal-project retros and prompts referencing `<private-codename>` (`docs/retros/<private-codename>-live-run-*.md`, `docs/plans/*<private-codename>*`) are removed or moved per Owner Call #4 before public launch.
3. No broken relative links exist in `README.md` or `docs/install-and-update.md`.
4. `python3 tools/run_tests.py --budget 120` passes.

## Non-goals

- No rewriting of `skills/` or `CLAUDE.md`.
- Do not delete any `docs/` files until Owner Call #4 (whether to remove private `<private-codename>` retros/plans from the public tree) is answered.

## Context

- `README.md:47-63` currently shows commands without example output.
- Private project files were reviewed in Owner Call #4 and are not part of the public tree.
- Overlap: `README.md` with `AP-986`, `AP-987`, and `AP-989` (run after `AP-986` and `AP-987`, before `AP-989`).
