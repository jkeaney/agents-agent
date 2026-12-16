# Release process

Every push to `origin` is a release. Installs (`pip`, `pipx`) and the Claude plugin only see a change when the version string changes, so a push without a bump ships something nobody can pick up. This was learned the hard way after 1.8.0: two pushes went out still saying 1.8.0.

Who does what: Claude or a maintainer prepares the release on `main`. The owner approves the push and the tag. Nothing here is automatic, and no step needs a registry or a CI service.

## Choosing the number

- **Patch** (1.8.1 to 1.8.2): docs, doctor messages, fixes, anything that changes no behaviour a project relies on.
- **Minor** (1.8 to 1.9): a new flag, verb, config key or role.
- **Major**: a break in config, records or the command surface. The `ap` to `aa` rename is major (proposed candidate `v2.0.0`; no such tag is implied to exist). It keeps `.agent-pipeline.toml`, the state directory and `AP_*` variables readable, and the release notes must say that the command rename breaks callers of `ap`.
- A published tag is never moved or reused. If one is wrong, bump again; any tag action needs the owner's approval first.

## First `aa` release (proposed v2.0.0)

Treat `v2.0.0` as a candidate. The pinned install in [install and update](install-and-update.md) becomes installable only once the owner has approved and the `v2.0.0` tag exists on `origin`. Committing the release or pushing a branch does not make it installable; only the pushed tag does. Until then the pinned install points at a tag that does not exist. The PyPI name `agents-agent` is intended only; no step here publishes to PyPI. In the release notes, include the migration steps from `ap` and state that nothing deletes an existing shared `ap` install or plugin.

## Steps

1. **Start clean.** On `main` with `git status --short` empty and the work you want to ship already committed.
2. **Bump the version in four places.** Use the same string everywhere.
   - `agent_pipeline/__init__.py` (`__version__`; `pyproject.toml` reads it)
   - `.claude-plugin/plugin.json` (`version`)
   - `CHANGELOG.md`: a new `## [X.Y.Z]` section at the top, in plain words, with anything not measured or not exercised stated as such
   - `README.md`: the `## Version X.Y.Z` heading
3. **Run the gate twice.** `python3 tools/run_tests.py --budget 120` must print `OK` both times. A `FLAKY` line means a unit failed once and passed on a rerun: note it in your report, do not ignore it. `skills/orchestrate/SKILL.md` must stay at 380 words or fewer.
4. **Run the release check.** `python3 tools/release_check.py --remote` is read-only. It fails when the plugin and `__init__` versions differ, the CHANGELOG or README lack the version, the tree is dirty, or a tag for this version already exists on another commit. Fix what it names, then commit it all as one commit, "Release X.Y.Z: ...".
5. **Ask the owner to approve the push and the tag.** Say what is published and where, and that the tag is what makes the pinned install work. Do not push without that answer, and never push on a standing assumption.
6. **Tag and push, only with that approval.** If the owner approved it, tag the release commit (`git tag vX.Y.Z`) and push the branch and tag as approved (`git push origin main vX.Y.Z`). Pushing the branch alone leaves the pinned install broken; the tag is what pins it. Check with `git ls-remote origin main vX.Y.Z`: both lines must show the release commit.
7. **Update the plugin where you work.**
   ```sh
   claude plugin marketplace update agents-agent
   claude plugin update agents-agent@agents-agent
   ```
   Expect "updated from A to X.Y.Z". Restart Claude Code. Then `claude plugin list` shows X.Y.Z enabled and `aa doctor --quick --json` has no plugin finding.
8. **Check a fresh install from GitHub** in a scratch directory, so nothing real changes: `pip install --prefix <scratch> "git+https://github.com/jkeaney/agents-agent.git@vX.Y.Z"`, then run that prefix's `aa --version`.
9. **Update the other projects.** Each project container updates its command (see [install and update](install-and-update.md): `pip install --force-reinstall --no-deps` into its venv, `pipx install --force`, or `git pull` on a mounted checkout). The plugin lives in the shared Claude config volume, so step 7 covers every container on that volume once the marketplace is the GitHub one. In each project run `aa --version` and `aa doctor`, and read the whole output.
10. **Record the result.** If anything in steps 7 to 9 failed or surprised you, fix the docs or doctor in the next release; do not edit a published one.

## What `aa doctor` tells a project after a release

- "Installed Claude plugin skills (A) differ from ap CLI (B)": the plugin is older than the command. Run step 7.
- "plugin files have changed since it was cached": skills or references changed without a version bump. Bump and release.
- "marketplace points at ... which does not exist here": the container sees a folder marketplace that is not mounted. Re-register from GitHub (see [install and update](install-and-update.md)).
- Warnings about the state home or worktree root being on the container filesystem: the project's `devcontainer.json` lacks the `ap-state` and `ap-config` volumes; copy them from `templates/devcontainer.json` and rebuild.

## Roll back

Follow "Roll back" in [install and update](install-and-update.md). Pin the command to the previous tag and re-add the marketplace from a checkout of that tag. A rollback never edits a project's config, backlog or ledger.

## Optional: wheel and checksum

For a release you want to hand to someone offline, build a wheel from a clean clone and write a SHA-256 outside the repo. Rebuild it from the release commit, not from a candidate.
