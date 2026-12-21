# Changelog

## [2.2.3]

- The AA dev container now opens `clean-root` as its workspace folder, so rebuilding it from the checkout gives the `aa` command. The container template is unchanged. Not exercised: a container rebuild from `clean-root`.

## [2.2.2]

- **New Claude models:** `claude-opus-5-6` and `claude-sonnet-5-6` are now recognised as the full names behind the `opus` and `sonnet` aliases (`reported_as`), so driver and reviewer transcripts that report them are priced and attributed to the alias. No new routing rows: the aliases already follow the current release.
- **New Gemini model:** `gemini-helium` (agy, low to xhigh, default high) is catalogued but switched off (`enabled = false`; enable it in `[models]` to try it). It has no list price, context window or measured runs, and enabled it displaced measured models in routing. Switch it on once a run has measured it.
- `aa models check` now reports no drift for Claude, Codex and agy. Qwen and Kimi could not be asked (no listing, no key). agy does not yet list Claude 5.6, so the `agy-claude-*` rows stay on 5.5.
- **Dev container tools stay current:** `postCreateCommand` installs `@anthropic-ai/claude-code`, `@openai/codex` and `@qwen-code/qwen-code` at `@latest` on every create or rebuild, so the cached Claude Code feature layer no longer pins an old CLI. The agy installer already fetches the latest. The container template carries the same change.
- Not exercised: a rebuild of the container itself; a live run on `claude-opus-5-6` or `claude-sonnet-5-6`.

## [2.2.1]

- The AA dev container stores its Codex sandbox policy inside the container. Headless launchers pick up that policy even when they omit `AP_CODEX_SANDBOX`. The environment override still takes precedence.
- When a Claude profile key is missing, `aa wait` names the environment variable to set. The Kimi setup guide covers account credentials, regional endpoints and a worker smoke test.
- Kimi Code defaults to K2.8 Preview at low effort. Flagship, high-speed and retiring Kimi models require an explicit opt-in or pin. All six entries carry the Moonshot family, the shared code quota pool and their advertised capabilities. AA refuses profile-disallowed model IDs before dispatch so a pin cannot silently run the profile default.
- The Kimi usage reader sends AA's user agent, which the global endpoint accepted. The Kimi Code console remains the reference for the allowance.
- Verified live Codex and Kimi worker snapshots in the dev container. Codex ran without `AP_CODEX_SANDBOX` in its launch environment. Kimi completed both an explicit K3.1 Pro run and an automatically routed K2.8 Preview run at low effort.

## [2.2.0]

Feature release: the driver sees a live quota meter with per-pool availability, every retry and driver-account pick explains itself, `aa wait` leads with the worker's own result and says which run events were refused and why, review independence is judged by model family, agy's separate third-party Claude allowance is routable, and Codex driver tokens are booked per turn. This is a local candidate; it has not been tagged, pushed or published.

