---
id: AP-987
title: "Verify Codex live, resolve provider NEEDS_SOURCE markers, and document provider maturity"
name: "Verify providers and document maturity"
status: done
depends: [AP-983]
class: standard
files: [README.md, references/providers.md, agent_pipeline/usage/kimi.py, tests/test_usage_kimi.py]
verify: "python3 -m unittest tests.test_usage_kimi"
slot: none
priority: P2
type: fix
scope: 1.9-providers
source: "v1.8.3 public-readiness review & AP-960/AP-961 open items (2026-12-16)"
---

## Goal

Make `ap`'s provider documentation completely honest and verified for public users: exercise at least one live Codex worker run, resolve the `NEEDS_SOURCE` markers in `references/providers.md`, reconcile or document the Kimi usage meter discrepancy, and clearly label provider maturity tiers.

## Acceptance

1. At least one live Codex worker run (`ap run --model codex/...` in a disposable repo or container) completes and its result is recorded in the work log / PR notes (orchestrator runs the live smoke and hands evidence to the worker).
2. `references/providers.md` has zero `NEEDS_SOURCE` markers remaining (lines 48–52 replaced with verified commands or explicit "interactive terminal login required" notes).
3. `README.md` and `references/providers.md` clearly distinguish verified providers (`claude`, `agy`, `codex`) from experimental/unverified ones (`qwen` without a read-only login check; `claude-kimi` if still unverified or meter-unreconciled).
4. If the owner provides a funded Kimi key before dispatch, `agent_pipeline/usage/kimi.py` is checked against the live `/v1/usages` payload and fixed with a unit test in `tests/test_usage_kimi.py`; otherwise the Kimi meter limitation is documented explicitly in `references/providers.md` and `agent_pipeline/usage/kimi.py` is left untouched.
5. `python3 -m unittest tests.test_usage_kimi` and `python3 tools/run_tests.py --budget 120` pass; `git diff --stat` lists only the files in `files:`.

## Non-goals

- No new providers added.
- Do not fabricate live provider CLI outputs; follow `docs/ap-profile.md` Unknowns / Provider Drift lane rules.

## Context

- `references/providers.md:46-54` has `NEEDS_SOURCE` markers for Claude, Codex, and Qwen headless login.
- `docs/retros/ap18-integration.md:140-149` records 1.8 provider verification status.
- `backlog/PARKING.md:13` records the Kimi meter discrepancy (`92% open` vs exhausted console budget).
- Overlap: `README.md` with `AP-986` and `AP-988`.
