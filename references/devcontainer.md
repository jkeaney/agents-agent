# Dev container recipe

## Layout

Each project lives in a host folder `<project>/{main,worktrees,notes}`; open `main` in the container. The container mounts the parent `<project>` folder at `/workspaces/<project>`. `postCreateCommand` installs aa with `pipx install git+https://github.com/jkeaney/agents-agent.git@v2.2.2`, so no host clone of agents-agent is needed.

## One-time host setup

Make sure Docker is running. Nothing else: aa is installed inside the container.

## Per project

1. Copy `templates/devcontainer.json` to `.devcontainer/devcontainer.json` in the project.
2. Replace every `PROJECT` with the project name.
3. Rebuild the container.

## Logins once per volume

Log in to each provider CLI once (`claude`, `codex login --device-auth`, `qwen`, `agy login --no-browser`). Volumes `claude-config`, `codex-config`, `qwen-config` and `gemini-config` are shared by every project container, so logins survive rebuilds.

## Plugin: verify isolated first

Register, install and list the plugin in an isolated configuration before touching the shared `claude-config` volume:

```sh
export CLAUDE_CONFIG_DIR="$(mktemp -d)"
claude plugin marketplace add jkeaney/agents-agent
claude plugin install agents-agent@agents-agent
claude plugin list
```

Use a new shell (or `unset CLAUDE_CONFIG_DIR`, then re-source the container's value `/home/vscode/.claude`) to return to the shared configuration. The template pins the release tag `v2.2.2`.

### Optional: shared setup

Only when the user intends the plugin to live in the shared `claude-config` volume, and after the isolated check passes, run the same commands in a shell where `CLAUDE_CONFIG_DIR` is the shared `/home/vscode/.claude`:

```sh
claude plugin marketplace add jkeaney/agents-agent
claude plugin install agents-agent@agents-agent
```

Do not uninstall anything from the shared configuration. Historical: earlier installs used `agent-pipeline@agent-pipeline`; leave any existing installation in place, since other projects sharing the volume may still use it.

Use GitHub, not a folder: the `claude-config` volume, and so the marketplace setting, is shared by every project container, and a folder such as `/opt/agent-pipeline` exists only where it is mounted. Elsewhere the plugin fails with `cache-miss`, and `aa doctor` reports the missing folder. Only a folder marketplace (`claude plugin marketplace add /opt/agent-pipeline`) follows the live checkout, which suits working on agents-agent itself in a setup where every container has that mount.

## Keys

Put provider keys (for example `KIMI_API_KEY=...`) in `$AP_CONFIG_HOME/keys.env`, mode 600, on the `ap-config` volume. Every project container on the same Docker host that mounts `ap-config` uses that file. The template loads it in new interactive shells. For a headless launcher, source the file with export enabled before starting AA. Never put keys in the repo or in `remoteEnv`.

```sh
chmod 600 "$AP_CONFIG_HOME/keys.env"
```

## After a rebuild

1. `aa --version` (installed by `pipx`).
2. `claude plugin list` shows agents-agent.
3. `echo $AP_STATE_HOME $AP_WORKTREE_ROOT` (both set).
4. `aa doctor --json`

## Updating aa

A rebuild reinstalls the pinned tag `v2.2.2`. Without a rebuild, run `pipx install --force git+https://github.com/jkeaney/agents-agent.git@v2.2.2` (`pipx upgrade` stays on the pinned tag; change the `@v2.2.2` pin in the template to move to a newer release).

## Codex sandbox

AA's container recipes set `danger-full-access` in `/etc/agents-agent/codex-sandbox` so headless launches use the container boundary even when they lack the terminal environment. This setting is for a dedicated container with scoped mounts. Docker can block the user namespaces that Codex's `workspace-write` mode needs. AA uses `workspace-write` by default on machines without the policy file, and `AP_CODEX_SANDBOX` takes precedence when set.

Rebuild with the new recipe or run the following once **inside** an existing dedicated AA container:

```sh
sudo install -d -m 0755 /etc/agents-agent
echo danger-full-access | sudo tee /etc/agents-agent/codex-sandbox >/dev/null
```

## Known limits

- AP-965: runs interrupted by a rebuild are recognised only through the stable `--hostname`; recovery is not complete.
- The repo's own `.devcontainer` is for developing agents-agent itself: it mounts `${localWorkspaceFolder}` read-only at `/opt/agent-pipeline` and runs `pip install -e .`, so `aa` there is the working tree. Project containers use the `pipx` install instead.
- AP-958 ran the checklist in ap's own container; the second-project-container check was skipped.
- `--cpus=3` and `--memory=3g` are ceilings, not reservations, so one project container cannot take the whole machine; raise them in `runArgs` if pipeline runs are too slow or run out of memory.
