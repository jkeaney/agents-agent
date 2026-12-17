# Delivery Profile (Objectives & Specialist Lanes)

Copy this into your repo (e.g. `docs/ap-profile.md` or a section in `CLAUDE.md` / `AGENTS.md`) during onboarding or re-alignment. The orchestrator reads it once per session before dispatching tasks. If stored in a separate file, link it from `CLAUDE.md` / `AGENTS.md` (or ask the owner if those files are owner-approved) and update any stale `ap` blocks in root/handoff docs so future sessions discover it.

`aa` finds the profile automatically at `docs/aa-profile.md`, `docs/delivery-profile.md` or `docs/ap-profile.md`, or at the path set by `[project] profile` in `.agent-pipeline.toml`. `aa doctor --json` reports it as `delivery_profile`.

## 1. North Star & Never-Cheat Rules

State what "good" means for this project and the shortcuts a worker must **never** take—even if a shortcut would pass a unit test:

- **Core objective:** `<1–2 sentences: what the product must actually achieve>`
- **Non-negotiable method:** `<e.g. "Model the physical circuit; never substitute a stock DSP library">`
- **Craft / UX bar:** `<e.g. "Follow PRODUCT.md; must read as a physical device, never generic default widgets">`
- **Evidence bar:** `<e.g. "Derive expected values before measuring; never loosen a test to turn it green">`
- **Gate-written / orchestrator-owned paths:** `<e.g. bench-baselines/*.json, generated indexes, T9 restamps — list paths the gate or orchestrator writes after the worker finishes, and include this list in cross-family review prompts>`

## 2. Backlog Readiness & Resource Classes

- **Ready / dependency-graph command:** `<command that lists ready items and the graph; used for fan-out and critical-path wave ordering>`
- **`shaped` dispatch criteria:** an item is dispatchable only when it has `Files`, `Verify`, testable `Acceptance`, a `class`, and resource needs, all checked against live `HEAD`. This is separate from being unblocked in the graph.
- **Resource slots:** `[limits.resources]` in `.agent-pipeline.toml` caps concurrency per scarce resource, e.g. `build = 1`, `audio = 1`, `gate = 1`. Record which slots this project uses: `<slots and what each protects>`.
- **Scope requirement:** `[project] require_scope = <true|false>` — `<whether every run must declare its files>`.

## 3. Specialist Lanes

Classify by cost of a wrong answer, and route empirically (measured results, no brand rules). High blast radius gets `large` or a pinned strong model plus cross-family review. Low blast radius, where the gate catches misses cheaply, gets `small` / `medium`.

| Lane | Examples | Handling | Model / Class | Human / Skill Gate |
|---|---|---|---|---|
| **Routine** (low blast radius) | Tools, docs, bounded bugfixes | `aa run` (auto-routed) | `small` / `medium` | Gate + `diff_stat` |
| **Deep Technical** (high blast radius) | Core domain math, architecture, risky refactors | Measure/spike first if unknown; inject Never-Cheat rules | `large`, pinned (see [prompt standard](../references/prompt-standard.md)) | Mandatory cross-family `skills/review/SKILL.md` (+ domain/ear/bench check if needed) |
| **UI / UX / Craft** | Layouts, controls, interactive flows | Design/render loop *before* coding | Design skill first; `medium`/`large` for impl | Invoke design skill (e.g. `/impeccable`) → human visual approval → then `aa run` |
| **Unknowns / Research** | Missing primary source, root cause unknown | Bounded spike or research only; never guess | Strong reasoning model or interactive | Stop if primary source is missing (`NEEDS_SOURCE`) |
| **Owner Calls** | Taste, product scope, credentials, trade-offs | Park; do not dispatch | — | Batch into Owner Decision Sheet |

## 4. Available Specialist Skills & References

List installed skills or project docs the orchestrator should call before/around `aa`:

- **UI / Design:** `<e.g. /impeccable, PRODUCT.md>`
- **Architecture / Unshaped Features:** `<e.g. brainstorming, spec-driven-development>`
- **Deep Debugging:** `<e.g. systematic-debugging>`
- **Project Constraints / Invariants:** `<e.g. CLAUDE.md, docs/decisions/ADR-*.md>`

## 5. Landing Steps

Ordered commands the project runs after a merge to trunk. Run them in order from the repo root. Each step is one command with a short reason.

1. `<command>` — regenerate generated files
2. `<command>` — re-pin versions or fixtures
3. `<command>` — restamp generated stamps or indexes

Write `None recorded.` when there are none.
