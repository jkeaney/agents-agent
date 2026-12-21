# Install and update `aa` (Agents Agent)

`aa` has two parts. Each is installed and updated on its own.

| Part | What it is | Installed with |
|---|---|---|
| **The `aa` command** | The program that runs workers. | `pipx` (or `pip`) from the Git repository. |
| **The Claude Code plugin** | The skills and reviewer agent that tell Claude how to drive `aa`. | `claude plugin` from the same repository. |

Install both. They share one version number, and `aa doctor` warns when they differ.

Requirements: Python 3.11 or newer, `git`, macOS or Linux, and at least one provider CLI (see [providers](../references/providers.md)).

> **Status.** `v2.2.1` is the current release; the pinned `@v2.2.1` install works once the `v2.2.1` tag is pushed to `origin` (`v2.2.0` is the previous release and its tag is never moved). The PyPI name `agents-agent` is intended only and is not published: install from Git, not `pip install agents-agent`.
>
> **Breaking change.** The command is renamed from `ap` to `aa`, with no `ap` alias promised. Update every script, hook, doc and agent prompt that calls `ap`.

## Install

```sh
pipx install git+https://github.com/jkeaney/agents-agent.git@v2.2.1
claude plugin marketplace add jkeaney/agents-agent
claude plugin install agents-agent@agents-agent
```

Plugin and marketplace names are `agents-agent`; you can confirm them in `.claude-plugin/marketplace.json` at the tag you install.

Claude Code discovers newly installed or updated plugin skills only after you start a new Claude session (or reload plugins). Do this before expecting the skills to appear.

### Latest or pinned

- **Pinned (recommended):** `@v2.2.1` stays on a named release. A plain Git URL has no "newest tag" shortcut, so you name the tag.
- **Latest:** drop the `@v2.2.1` suffix to follow the default branch (`main`). It may be ahead of the last tag.
- **Updating the latest:** pip does not reinstall a Git package whose version number is unchanged. Use `pipx install --force git+https://github.com/jkeaney/agents-agent.git`, or with plain pip `pip install --force-reinstall --no-deps "git+https://github.com/jkeaney/agents-agent.git"`.
- **The plugin** only updates when `.claude-plugin/plugin.json` carries a new version. `aa doctor` reports skills that changed without a version bump.

Then, in each project you want to drive with `aa`:

```sh
aa --version        # 2.2.1
aa init             # writes a minimal .agent-pipeline.toml
aa doctor           # checks the repo and your provider logins
```

If `aa doctor --json` reports `needs_onboarding: true`, ask Claude to run the `onboard` skill. It asks a few questions and fills in the test gate and the protected paths.

## Migrating from `ap`

Migration is non-destructive: install `aa` alongside the old install and leave the old one alone. This guide never tells you to uninstall or delete the legacy `ap` command, the `agent-pipeline` package, the `agent-pipeline@agent-pipeline` plugin, its marketplace, or any config or state.

Names to tell apart (check `pipx list`; it prints the installed distribution and its commands):

| | Old | New |
|---|---|---|
| Command | `ap` | `aa` |
| pipx package (Git install) | `agent-pipeline` | `agents-agent` |
| Plugin | `agent-pipeline@agent-pipeline` | `agents-agent@agents-agent` |

1. **Keep your project files.** `.agent-pipeline.toml`, `AP_*` environment variables (for example `AP_STATE_HOME`, `AP_WORKTREE_ROOT`), the run ledger and the state directories are unchanged on purpose, so no config edit is needed.
2. **Verify in isolation first.** Point `CLAUDE_CONFIG_DIR` at an empty scratch directory so your real Claude config is not touched, then register the new plugin there:
   ```sh
   export CLAUDE_CONFIG_DIR="$(mktemp -d)"
   claude plugin marketplace add jkeaney/agents-agent
   claude plugin install agents-agent@agents-agent
   claude plugin list
   ```
   Close that shell (or `unset CLAUDE_CONFIG_DIR`) afterwards. The scratch directory has its own logins, so provider CLIs may need a login there.
3. **Install `aa` alongside.** Run the pinned install above. The `ap` command stays in place and keeps reading the same config and state. Do not run `ap` and `aa` workers against the same project at the same time.
4. **Add the new plugin in your real config** with the same two `claude plugin` commands. The old plugin and marketplace stay registered; use only one of the two plugins in a given project at a time.
5. **Switch callers.** Replace `ap` with `aa` in scripts, `AGENTS.md` driver entries (re-run `aa init --agents`, which updates its marked block in place), CI and prompts.
6. **Start a new session.** Claude Code discovers newly installed or updated plugin skills only in a new Claude session (or after reloading plugins).
7. **Verify.** `aa --version`, `aa doctor` and `claude plugin list`. Doctor flags a plugin older than the command.

**Both plugins installed.** On a shared Claude config volume the legacy `agent-pipeline` skills and the `agents-agent` skills can both be present. Qualify skill invocations as `agents-agent:<skill>` (for example `agents-agent:orchestrate`) so you get the new ones. `aa doctor` warns when both plugins are active.

Nothing further is required. Keep the old install for as long as you want; it is harmless while unused, and removing it is your own decision outside this guide. To go back, see Roll back below.

## Update

If you installed the command with `pipx`:

```sh
pipx install --force git+https://github.com/jkeaney/agents-agent.git@v2.2.1
```

(Use the newer tag when one exists.) If the command comes from an editable checkout, update the checkout instead: `git pull`, or `git checkout vX.Y.Z`.

Then update the plugin:

```sh
claude plugin marketplace update agents-agent
claude plugin update agents-agent@agents-agent
```

Restart Claude Code afterwards, then run `aa --version` and `aa doctor` in a project. An update only shows up when the version number changes. A release must bump `agent_pipeline/__init__.py` and `.claude-plugin/plugin.json` together.

## Roll back

Pin the command to the previous release and register the plugin from a checkout of that tag:

```sh
pipx install --force git+https://github.com/jkeaney/agents-agent.git@vX.Y.Z   # a tag that exists
git clone --branch vX.Y.Z https://github.com/jkeaney/agents-agent.git ~/aa-prev
claude plugin marketplace add ~/aa-prev
```

Then install the plugin under the marketplace `name` in `~/aa-prev/.claude-plugin/marketplace.json`, restart Claude Code, and check `aa --version` and `claude plugin list`. To return to the pre-rename `ap` 1.x, install an `ap` tag from the old repository the same way. A rollback never touches a project's `.agent-pipeline.toml`, backlog or run history.

## Dev containers

A project container built from [the container template](../templates/devcontainer.json) installs the command itself with `pipx install git+https://github.com/jkeaney/agents-agent.git@v2.2.1` once that tag exists (see [the container recipe](../references/devcontainer.md)). No host clone is needed. The template caps each container at `--cpus=3` and `--memory=3g`.

- **The command** is reinstalled on each rebuild. Without a rebuild, run `pipx install --force git+https://github.com/jkeaney/agents-agent.git@v2.2.1` in the container.
- **The plugin** is registered once per Claude config volume, and every container sharing that volume sees it. Register the marketplace from GitHub (`claude plugin marketplace add jkeaney/agents-agent`), not from a folder that only exists in some containers. Migrating the plugin on a shared volume changes it for every container on that volume, so do it deliberately.
- **The repository's own container** (`.devcontainer/`) mounts the workspace and runs `pip install -e .`, so its command is the working tree.

## Making a release (maintainers)

Every push is a release and bumps the version. The full steps are in [the release process](release-process.md).
