---
id: AP-981
title: "Make OrchestratorLock host-aware so foreign locks are not reclaimed by local PID checks"
name: "Make orchestrator lock host-aware"
status: done
class: standard
depends: []
files: [agent_pipeline/state.py, tests/test_stale_runs.py]
verify: "python3 -m unittest tests.test_stale_runs tests.test_safety_guards"
slot: none
priority: P1
type: fix
scope: 1.8.4-locking
source: "AP-960 audit residual risk & v1.8.3 review (2026-12-16)"
---

## Goal

Prevent `OrchestratorLock` from blindly reclaiming a lock held by another machine or container sharing `$AP_STATE_HOME`. Today `state.py:179` writes the hostname on line 2 of `orchestrator.lock`, but `_lock_is_live` (`state.py:158-161`) ignores it and runs local `pid_alive(pid)` only.

## Acceptance

1. `agent_pipeline/state.py` parses both `pid` (line 1) and optional `host` (line 2) from `orchestrator.lock`.
2. When a lock file records a `host` that differs from `os.uname().nodename`:
   - `_lock_is_live` does NOT call local `pid_alive(pid)` to judge liveness;
   - it treats the foreign lock as live while its mtime is within a bounded foreign-lock stale window (default 300s, overridable via `AP_FOREIGN_LOCK_STALE_S` for tests), and stale once older than that window;
   - `LockHeld` includes the foreign host name in its message when held by another host.
3. When a lock file has no `host` line (legacy format) or matches the local hostname, behavior is unchanged (`pid_alive(pid)`).
4. `OrchestratorLock.__exit__` only unlinks the lock when both PID and host (if present) match the current process.
5. Regression tests in `tests/test_stale_runs.py` (red first) verify:
   - a fresh foreign lock whose PID does not exist locally is NOT reclaimed and raises `LockHeld` naming the foreign host;
   - a foreign lock older than `AP_FOREIGN_LOCK_STALE_S` IS reclaimed cleanly;
   - a local lock with a dead PID is still reclaimed immediately.
6. `python3 -m unittest tests.test_stale_runs tests.test_safety_guards` and `python3 tools/run_tests.py --budget 120` pass; `git diff --stat` lists only the files in `files:`.

## Non-goals

- No change to `is_foreign` on `RunRecord`, foreign-run signalling rules, or CLI flags.

## Context

- `agent_pipeline/state.py:147-218` (`LockHeld`, `_read_lock_pid`, `_lock_is_live`, `OrchestratorLock`).
- Noted in `docs/retros/ap18-review.md:112`.
- Overlap: no other 1.8.4 item touches `agent_pipeline/state.py` or `tests/test_stale_runs.py`.