- **Fresh driver meter, sample age and per-pool states (`AP-1033`):** every `aa status` form (plain, `--json`, `--quota`, `--driver`) refreshes the orchestrator account's meter when its newest reading is older than 600 s, so a driver no longer plans against a sample hours old: the 2.1.1 soak (AA-FB-6) recorded `used_fraction 0.04` against a live meter of 57%, later 91%. No other account is probed. Each window in `quota.<account>.windows` gains `sampled_at`, `age_s` and `source`, plus `stale: true` once `age_s` passes `DRIVER_STALE_S` (900 s); an account gains `stale: true` when any of its live readings is stale, and the compact text reads `codex:open(96%, sampled 2h10m ago)`. With `AP_CODEX_USAGE_PROBE=off` nothing is probed and the stale reading comes back marked `stale`. An account whose windows carry pool suffixes (`5h:gemini`, `weekly:3p`) also gains `pools`, mapping each pool to its own `status` and `headroom`, rendered as `agy:paused[3p:open(100%)]` for the pools that differ from the account, so an open third-party pool is no longer hidden behind an account-wide `paused`. The account-wide `status` and `headroom` still cover every window, as before. The states follow the existing thresholds unchanged — `near` from 0.85 and `paused` only at a reading of 1.0 — so a Gemini window at 0.986–0.99 reports `near`, not `paused`, and stays routable.
- **Wait attention, rejection reasons and evidence count (`AP-1036`):** the finished `aa wait` payload puts the semantic result before the transport result: `worker_status` and a new sorted `attention` list now come ahead of `status`. `attention` codes are `worker_<status>` for any `worker_status` other than `done`, `no_status_line`, `events_rejected`, `out_of_scope`, `snapshot_failed`, and `no_evidence` (a `done`/`partial` run that accepted no `evidence` event); it is `[]` when nothing applies. `evidence_events` counts accepted `evidence` events, in both the finished and timeout payloads. Whenever `events_rejected` is non-zero, both payload forms add `events_rejected_reasons` (a `{code: count}` map covering every refusal) and `events_rejected_lines` (up to 20 `[line, code]` pairs); `events_rejected` stays an int. A refused run-event line now reports one of 22 reason codes (`bad_json`, `unknown_key`, `summary_too_long`, `command_multiline`, `path_never_send`, `over_count`, `file_truncated`, `unreadable`, …) with its 1-based line number instead of vanishing, and no reason carries worker-supplied text, keys or paths — a `never_send` refusal names only the code. Run records persist `events_rejected_reasons` (the first 20 refusals) and `events_rejected_counts` (the counts over all of them); records written before 2.2 still load, defaulting to empty. No event is now accepted that was rejected before, or the reverse.
- **Retry and driver-account route reasons (`AP-1038`):** when `aa run` resolves a prior rework, its payload gains `prior` (`run_id`, `model` as `executor/model_id`, `basis`, `cause` or `null`), and `route_reason` explains the pick: `excluded prior <model> after model rework; ` for a model cause; `kept prior pin <model> after <cause> rework` when a non-model cause follows a `manual` or `inherited` pin (OD-1 A) — the run reuses the prior model and effort, so the driver no longer has to re-pass `--model`, though an explicit `--effort` still wins; `prior pin <model> released by --model auto; ` when `--model auto` is asked for; and `prior <model> was routed; ` for a routed prior. When the chosen model's account is `[roles] orchestrator`, `recommend` appends `; shares the orchestrator's quota (<used>% used, reserve at <reserve_at>%, sampled <age> ago)` to its reason and marks the candidate `orchestrator_account: true`, visible in `aa models recommend --json` and `aa run`. `aa doctor` adds one `info` finding when the driver's account is also in the worker pool. The reserve still applies only from `reserve_at`; no configuration key is added.
- **Family-safe review (`AP-1034`):** every catalogue model resolves to a vendor `family` — from an optional `family` key, otherwise inferred from the `model_id` prefix (`claude-` → `anthropic`, `gpt-`/`o<digit>` → `openai`, `gemini-` → `google`, `qwen` → `alibaba`, `kimi` → `moonshot`), otherwise the executor, with a `claude-` profile executor (such as `claude-kimi`) falling back to that profile's account. `aa run --role reviewer` and `aa models recommend --role reviewer --of` now skip models outside the reviewers pool, on the builder's account, **or** of the builder's family, and the refusal names both: `no reviewer from a provider other than <account> and a family other than <family>`. A separate quota pool is never proof of independent review.
- **agy third-party Claude routes, shipped enabled (`AP-1035`):** `aa models list` offers `agy-claude-opus` (`claude-opus-5-5-high`) and `agy-claude-sonnet` (`claude-sonnet-5-5-high`) on account `agy`, pool `3p`, family `anthropic`, efforts `low`/`medium`/`high` through the id suffix, `cost = "plan"`. Discovery no longer hides `claude-*` from an agy listing, so `aa models check` reports them as new until they are catalogued and `aa models refresh` writes no duplicates. **Per owner decision OD-2 B these routes are enabled by default** — a project opts out with `[models] disabled = ["agy-claude-opus", "agy-claude-sonnet"]`. With `5h:gemini` at 1.0 and `5h:3p` empty, `recommend` marks the Gemini models `quota paused` and keeps the agy-Claude rows eligible, and the reverse holds with `3p` full (only a 1.0 reading blocks a pool; see the thresholds under `AP-1033`). `aa models list` (text and `--json`) gains `pool` (the `usage_groups` joined, else the account) and `family` per model, so an agy Claude route never reads as a direct Claude one.
- **Codex per-turn attribution and driver context (`AP-1037`):** `aa stats` books Codex orchestrator tokens to the turn whose tool calls produced them instead of collapsing the session into one synthetic `other` turn. Any remainder between the cumulative total and the summed deltas is an explicit `unattributed` activity (`turns: 0`), and the activity totals plus `unattributed` equal `roles.orchestrator.total` exactly; the text prints `unattributed=<n>` only when it is non-zero, and the five existing bucket keys are unchanged. A Codex `shell` call whose command is an argv list such as `["bash", "-lc", X]` is classified from X (a plain list is joined with `shlex.join`). When every simple command in a bash call is a small readable script (`bash`/`sh`/`source`/`.`/`./`, a regular file ≤ 64 KiB), its text is scanned once with the existing classifiers, no recursion; a missing or oversized file adds to `wrapped_unreadable` rather than being guessed. `aa status --driver` gains `model`, `effort`, `context_used` and `context_window` in its `session` (each `null` when the transcript has no value) and prints `model=<m>@<effort> ctx=<used>/<window>`.
- **Drivers taught the 2.2 signals (`AP-1039`):** the orchestrate skill reads `worker_status` and `attention` before `status` (transport only), states the pin-inheritance and `--model auto` rules, and tells the driver to stop or rotate on the live driver meter and never on a reading marked `stale` (still ≤ 380 words). The prompt standard documents `attention` and `evidence_events`, adds a rejected-then-fixed event example naming `summary_too_long`, `command_multiline` and `unknown_key`, and states OD-1 A once. `references/providers.md` gains an "Accounts, pools and families" section (account is billing, pool is a sub-window, family is the vendor; independence needs both a different account and a different family; the agy effort-suffix rule; how to read `pools`). `skills/review/SKILL.md` requires a different account and family unless `independent: false`. `templates/pipeline.toml` replaces the misleading reserve comment and adds a commented exclusive-driver example. The README shows `worker_status`/`attention` first and mentions sample age, `stale` and `pools`.
- **Pins moved (`AP-1040`):** the README, install guide, container template and container guide pin `@v2.2.0`; `v2.1.1` is the previous tag and is never moved.
- **JSON keys added, all additive:** `aa status` — `quota.<account>.stale`, `quota.<account>.pools` (each `{status, headroom}`), and per-window `sampled_at`, `age_s`, `source`, `stale` inside `quota.<account>.windows`; `driver.session` — `model`, `effort`, `context_used`, `context_window`. `aa wait` — `attention`, `evidence_events`, `events_rejected_reasons`, `events_rejected_lines`. `aa run` — `prior` (`run_id`, `model`, `basis`, `cause`). `aa models recommend` — candidate `orchestrator_account`. `aa models list` — `pool`, `family`. `aa stats` — activity `unattributed`, top-level `wrapped_unreadable`. Run records — `events_rejected_reasons`, `events_rejected_counts`.
- **No existing key changed meaning, with two exceptions stated plainly.** First, the finished `aa wait` payload's key **order** changed and now begins `run_id`, `item_id`, `worker_status`, `attention`, `status`; `worker_status` existed at 2.1 but was emitted near the end, and `status` no longer leads, so anything that relied on position rather than name must be rechecked. Second, `independent` is now stricter: a run is `independent` only when the reviewer's account **and** family both differ from the builder's, so a same-family reviewer on another account that recorded `independent: true` at 2.1 records `false` now. Related, and the same rule: `roles.review_gaps` keeps its name and format but is computed by family, so a worker account can newly appear in it when its only other-account reviewers share its family. New values on existing keys are limited to `basis = "inherited"` and the added `route_reason` and recommend-reason suffix texts.
- **Checked:** the item verify (`python3 -m unittest tests.test_release_check tests.test_install_entry`) is green at 36 tests; `python3 tools/run_tests.py --budget 120` prints `OK` twice consecutively (749 tests, 46 units, no `FLAKY` unit) and once more under `PATH=/usr/bin:/bin` (`OK`, 745 tests, the isolated-install units skipping without `pip`); `bin/aa --version` prints `2.2.0` (asserted by the install-entry tests). `python3 tools/release_check.py --remote` on this candidate names only `working tree is not clean`, because the five release files are uncommitted by design; the same content committed in a throwaway copy prints `release check: ok`, so the version, CHANGELOG, README and tag surfaces agree, and `origin` has no `v2.2.0` tag. Every JSON key listed above was read back from the code before being named, and the list was checked against `git diff v2.1.1..HEAD`.
- **Unmeasured / not exercised:** the agy `3p` **debit per run is not measured** — the rows carry a conservative `context_k` (200) marked unmeasured in `models.toml`, and the next soak is to collect the real `3p` share through the existing `window_share`. The Codex reader is verified against one sanitized rollout fixture plus synthetic cases: **fields beyond that fixture are unconfirmed**, and the argv-list shell shape (`["bash", "-lc", X]`) and the wrapped-script shapes are verified only synthetically through `record_tool`, not from a real rollout line. No live `agy-claude-*` worker run was dispatched for this release, no `qwen` run, and no funded `claude-kimi` meter reconciliation. Nothing is tagged or pushed without owner approval: git tag `v2.2.0`, push to `origin`, a GitHub Actions run on `2.2.0`, a fresh remote `@v2.2.0` install, the plugin update, and PyPI upload are all outstanding. PyPI is not published.

## [2.1.1]

Patch release: fixes a test assumption that failed on bare CI runners. No change to runs, routing, records, configuration or the command surface.

- **Bare-`PATH` CI fix (`AP-1031`):** `aa doctor` binary checks now go through `executors.program_installed` (clearing its cache per check), so `HermeticTestCase` suites pass on bare CI runners such as GitHub Actions `ubuntu-latest`, where no provider CLIs are installed. An unpatched bare-`PATH` regression test verifies real missing-CLI detection.
- **Pins moved:** the README, install guide, container template and container guide pin `@v2.1.1`. `v2.1.0` was tagged and pushed on GitHub, where its Actions run caught the bare-`PATH` test assumption; per the release process `v2.1.0` is never moved.
- **Checked:** the local unittest gate (normal `PATH` and bare `PATH=/usr/bin:/bin`), the isolated wheel/install test, and the version and surface checks pass on the local `2.1.1` candidate.
- **Not yet exercised (pending owner approval):** git tag `v2.1.1`, push to `origin`, a GitHub Actions run on `2.1.1`, a fresh remote `@v2.1.1` install, and PyPI upload. PyPI is not published.

## [2.1.0]

Feature release: safer dispatch, resource-aware queueing, structured worker reports, and empirical model routing. This is a local candidate; it has not been tagged, pushed or published.

- **`aa run` path preflight and overlap guard:** `--files`, `--new-file`, `--require-path` and optional `[project] require_scope` verify base-ref paths, `never_send` rules and active in-flight file overlap before a worktree is created or any tokens are spent.
- **Resource classes and slot queueing:** `[limits.resources]` sets named concurrency caps, used with `aa run --resource`. `[limits] max_parallel` is enforced, and the supervisor reports `"queued"` while it waits for a slot before spawning the provider. Queued runs spend no tokens, and timers start at launch.
- **`aa wait` status, reports and evidence:** `worker_status` (`done`, `blocked`, `stale_premise`, `partial`, `needs_source`), untruncated `report_path` and `--full-report`, `out_of_scope_paths`, an `"evidence"` category for `$AP_RUN_EVENTS` (`command` plus `summary`), `ceiling_used` / `ceiling_basis`, `window_share` and `cost_source`.
- **`aa record` holds, causes and gate provenance:** `--hold <reason>` (shown in a separate `held` view in `aa status`), finer `PACKAGE_CAUSES` (`stale_premise`, `package_verify`, `package_scope`) with `--subtag`, and `--gate-status` / `--gate-note`.
- **Empirical per-class model routing:** package and environment reworks no longer demote or auto-exclude a model. Unpriced models get purpose-tier reference rates ($20, $8 and $1 per 1M) and carry `unpriced` / `unmeasured` flags in `aa models list`. Provider balance (`busy_executors`) is a tie-break below `max_concurrent`, not an override of cost and reliability. `--role reviewer --of <run>` inherits the builder's task class.
- **`aa stats` activity and quota draw:** orchestrator turn tokens are split into disjoint categories (`shaping_repair`, `dispatch`, `wait_poll`, `gate_verify`, `other`), with per-run flat-plan `window_share`.
- **`aa doctor` and portable `aa init --agents`:** `--quick` does fast missing-binary checks; the full run shows an enabled/disabled provider table and warns about dual `agents-agent` + `agent-pipeline` plugins and session reload. `[project] profile` discovery covers `docs/aa-profile.md`, `docs/delivery-profile.md` and `docs/ap-profile.md`. `AGENTS.md` gets path-free, `AP_RUN_ID`-guarded worker-safe instructions.
- **Skills, references and Delivery Profile template:** critical-path and transitive-unblock wave triage, `shaped` kept separate from graph-ready, verifiable count checks in reviews, and empirical cost-of-wrong-answer model-selection guidance.
- **Checked:** the local unittest gate, the isolated wheel/install test, and the version and surface checks pass on the local candidate.
- **Not yet exercised (pending owner approval):** git tag `v2.1.0`, push to `origin`, a GitHub release or Actions run on `2.1.0`, a fresh remote `@v2.1.0` tag install, a live `qwen` run, a funded `claude-kimi` meter, and PyPI upload. PyPI is not published.

## [2.0.1]

Documentation patch after the first public release. No change to runs, routing, records, configuration or the command surface.

- **Release status corrected:** README, install guide, release process and container guide no longer describe `v2.0.0` and the public repository as unpublished or proposed.
- **Pins moved:** the README, install guide, container template and container guide pin `@v2.0.1`.
- **Not published:** PyPI. The name `agents-agent` stays intended only; install from Git.

## [2.0.0]

Breaking release: the command is renamed from `ap` to `aa`, and the package, plugin and marketplace are renamed to `agents-agent`. This is a local candidate; nothing has been published.

- **Breaking:** the `ap` command becomes `aa`. Callers of `ap` must switch to `aa`; the verbs and their behaviour are unchanged.
- **Renamed:** the Python package, Claude plugin and marketplace are now `agents-agent`.
- **Intentionally unchanged:** `.agent-pipeline.toml`, the `AP_*` environment variables, and the state and ledger formats. Existing projects, backlogs and records stay readable as they are.
- **Non-destructive migration:** nothing deletes an existing shared `ap` install or plugin. Install `aa` alongside it, check `aa doctor`, then retire the old install yourself when ready.
- **Pending owner publication:** the public URL `jkeaney/agents-agent` and the pinned tag `v2.0.0` do not exist yet. Docs and the devcontainer template that pin `@v2.0.0` will only work once the owner publishes that tag. No PyPI upload has been made.
- **Checked / not exercised:** the release check (local mode) and the unittest gate were run for this candidate; the remote check, tag, fresh GitHub install and plugin update were not exercised.

## [1.9.1]

Patch release with remote release check hardening, legacy marketplace detection and advice, and release hygiene. This entry records code and documentation changes; final launch audit and distribution steps remain outstanding.

- **Remote release check hardening:** the release check validates remote release state before proceeding.
- **Legacy marketplace detection and advice:** `ap doctor` recognizes legacy marketplace registrations and explains the recommended update.
- **Release hygiene:** version surfaces and release notes are aligned for this patch.

## [1.9.0]

Public-launch release: open-source metadata, CI, de-personalized docs, provider maturity tiers and an independent pre-public audit. No change to runs, routing or records.

- **Open-source metadata and security policy (`AP-984`):** added an MIT `LICENSE` and `SECURITY.md`. `SECURITY.md` documents the autonomous worker CLI flags, the isolation boundaries (git worktrees, `never_send` in `sparse` and `wall` modes, `scrub_env`, the dev container) and how to report a vulnerability through a private GitHub Security Advisory. `pyproject.toml` now carries complete `[project]` metadata and `jkeaney/agent-pipeline` URLs.
- **GitHub Actions CI (`AP-985`):** `.github/workflows/ci.yml` runs the offline unittest gate on Python 3.11 and 3.12 on `ubuntu-latest`, plus `tools/release_check.py`, on pushes to `main` and `v*` tags and on pull requests.
- **De-personalized docs, marketplace rename and `pipx` container recipe (`AP-986`):** the Claude plugin marketplace is renamed from `agent-pipeline-local` to `agent-pipeline`; `ap doctor` still recognises legacy 1.8 registries and marketplaces. `templates/devcontainer.json` no longer bind-mounts a host checkout: it runs `pipx install git+https://github.com/jkeaney/agent-pipeline.git`, so no host clone is needed, and adds `--memory=3g` alongside `--cpus=3`. All `OWNER/REPO` placeholders are replaced, and project-private references are removed from `references/prompt-standard.md`.
- **Live Codex verification and provider maturity tiers (`AP-987`):** a live Codex worker run was verified end to end in the dev container (`codex/gpt-6-luna`, `AP_CODEX_SANDBOX=danger-full-access`, 13.0s, 51,364 tokens). Every `NEEDS_SOURCE` marker in `references/providers.md` is replaced with CLI login and status commands checked against primary sources. Providers are labelled **Verified** (`claude`, `codex`, `agy`) or **Experimental** (`qwen`: interactive `/auth`, no read-only login check; `claude-kimi`: a `claude` profile with `KIMI_API_KEY`, with the `/v1/usages` meter limitation documented).
- **End-to-end README walkthrough and retro cleanup (`AP-988`):** `README.md` has a real terminal walkthrough in a disposable repository, from `ap init` through `ap stats`. Internal pilot retros and plan prompts are removed from `docs/`.
- **Independent pre-public audit (`AP-989`):** an independent cross-family pre-public audit was run before the 1.9.0 release; the audit report is kept in the private development repository.
- **Checked:** a clean wheel build and an isolated `pipx` install (`ap --version` prints `1.9.0`); the full unittest gate passed twice.
- **Unmeasured / not exercised:** `AP-953` (shorter worker brief replay) and `AP-955` (lane routing replay) remain parked; no claim is made about either. A live authenticated `qwen` run in the container and reconciling a funded `claude-kimi` `/v1/usages` meter against the provider console were not exercised.

