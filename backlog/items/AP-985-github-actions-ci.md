---
id: AP-985
title: "Add GitHub Actions CI workflow running tests and release_check on PRs and pushes"
name: "Add GitHub Actions CI workflow"
status: done
depends: [AP-983]
class: light
files: [.github/workflows/ci.yml]
verify: "python3 tools/run_tests.py --budget 120"
slot: none
priority: P2
type: chore
scope: 1.9-ci
source: "v1.8.3 public-readiness review (2026-12-16)"
---

## Goal

Give contributors and maintainers automated verification on every push and pull request by adding a minimal, dependency-free GitHub Actions CI workflow running the test suite across Python 3.11 and 3.12 and running `tools/release_check.py`.

## Acceptance

1. `.github/workflows/ci.yml` runs on `push` (to `main` and `v*` tags) and `pull_request` (targeting `main`).
2. The workflow uses `actions/checkout@v4` and `actions/setup-python@v5` with a matrix of Python `3.11` and `3.12` on `ubuntu-latest`.
3. The test job configures git identity (`user.name`, `user.email`) and runs `python3 tools/run_tests.py --budget 180`.
4. A release-check step runs `python3 tools/release_check.py` (passing on clean tagged/release commits; or verifying version/CHANGELOG/README consistency).
5. The YAML is valid (parseable without syntax errors) and contains no secrets or hardcoded personal paths.
6. `python3 tools/run_tests.py --budget 120` passes; `git diff --stat` lists only `.github/workflows/ci.yml`.

## Non-goals

- No automatic PyPI publish job (publishing stays manual/owner-approved until after 1.9.0).
- No live provider CLI calls in CI (offline unit tests only).

## Context

- Test runner: `tools/run_tests.py`; release checker: `tools/release_check.py`.
- Note: `AP-978` must land first so GitHub Actions' `GIT_CONFIG_COUNT` environment does not break worker git tests.
- Overlap: no other item touches `.github/workflows/ci.yml`.
