# Delivery Profile (Objectives & Specialist Lanes)

Copy this into your repo (e.g. `docs/ap-profile.md` or a section in `CLAUDE.md` / `AGENTS.md`) during onboarding or re-alignment. The orchestrator reads it once per session before dispatching tasks. If stored in a separate file, link it from `CLAUDE.md` / `AGENTS.md` (or ask the owner if those files are owner-approved) and update any stale `ap` blocks in root/handoff docs so future sessions discover it.

## 1. North Star & Never-Cheat Rules

State what "good" means for this project and the shortcuts a worker must **never** take—even if a shortcut would pass a unit test:

- **Core objective:** `<1–2 sentences: what the product must actually achieve>`
- **Non-negotiable method:** `<e.g. "Model the physical circuit; never substitute a stock DSP library">`
- **Craft / UX bar:** `<e.g. "Follow PRODUCT.md; must read as a physical device, never generic default widgets">`
- **Evidence bar:** `<e.g. "Derive expected values before measuring; never loosen a test to turn it green">`
- **Gate-written / orchestrator-owned paths:** `<e.g. bench-baselines/*.json, generated indexes, T9 restamps — list paths the gate or orchestrator writes after the worker finishes, and include this list in cross-family review prompts>`

## 2. Specialist Lanes

Map work types to how the orchestrator must handle them instead of blasting every item through default `aa run`:

| Lane | Examples | Handling | Model / Class | Human / Skill Gate |
|---|---|---|---|---|
| **Routine** | Tools, docs, bounded bugfixes | `aa run` (auto-routed) | `small` / `medium` | Gate + `diff_stat` |
| **Deep Technical** | Core domain math, architecture, risky refactors | Measure/spike first if unknown; inject Never-Cheat rules | `large`, pinned (see [prompt standard](../references/prompt-standard.md)) | Mandatory cross-family `skills/review/SKILL.md` (+ domain/ear/bench check if needed) |
| **UI / UX / Craft** | Layouts, controls, interactive flows | Design/render loop *before* coding | Design skill first; `medium`/`large` for impl | Invoke design skill (e.g. `/impeccable`) → human visual approval → then `aa run` |
| **Unknowns / Research** | Missing primary source, root cause unknown | Bounded spike or research only; never guess | Strong reasoning model or interactive | Stop if primary source is missing (`NEEDS_SOURCE`) |
| **Owner Calls** | Taste, product scope, credentials, trade-offs | Park; do not dispatch | — | Batch into Owner Decision Sheet |

## 3. Available Specialist Skills & References

List installed skills or project docs the orchestrator should call before/around `aa`:

- **UI / Design:** `<e.g. /impeccable, PRODUCT.md>`
- **Architecture / Unshaped Features:** `<e.g. brainstorming, spec-driven-development>`
- **Deep Debugging:** `<e.g. systematic-debugging>`
- **Project Constraints / Invariants:** `<e.g. CLAUDE.md, docs/decisions/ADR-*.md>`

## 4. Landing Steps

Ordered commands the project runs after a merge to trunk. Run them in order from the repo root. Each step is one command with a short reason.

1. `<command>` — regenerate generated files
2. `<command>` — re-pin versions or fixtures
3. `<command>` — restamp generated stamps or indexes

Write `None recorded.` when there are none.