## [1.8.4]

Maintenance release: four correctness fixes and backlog hygiene.

- **Worker environment scrub (`AP-978`):** `scrub_env` now keeps `GIT_CONFIG_KEY_*` (case-insensitive) alongside `GIT_CONFIG_COUNT` and `GIT_CONFIG_VALUE_*`, so `git` works inside workers when the host exports command-line git config. Other `*KEY*` credentials are still stripped.
- **Rework base and failed spawns (`AP-979`):** `ap record --outcome abandoned` no longer deletes earlier `rework` branches for the item (`landed` still cleans them up). `ap run` scans newest-first past `abandoned` runs and auto-bases on the latest surviving `rework` branch, stopping at `landed`. A failed `supervisor.spawn` removes the new worktree, branch, brief and `starting` run record before exiting 2.
- **`CLAUDE_CONFIG_DIR` support (`AP-980`):** the `ap doctor` plugin and marketplace checks and telemetry Claude transcript discovery honor `CLAUDE_CONFIG_DIR`, falling back to `~/.claude`; `AP_TRANSCRIPT_DIR` still takes precedence in telemetry. `tests/helpers.py` clears an inherited `CLAUDE_CONFIG_DIR` so test runs stay hermetic.
- **Host-aware orchestrator lock (`AP-981`):** `OrchestratorLock` reads both PID and hostname from `orchestrator.lock`. A lock from another host is judged by mtime (`AP_FOREIGN_LOCK_STALE_S`, default 300s) instead of local `pid_alive`, so shared `$AP_STATE_HOME` mounts no longer cause premature reclamation or container PID-collision misattribution.
- **Backlog hygiene (`AP-982`):** completed 1.7/1.8 item files (`<= AP-977`, except parked `AP-953` and `AP-955`) moved to `backlog/archive/`, and resolved entries were removed from `backlog/PARKING.md`.
- **Checked / unmeasured:** the full unittest gate passed twice in the container. Cross-host shared-volume `OrchestratorLock` contention was checked by unit tests with synthetic foreign hostnames and mtimes, not on two physical machines.

