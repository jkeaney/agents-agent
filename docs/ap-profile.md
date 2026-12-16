# Delivery Profile — `agent-pipeline` (`ap`)

`ap`'s North Star objectives, delivery Never-Cheat rules, and Specialist Lanes. Hard repo invariants (Python-vs-Markdown boundary, CLI surface, config schema, stdlib-only, word/secret caps, and test command) live in [CLAUDE.md](../CLAUDE.md) and are not repeated here.

## 1. Objectives (North Star)

| # | Objective | Done / Healthy When |
|---|---|---|
| 1 | **Runs any project** (any language, any backlog, minimal setup) | A fresh repo goes from `ap init` + onboarding to a landed item in one sitting without forcing a backlog format or adapter. |
| 2 | **Right model for each task, at the lowest real cost, across providers** | Builds spread across available providers; cost per landed item falls; frontier/top-tier models are reserved for `large` or escalated work. |
| 3 | **Done well, with quality measured** | Every worker runs in an isolated worktree (`never_send` enforced), passes the project gate, gets cross-family review when risky, and records first-pass rate, rework, and spend in the JSONL ledger (`ap stats`). |
| 4 | **Fast and cheap to drive** | Orchestrator overhead stays low (minimal calls and context per landing; concise JSON outputs; fresh session only on context pressure, per [orchestrate](../skills/orchestrate/SKILL.md)). |
| 5 | **Keeps the project and models healthy** | `ap doctor` surfaces repo health, onboarding needs, crashes, quota resets, and provider auth in one call; `ap models check`/`refresh` keeps the catalogue current. |
| 6 | **Small and clear** | Minimal, single-purpose modules, concise skills/references, and a small CLI surface that stays easy to understand and verify. |

## 2. Never-Cheat Rules

- **Process & data safety:** Never drop process-group kill guards, SIGTERM snapshots, `never_send` sparse-checkout enforcement, or worktree conflict checks to simplify code or make tests pass.
- **Evidence bar:** Verify behavior directly against the test suite and live CLI output; never loosen or delete a behavioral assertion just to turn a gate green.
- **Honest telemetry:** Never fabricate, suppress, or bypass token/cost/outcome recording in the JSONL ledger.

## 3. Specialist Lanes

| Lane | Examples | Handling | Model / Class | Gate |
|---|---|---|---|---|
| **Routine** | CLI flags, docs, bounded bugfixes, unit tests | `ap run` (auto-routed) | `small` / `medium` | Full `unittest` gate + `diff_stat` |
| **Deep Technical** | Executor stream parsing, process supervision, worktree isolation, quota/usage readers, router/telemetry | Spike/reproduce first if unknown; inject Never-Cheat rules | `large`, pinned (see [prompt standard](../references/prompt-standard.md)) | Mandatory cross-family `skills/review/SKILL.md` + full `unittest` gate |
| **Skills & Prompts** | `skills/*/SKILL.md`, `references/*.md`, `templates/*` | Keep `orchestrate/SKILL.md` within its word cap; zero rule duplication | `medium` / `large` | Word-count check + consistency check across skills/README |
| **Unknowns / Provider Drift** | Live provider CLI flag changes, undocumented quota endpoints, stream format shifts | Bounded probe/spike first; never guess wire formats | Interactive or strong reasoning model | Stop (`NEEDS_SOURCE`) if live CLI/API behavior cannot be verified |
| **Owner Calls** | Public CLI verb changes, `.agent-pipeline.toml` schema changes, provider/account policy, releases | Park; do not dispatch | — | Batch into Owner Decision Sheet |

## 4. Landing Steps

Ordered commands the project runs after a merge to trunk. Run them in order from the repo root. Each step is one command with a short reason.

1. `<command>` — regenerate generated files
2. `<command>` — re-pin versions or fixtures
3. `<command>` — restamp generated stamps or indexes

Write `None recorded.` when there are none. This repo: `None recorded.`

## 5. Project References

- **Repo rules & invariants:** `CLAUDE.md`
- **Public CLI & quickstart:** `README.md`
- **Orchestration & review:** `skills/orchestrate/SKILL.md`, `skills/triage/SKILL.md`, `skills/review/SKILL.md`
- **Provider auth & wire details:** `references/providers.md`, `docs/archive/executors.md`
