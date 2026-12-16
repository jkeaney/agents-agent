# Parking File

All prior pre-rebuild parking entries were resolved or retired with the thin `ap` rebuild.

## Active Items

- Roles: per-class worker pools and ranking reviewers by catch rate. No evidence either is needed yet. Filed 2026-12-15.
- Roles: ap reading the reviewer's `APPROVE` or `REJECT` line into the ledger. Kept out so no review engine returns to Python. Filed 2026-12-15.
- Dev container: `git worktree` relative paths so one worktree resolves on host and in the container. Needs git 2.48 on both sides. Filed 2026-12-15.
- Dev container: AP-986 removed the host checkout requirement. Consider a version-pinned install for reproducible rebuilds. Filed 2026-12-15.
- Kimi budget (2026-12-15): the owner reports the Kimi Code budget is exhausted, while `ap status --quota` showed `claude-kimi open (92%)`, weekly unmetered. ap's Kimi meter did not reflect the provider-side limit; check `[quota.claude-kimi]` limits and the Kimi reader against the console before relying on it. Until reset, no run is pinned to `claude-kimi`.


- Shared-state hostname assumptions (audit F-6) remain a separate follow-up; multi-host behavior is not established by the synthetic tests.