## [1.8.3]

Packaging fix; no change to runs, routing or records.

- **No generic top-level folders in site-packages:** the wheel used to install `skills/`, `references/` and `templates/` next to the package, where another package with a folder of the same name could clash. They now install inside it as `agent_pipeline/skills`, `agent_pipeline/references` and `agent_pipeline/templates`. The repository layout is unchanged because the Claude plugin needs `skills/` at the root, and `ap init` and `ap doctor` find the bundled files in either place (`agent_pipeline/_resources.py`). `ap doctor` now prints the packaged `providers.md` path for an installed copy.
- **Checked:** the isolated-install test asserts the new layout and that no top-level `skills`, `references` or `templates` is left; a test fails if a code package is missing from the explicit package list in `pyproject.toml` (new subpackages must be added there). An editable install still works.
- **Found by:** the first project upgrade, which reported the layout from its `ap doctor` output.

## [1.8.2]

Release process; no change to runs, routing or records.

- **Release process:** `docs/release-process.md` writes down the steps for every release (bump the version in four places, gate twice, release check, owner approval, push and tag, update and test each install, rollback), and `tools/release_check.py` checks the version strings, CHANGELOG, README, clean tree and tag before a push.
- **Tested path:** the 1.8.0 to 1.8.1 plugin update from the GitHub marketplace was run end to end in the dev container (update, restart, `claude plugin list`, doctor with no findings).

