---
id: AP-1034
title: "Catalogue model family, family-safe reviewer exclusion, and family-aware independent and review_gaps"
name: "Keep reviews independent by model family"
status: ready
class: heavy
depends: [AP-1033, AP-1038]
files: [agent_pipeline/selection/catalogue.py, agent_pipeline/selection/roles.py, agent_pipeline/commands/build.py, agent_pipeline/status.py, agent_pipeline/models.toml, tests/test_model_family.py, agent_pipeline/commands/models.py, tests/test_roles.py, tests/test_review_runs.py, tests/test_cli_and_doctor.py]
verify: "python3 -m unittest tests.test_model_family tests.test_roles tests.test_review_runs"
slot: none
priority: P1
type: fix
scope: 2.2-review
source: "2.1.1 soak AA-FB-7 (same-family reviewer pairs across accounts), 2026-12-18; ruling R-2"
---

## Goal

agy sells Claude Opus and Sonnet through its own third-party pool. Under 2.1.1, a direct-Claude reviewer of an agy-Claude build counts as independent because only the account differs. Independence must mean a different account **and** a different model family. A separate quota pool is never proof of independent review.

## Acceptance

1. **Family field:** `Model` gains `family: str`. The catalogue accepts an optional `family` (matching `[a-z0-9-]+`). When it is absent, the family is inferred from `model_id` by this prefix table:
   - `claude-` → `anthropic`
   - `gpt-` and `o<digit>` → `openai`
   - `gemini-` → `google`
   - `qwen` → `alibaba`
   - `kimi` → `moonshot`
   - otherwise the executor name, except that a `claude` executor with a profile falls back to the profile's account.
   Every shipped `models.toml` row resolves to a family, and a test asserts each one. Profile models (`kimi-for-coding`) resolve to `moonshot`.
2. **Family-safe exclusion:** `roles.reviewer_exclusions(cfg, catalogue, builder_account, builder_family)` excludes models outside the reviewer pool, on the builder's account, **or** of the builder's family. `aa run --role reviewer` and `aa models recommend --role reviewer --of` pass the builder's family. When nothing qualifies, the existing exit-2 path names both: `no reviewer from a provider other than <account> and a family other than <family>`.
3. **Independent flag:** `RunRecord.independent` is `account != builder_account and family != builder_family`. A pinned same-family reviewer on another account is recorded `independent: false`. Tests cover an agy-Claude builder with a claude/opus reviewer (`false`) and a qwen4-max reviewer (`true`).
4. **Review gaps:** `status.roles_section` computes `review_gaps` by family: a worker family is a gap when no reviewer has a different account and a different family. A test covers workers {claude, agy-claude} with reviewers {claude} (gap) versus reviewers {qwen} (no gap).
5. Red-first tests in `tests/test_model_family.py` cover items 1 to 4. The full gate passes. Mandatory cross-family review: the reviewer must not share the builder's family.

## Non-goals

- Does not add the agy third-party catalogue rows (`AP-1035`).
- Does not change `.agent-pipeline.toml` (`family` is a catalogue field, overridable in the user `models.toml`).
- Does not rank reviewers by catch rate (parked).

## Context

- `agent_pipeline/selection/catalogue.py:20-45` (`_OPTIONAL`, `Model`: no family), `:160-185` (field parsing).
- `agent_pipeline/selection/roles.py:44-47` (`reviewer_exclusions` checks only the account).
- `agent_pipeline/commands/build.py:193-200,252` (`independent = account != builder_account`).
- `agent_pipeline/commands/models.py:58-65` (recommend reviewer path).
- `agent_pipeline/status.py:108-117` (`roles_section` gaps by account).
- `references/prompt-standard.md:38-39` (cross-family review is mandatory for Deep Technical work).