## [1.8.1]

Documentation and doctor fixes after 1.8.0; no change to runs, routing or records.

- **Install from git:** `pipx install git+<repo URL>` and `claude plugin marketplace add <owner/repo>` install the command and the plugin from the repository; `docs/install-and-update.md` covers install, update, latest versus pinned, rollback, containers and the 1.7 upgrade.
- **Doctor:** reports an installed plugin whose files differ from the checkout even when the version string matches, and a registered folder marketplace that is missing in this container (the `cache-miss` plugin failure).
- **Shared plugin marketplace:** the container recipe registers the marketplace from GitHub, because the Claude config volume is shared and a folder exists only where mounted.
- **Release rule:** every push bumps the version, so installs and `claude plugin update` see it.

## [1.8.0]

Tagged `v1.8.0`. Every number below is quoted from the private 1.8 integration retro.

- **Run signals from the worker:** a worker can write `.ap-run/events.jsonl` in its worktree (categories `blocker`, `scope`, `note`, `silence`; bounded, validated, deduplicated, and shown by `ap wait` even on a timeout). A `silence` event announces one bounded stretch of silent work and moves only the no-usage runaway horizon, never the hard deadline. The supervisor rewrites `.ap-run/status.json` atomically with elapsed time, deadline, ceiling units and the silence horizon, so a worker can read its own limits. Events never grant write authority.
- **Advisory scope:** a prompt can label its file list advisory. At collection the orchestrator allows a justified extra path only after the overlap check and the gate, and repackages a strict or conflicting one. Strict stays the default and landing stays serial (`references/prompt-standard.md`).
- **Host stamping and foreign runs:** each run records the host that started it. A run stamped with another host is shown as foreign in `ap status` and `ap doctor`, is never signalled or presumed dead, and is left alone. Runs interrupted by a rebuild are recognised only through the stable `--hostname`; recovery is not complete.
- **Roles:** a `[roles]` table (`orchestrator`, `workers`, `reviewers`) and `ap run --role reviewer --of <run>`. The reviewer runs on a different account than the builder, the run records `reviews` and `independent: true`, a reviewer run can never be recorded landed, and `ap run --role reviewer` refuses when no independent reviewer exists. A configuration with no `[roles]` table loads and routes as before.
- **Routing exceptions:** `ap run --lane` and `--reason` record the specialist lane and a reason code for a hand-named model. They are recorded only and change no routing.
- **Dev container recipe:** `templates/devcontainer.json` caps the container at `--cpus=3` (a ceiling, not a reservation), sets `init: true`, mounts the host ap checkout read-only at `/opt/agent-pipeline` with `bin/ap` on `PATH`, and keeps provider logins in the shared volumes `claude-config`, `codex-config`, `qwen-config` and `gemini-config`; provider keys go in `keys.env` (mode 600) on the `ap-config` volume. `AP_CODEX_SANDBOX=danger-full-access` is set for Codex workers because Docker's seccomp profile blocks Codex's own sandbox. `ap doctor` reports container readiness.
- **Per-provider state in the container:** claude verified; agy verified (reviewer role, Trial A); codex verified by probe only, no worker run dispatched; qwen not verified (no read-only login check, no run); claude-kimi blocked (budget exhausted, key missing after the rebuild). `ap doctor` overall `ok` is False because `claude-kimi` has `key missing`; qwen only reports "unknown (no read-only login check)", which does not fail `ok`. After the rebuild the Agy login had to be repeated because the `gemini-config` volume was empty.
- **Pilot project migration steps:** a pilot project adopts the advisory-scope rules by copying the rule text in `references/prompt-standard.md`; its own rules are unchanged and take precedence, and nothing here edits that checkout. No disposable pilot checkout was available in the integration retro (skipped); a generated-file fixture (Trial C, one worker run) was used instead.
- **Fixed while dogfooding:** AP-970 worker environment scrub dropped `GIT_CONFIG_KEY_n` (flaky gate); AP-971 upgrade test watched the live state dir; AP-972 SIGTERM exit now sets `stop_reason` interrupted; AP-973 `ap stats` crashed (ENAMETOOLONG) on long path-like transcript tokens; AP-974 tests leaked `AP_CODEX_SANDBOX`; AP-975 own container mounting its own checkout conflicted with the template test; AP-976 container recipe caps CPUs at 3 and uses init.
- **Measured at release (main repo, all time):** the gate `python3 tools/run_tests.py --budget 120` gave 531 tests green twice, once with `AP_CODEX_SANDBOX` exported and once unset. `ap stats`: 57 runs, landed 32, rework 10 (environment 3, model 3, package 4), abandoned 15. About 30 k orchestrator tokens per landed builder with cache reads excluded (30,311 remaining; 1,943,817 including 1,913,506 cache reads). First-pass: opus@high large 4/5, sonnet@medium medium 13/16, gemini-4-neon@high 0/2 (demoted). The disposable clone ran 4 runs with 2 landed, a small sample.
- **Unmeasured:** the repo records no numeric target for package rework, uncached overhead per landing, recovery coverage, first-pass quality or test count, so none is marked met or unmet. Prompt length (AP-953) and lane flexibility (AP-955) are parked and were not measured in 1.8; no claim is made about either. Also not exercised: the second-project-container `ap doctor` check (needs a second container), a Codex worker run, a Qwen run, and orchestrator tokens in the disposable clone (no driver transcript).
- **Open owner decisions:** the Kimi budget and key, the Qwen read-only login check, and AP-951's rejected floor-9 candidate (the floor stays 3).
- **Compatibility:** `pyproject.toml` version stays dynamic from `agent_pipeline.__version__`; `.claude-plugin/plugin.json` carries the same `1.8.0`.

## [1.7.0]

- **Thin rewrite:** `ap` is a small headless executor dispatcher. Python owns only execution mechanics: git worktree isolation, headless executor supervision, quota and usage meters, the model catalogue and the JSONL ledger.
- **Judgement in Markdown:** preflight routing, onboarding, prompt sizing, diff review and rework or escalation live in `skills/` and `references/`, not in Python.
- **Commands:** `run` (alias `build`), `wait`, `status`, `models`, `stats`, `record`, `doctor` and `init`.
- **Configuration:** `.agent-pipeline.toml` uses `[accounts]`, `[models]`, `[limits]`, `[project]`, `[quota]` and `[profiles]`. `never_send` is enforced by sparse checkout, or by a separate walled worker repository, depending on `never_send_mode`.
- **Removed:** backlog parsing, prompt assembly, the verify pipeline, the automated review runner and the landing engine.
- **Backlog:** the item files under `backlog/items/` are the only record of backlog state. `backlog/INDEX.md` is removed.

## [1.6.0]

- **Smaller:** removed the session handoff file, the hourly background check, architecture principles, owner holds, the plugin-issue and lessons logs, the checkpoint, cost, tag, hold, lesson, lessons, plugin-issue and issues commands, the cause flags on reject, release and land --abort, the attribution listing, the supervisor's fault test switch, the backlog adapter subprocess path and eight unused settings (a project file that still sets one loads as before). Commands: 39 to 29.
- **Backlog read directly:** ap reads markdown item files in-process (`[backlog] native`, default `backlog/items`); `ap init` writes the setting; a landing refreshes `backlog/INDEX.md`; an item waiting on the owner is marked `status: needs-owner`, skipped by plan and dispatch and listed under Needs you.
- **Selection by measured cost:** one ledger row per attempt; builders ranked by measured cost per landed item including retries; unmeasured models explore on light items; after a failure selection steps up a price band; a top-tier model only after two cheaper failures; the reviewer is the `[roles] reviewer` setting or the cheapest open model of another family.
- **Driver fixes:** verdicts are read from the first APPROVE or REJECT line; rework reviews read as reviews; the reviewer sees the verify result; verify of an older snapshot uses its own tree; filing checks in code for the current release; `ap run` releases runs stuck busy; a landing dispatches current-release work first; every time shown is in the `[report] timezone` zone.
- **Reviewer:** the prompt carries goal, acceptance, diff, verify result and a short checklist, under 300 fixed words; a model that refuses `--effort` runs without it; an approval that lists fixed notes is recorded.
- **Any project, first steps:** the orchestrate guides are repo-neutral and under 600 words; `ap mark-release` writes the version into the plugin manifest; items may list the files they delete.
- **Tests:** test harnesses read item files; review, verify and landing-batch tests run fast; the supervisor has an injectable clock; `tools/budget.py` checks code, tests, commands and suite time against the budgets.
- **Not met at release (carried to v1.7, owner 2026-12-04):** code 29.6k lines against 27k, tests 46.6k lines against 40k, suite 153 s against 120 s. Not measured, ap off by ruling: driver calls and tokens per landing, spread of builds, a non-Claude driver run.

## [1.5.0]

- **The loop in code:** `ap run` repeats the step action until the cap is idle or a judgement event and prints one JSON line with the exact next command; two consecutive failures of an item with the same cause stop and ask, a temporary failure retries once and a plan limit routes around the provider; a build with no file change by 40% of its deadline is stopped as no-change, and its retry excludes the idle model and every model in a higher price band; the orchestrate skill now wraps `ap run`.
- **Machine-readable driving:** `ap status`, `ap wait` and `ap next` take `--json`, and their exit codes are in their help.
- **Loop fixes:** `ap wait --next` skips a run that is already terminal and recorded, and `ap release` clears a failed run; when no model can build, dispatch and next name the reason and the setting.
- **Usage:** `ap report` keeps the by-model scorecard after a release marker and shows a usage row for every connected provider, zero rows included; Qwen's weekly usage is a labelled estimate calibrated at its last credits refusal; opt-in live tests run each provider's real usage command.
- **Landing:** the landing commit widens the item's `files` list to the paths it changed; the shipped native adapter accepts those paths, and a landing whose adapter refuses them retries without them.
- **A faster suite:** live-backlog checks move from the unit tests to `ap_adapter.py lint` (a verify pre-step); catalogue tests check rules instead of today's models; routing and landing tests use a fixture catalogue; tests copy one template repo per process; landing tests use prebuilt runs; timing-bound tests stop flaking; the landing gate runs with a 120 s budget and names the slowest units.
- **Not met at release:** the full suite runs 222 s against the 120 s budget; driver calls per landing 7.8 against 4; Claude built 64% of runs against a 60% line; no non-Claude driver landing cycle yet. Carried to v1.6.

## [1.4.0]

- **Measured releases:** `ap mark-release VERSION` archives the run log and starts measurement over; stats, report and the driver measures count from the release marker and say so. `ap_adapter archive` moves finished items into `backlog/archive`, and the backlog reader still sees them for dependencies.
- **Top-tier cap:** selection holds a top-tier model back when its start would take the top-tier share of the last 20 builds above 15%; a model with too few scored results on light work stays off standard and heavy items until it has them.
- **Keep a provider off building:** a per-provider setting keeps a provider off building without keeping it off reviewing or driving.
- **Hand-built changes:** `ap adopt` records a change built outside ap as a finished run, so collect, verify and land take it as usual.
- **Landing:** a landing applies a run's final snapshot as one change; a red landing gate is rerun once on only the units that failed, and flaky units are logged; docs, config and command-file changes gate only the tests they affect; a rework run must pass tests the landing check found it never ran.
- **Verify and dispatch:** verify flags any change inside an existing test method; a run that fails verify after its item's verify line changed is re-judged once; dispatch refuses an item whose verify command already passes on trunk; the pre-send check lists the tests that import each listed file.
- **Driver and supervisor:** `ap release --stop` stops a running run safely; a stale side checkout no longer holds the driver at wait; driver usage is read only where the host has a transcript reader.
- **Usage:** Claude's reader moves behind the shared reader interface; a session with no usage line reads 5h as 0% used; the Google probe asks with a model agy offers today and reports a refusal with its cause; `ap check` reads every enabled provider live and names the cause and fix when a reader is broken.
- **Owner checks:** projects name test kinds that need hands-on checking, after which new work on the same files is held; `ap hold clear <ID>` records the check and `ap report` lists open checks under Needs you.
- **Report:** gate-flaky events are counted by test unit; stale provider problems drop off the needs-you list.
- **Tests and tooling:** the test runner prints the slowest units, enforces the suite budget, and kills and names any process a unit leaves running; tests that only pin docs prose were deleted; verbs register by file, so a new command module needs no edit to `cli.py`.
- **Removed:** the mutation probe (config key, brief block, review line, scorecard column), the architecture touch-point settings, the owner-questions status block and the ask and decide verb map.

## [1.3.1]

- **Fix:** `ap report` no longer crashes whenever a backlog item is ready.

## [1.3.0]

- **Usage from every provider:** Codex, Kimi, Qwen and Google usage are read from each provider's own meter behind one reader; Google's quota groups are kept as separate pools.
- **Quota by window:** the quota book keys windows by account, pool and window, and routing checks only the windows a model draws on. A learned limit expires with its window, a refusal pauses the named window and pool, a busy run puts its account on a ten-minute back-off, and the driver reserve holds room only on the driver's own account.
- **Model choice from the model table:** every flat plan is priced by its share of the allowance; the model table says what each model is for. Hand-set tiers, speeds, classes and opt-ins are gone, and roles come from the model table (the roles file is removed). Reviewers are picked by measured results, untried models are matched to work by price band, and a guide explains how ap chooses a model.
- **Any driver:** a `[driver]` table and host detection name the driving model, recorded on every dispatch; a hosts table lists what each host can do, and the session aids follow it.
- **Headless review on any provider:** `ap review-run` runs a reviewer from any connected provider in a throwaway clone and accepts a review with no mutation.
- **One way to show usage:** status, report, doctor, handoff and lessons show percent used, time to reset and local time the same way.
- **Scorecard:** `ap report` and `ap stats` share one scorecard (cost, quality, wall clock, orchestration) naming every connected model, zero rows kept.
- **Landing and rework:** `ap wait --next` takes a timeout; `ap land` gains `--gate` and `--carry-to` (carried notes keep the landed run's own item); the polish round runs at low effort; `ap reject --add-files` takes up to ten entries and globs.
- **Removed:** the setup stubs, touchpoint, `ap ask` and `ap decide`, the mutation probe, lens, the legacy cost mode, reward scoring and benchmarks; `ap stats --reward` is gone.

## [1.2.0]

- **Model choice & allowance:** confidence- and value-based selection (`P(first-pass) * item_value - allowance_cost - review_cost - wall_penalty`), flat-plan allowance pacing and in-flight window reservation, effort clamped to `low`/`medium`/`high` (default `medium`), profile model lists, and `ap models check` / `ap models refresh`.
- **Loop & preflight:** `ap step` one-command loop step, `ap wait --next --auto`, `ap review-prep` and headless `ap review-run` token accounting and large-diff file handoff, `[policy] dispatch_min_priority`, preflight pinning-test discovery, and `ap verify --refresh-files`.
- **Verification & landing:** narrowed impact-based landing gate with `--full-gate` fallback, regenerated-path conflict recovery, supervisor pre-done check and incomplete-run detection, and tamper-only scope-violation recovery on re-collect.

## [1.1.0]

### Landing

- Landings and `--finish` gate in the private landing worktree; `[worktree] setup` runs there after each clean.

### Safety

- Carry `pinned` through dispatch, rejection, escalation and re-dispatch. Rework re-reads the live item and rebuilds its brief; unknown pinning fails closed to Claude-only routes.
- Preserve escalated or conflicting work under `refs/ap/keep/<run_id>` instead of deleting it, with opt-in replay through `ap dispatch <ID> --from-kept`.
- Strip credential-like environment variables from executor processes, with per-executor and project `keep_env` exceptions; log removed variable names, never values.
- Keep tamper violations when a quota-limited run is released.

### Data

- Attribute terminal outcomes by cause and record episodes, rounds and first-pass status across rework.
- Record review evidence: mutation result, integrity flag and reviewer model. Report same-model reviews without refusing them.
- Separate fresh and cache-read token costs, retain a bounded supervisor output tail, and expire stale Claude utilisation readings.

### Reward

- Record a versioned reward block on terminal events and report S, first-pass posteriors, integrity, review provenance, time, tokens and measured window share through `ap stats --reward`.
- Slice reward data by cause or item category and make `ap stats --propose-routing` report-only; applying a proposal remains a manual edit.
- Exclude unknown causes from reward scores until they are tagged.

### Models and effort

- Choose effort per work size: light low, standard medium, heavy high. Higher levels apply only when a project allows them.
- Treat model and effort as one choice: every enabled model at every effort is a candidate, and the ranking is kept per pair.
- Record the effort of every model run, so stats show model@effort.
- Setups with ranked history may see a model that history had marked down picked again at its new size-default effort until that pair has 5 scored results (AP-227 review).
- This repo keeps `[review] policy = "every"` (ruling 5B).

### Review and driver

- Add a risk review policy (`[review] policy = "risk"`): risky changes (landing, verify, dispatch, supervisor and state code, keys and credentials, run-log writers and scoring, routing, heavy items) get a delegated reviewer from another provider where one is available; other small verified changes may land on checks alone up to 50 changed lines, and any verify flag that weakens tests forces a review.
- Add `ap review-run <run>` for a headless review on another provider. Protected (pinned) work, and work whose pinning is unknown, is reviewed by a Claude sub-agent only; `ap review-run` refuses it.
- Add `ap wait --next`, one line with an explicit next action for the orchestrator.

### Friction

- Narrow test-skip marker matching to real skip calls and markers.
- Accept an item id or unambiguous run id wherever a run or item is identified, and name candidates when an id is ambiguous.
- Name dirty files when landing refuses a dirty tree.
- Add `ap collect <run> --resnapshot` for orchestrator fixes and `{common_dir}` / `{repo}` setup placeholders.
- Require `--cause` on `ap reject`, `ap release` and `ap abort`, so every terminal outcome is attributed.
- Refuse a whole-suite verify command for Python projects at dispatch, so a builder runs only the tests it names.
- Count a zero price as unpriced, so it never makes a model look free when routing chooses.
- Stop dispatch when measured usage reaches the limit.
- Keep check notes to fixed phrases only.
- Make restore take the lock, refuse while runs are in flight, and back up the current files first, so a second restore undoes the first.

### Upgrade path

- Version the plugin as 1.1.0, config as schema 2, new run-log records as v2 and the managed CLAUDE.md block as 1.1.0.
- Add non-failing version notes to `ap doctor`, read-only `ap upgrade --check`, atomic `ap upgrade`, timestamped backups and `ap upgrade --restore`.
- Keep v1 run records readable with defaults and add optional, restorable `ap upgrade --backfill` for episode, round and first-pass history without inventing rewards.
- Warn softly from hooks on a schema mismatch without failing a prompt or folding the run log.
- Restore behaviour and the first `ap wait --next` after an upgrade (the 1.x upgrade notes are not part of this repository).

### Deferred

- Reward-based routing, simulation and replay remain deferred until the data and mathematics are ready (owner ruling 1A). Routing proposals are reports, not automatic changes.
- The reward scores a first-pass landing whose planted mutation survived at **0**, but a reworked landing at **0.5**. That incentive is revisited with the v1.2 router (owner ruling 1C, 2026-11-20); v1.1 records and reports it rather than routing on it.

## [1.0.0]

The changelog label for the original v1 release (whose plugin package version was 0.1.0).

- Introduce the Claude Code plugin, project configuration and backlog adapter contract, with orchestration through a standard dispatch, verify, review and landing lifecycle.
- Run headless executors in isolated worktrees under a supervisor, route by job class and available plan quota, and pause providers at usage-window limits.
- Require on-disk snapshots and independent verification rather than trusting an executor's report; land through the project's own gate with tamper and clean-tree checks.
- Record run outcomes, token and window costs, reviews and scorecards; add lessons and plugin-issue capture.
- Add project initialisation, doctor checks, session hooks and the managed CLAUDE.md routing block.
