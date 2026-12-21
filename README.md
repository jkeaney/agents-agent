# Agents Agent (`aa`)

`aa` (Agents Agent) is a thin, headless worker supervisor for AI coding models across multiple providers. It isolates each task in a git worktree, runs the selected executor CLI, tracks quota/cost/tokens, and records outcomes—while your orchestrator agent owns planning, prompt quality, verification, and merging to trunk.

## Requirements

- Python 3.11+ (standard library only; uses `tomllib`), macOS or Linux.
- `git` and at least one supported provider CLI (see [references/providers.md](references/providers.md)).

## How it works

You describe a task and Claude (the orchestrator) writes a prompt for it. `aa run` sends the prompt to a worker model (Claude, Codex, Qwen, Gemini or Kimi) inside its own git worktree, so workers never touch your main branch or each other. `aa wait` collects the result. The orchestrator checks the diff and your test gate, merges the work if it passes, and tells `aa record` the outcome. `aa` keeps a ledger of every run, so `aa stats` shows what each model cost and how often its work landed.

`aa` runs workers and keeps the books. Claude decides what to build, reviews it and lands it. That split is why `aa` is small.

## What it supports

- **Providers:** each through its own CLI and login. **Verified:** Claude, Codex and Agy (Gemini). **Experimental:** Qwen (interactive terminal login, no read-only auth check) and Kimi (`claude` profile with `KIMI_API_KEY`; its usage meter has a known limitation). See [references/providers.md](references/providers.md).
- **Models:** `aa models list` shows the catalogue with price, context size and measured results. Routing picks a model by task size, or you pin one with `--model`.
- **Isolation:** one worktree per run; files you list in `never_send` are withheld from workers.
- **Limits:** per-provider quota windows, a cap on parallel runs, named `[limits.resources]` slots (for example `build`, `audio`, `gate`) that queue runs by `max_parallel`, and a time and usage guard per run.
- **Preflight:** `aa run` checks declared paths against the base ref and refuses overlap with in-flight runs' files.
- **Routing:** per-class and empirical, with no brand rules: package and environment faults do not count against a model, and purpose-tier reference rates price unmeasured models.
- **Visibility:** structured worker status, untruncated reports, evidence events, and an orchestrator token breakdown in `aa stats`.
- **Reviews:** a reviewer run on a different account and family than the builder (`--role reviewer`), for risky changes.
- **Projects:** any language. The test gate is a command you set in `.agent-pipeline.toml`.
- **Where it runs:** macOS and Linux, or a dev container ([recipe](references/devcontainer.md)).
- **Not included:** `aa` does not parse your backlog, build prompts or merge for you. Those are the orchestrator's job (the skills in `skills/`).

## Install

> **Breaking change:** the command `ap` is now `aa`. `ap` is not kept as an alias since v2.0.0, so scripts, docs and agent prompts that call `ap` must change. Config and state stay compatible; see [migration](docs/install-and-update.md#migrating-from-ap).

Current release: `v2.2.3` (the pinned `@v2.2.3` install works once the `v2.2.3` tag is pushed to `origin`; `v2.2.2` is the previous release). Install from Git as below. The PyPI name `agents-agent` is intended only and is not published, so do not `pip install agents-agent`.

```sh
pipx install git+https://github.com/jkeaney/agents-agent.git@v2.2.3
claude plugin marketplace add jkeaney/agents-agent
claude plugin install agents-agent@agents-agent
```

Then run `aa init` and `aa doctor` in your project, and `aa init --agents` to add the driver entry to `AGENTS.md`. Updating, rolling back, dev containers and migrating from `ap` are in [docs/install-and-update.md](docs/install-and-update.md).

## Version 2.2.3

See [CHANGELOG.md](CHANGELOG.md) for what changed and what was and was not measured. The release runbook is [docs/release-process.md](docs/release-process.md).

## Roles

An optional `[roles]` table in `.agent-pipeline.toml` names the account that drives (`orchestrator`), the accounts or model keys that may build (`workers`) and the ones that may review (`reviewers`); see [templates/pipeline.toml](templates/pipeline.toml). `aa run --role reviewer --of <run_id>` runs a reviewer on the named builder run. It uses a different account and family than the builder and refuses when none is available. A reviewer run is never recorded as landed. Without a `[roles]` table, routing is unchanged.

## Quickstart

A real session on a disposable Python repo (`calc.py`, `tests/test_calc.py`, and a `pyproject.toml`) with `codex` enabled in `.agent-pipeline.toml`, captured with a Codex worker; long JSON is elided with `...`. The wait output includes illustrative current `worker_status` and `attention` fields. Historical note: this transcript uses the pre-rename command `ap`; the same verbs now use `aa`.

```text
$ ap init --trunk main
.agent-pipeline.toml: written (trunk=main, gate='python3 -m unittest')
next: run `ap doctor --json` (or invoke the onboarding skill) to verify provider auth/quotas and repo setup

$ ap doctor --quick --json
{"has_config": true, "configured_gate": "python3 -m unittest", "detected_gate": "python3 -m unittest", "candidate_backlogs": [], "needs_onboarding": false, ... "ok": true, "roles": {"orchestrator": null, "workers": ["agy", "claude", "codex"], "reviewers": ["agy", "claude", "codex"], "review_gaps": []}}

$ ap run --task-class small --model gpt-6-luna --effort low --item DEMO-1 --prompt task.md
{"run_id": "run-20261216-010931-629f51", "model": "codex/gpt-6-luna", "effort": "low", "effort_source": "explicit", "task_class": "small", "base": "main", "attempt": 1, "worktree_path": "/workspaces/demo/worktrees/run-20261216-010931-629f51", "prompt_tokens_est": 57, "pid": 111052, "route_reason": "explicit"}

$ ap wait --next
{"run_id": "run-20261216-010931-629f51", "item_id": "DEMO-1", "worker_status": "done", "attention": [], "status": "ok", "model": "codex/gpt-6-luna", "exit": 0, "stop_reason": "completed", "tokens": {"cache_read": 47677, "cache_write": null, "ceiling": 2000000.0, "ceiling_source": "fixed", "input": 3354, "output": 333, "requests": null, "total": 51364}, "cost_est": 0.000979, "wall_s": 13.0, "diff_stat": {"files": 1, "insertions": 4, "deletions": 0, "paths": ["tests/test_calc.py"]}, ... "blocked": false}

$ git merge --squash task/run-20261216-010931-629f51 && python3 -m unittest && git commit -m "DEMO-1: test clamp bounds"
Ran 2 tests in 0.000s — OK

$ ap record run-20261216-010931-629f51 --outcome landed
run-20261216-010931-629f51: recorded landed [worktree cleaned]

$ ap stats
RUNS (all time): 1 total | landed 1 | rework 0 | abandoned 0
[small] (routing $/land is list-price estimate from token volume)
  lanes (runs/landed): none 1/1 | overrides: manual 1/1, router 0/0
  gpt-6-luna@low                 trials=1   landed=1   fpr=67%  wall=13s    $0.00/land  share=-
    first-pass 1/1 (1/1 excl. package) 95% 0.21-1.00
```

For risky changes, add a review before merging: `aa run --role reviewer --of <run_id> --prompt review.md`.

If `aa doctor --json` (or `aa doctor --quick --json`) reports `needs_onboarding: true`, run [skills/onboard/SKILL.md](skills/onboard/SKILL.md) first to confirm the backlog source of truth, test gate, `never_send` paths, and minimal `.agent-pipeline.toml`.

## CLI Verbs

Run `aa --help` or `aa <verb> --help` for flags.

- `aa init`: create a minimal `.agent-pipeline.toml` (from [templates/pipeline.toml](templates/pipeline.toml)). `aa init --agents` adds portable, path-free, `AP_RUN_ID`-guarded worker-safe instructions to `AGENTS.md`.
- `aa doctor`: check repo health, onboarding needs, crashes, stale installed skills, quota resets, and provider logins. `--quick --json` is a fast preflight with binary checks only. The full run lists every provider, enabled or disabled, warns when both the `agents-agent` and legacy `agent-pipeline` plugins are active or a new session is needed to load plugin skills, and reports the discovered `delivery_profile` (`docs/aa-profile.md`, `docs/delivery-profile.md` or `docs/ap-profile.md`).
- `aa run` (alias `build`): dispatch a worker in an isolated worktree (`--task-class`, `--prompt`, `--model`, `--role`, `--of`). Base-ref path preflight uses `--files`, `--new-file` and `--require-path` (and `[project] require_scope` when set), and refuses when files overlap an in-flight run. `--resource <name>` queues the run for a `[limits.resources]` slot, enforcing its `max_parallel`.
- `aa wait`: block until a run finishes (`--next` collects the next completed run and prints JSON with `diff_stat`). Read `worker_status` and `attention` before transport `status`; `events_rejected_reasons` reports rejected event reasons. Output adds `report_path` (untruncated; `--full-report` prints it), `out_of_scope_paths`, `"evidence"` run events, `ceiling_used` / `ceiling_basis`, the `window_share` of quota drawn, and `cost_source`.
- `aa record`: record a run's outcome (`--outcome landed`, `--outcome rework --cause <cause> --notes <file>`, or `--hold <reason>` for a run awaiting an external gate, dependency or owner call). Causes: `stale_premise`, `package_verify`, `package_scope`, `package`, `model`, `environment`, `other`; add `--subtag` to refine. `--gate-status` and `--gate-note` record the gate result.
- `aa status`: show in-flight runs and provider quota windows, sample age, `stale` readings and `pools`; `--driver` includes the driver meter. See [providers](references/providers.md).
- `aa models`: inspect, check drift against, or refresh the model catalogue (`list`, `check`, `refresh`); `aa models recommend` suggests a model and effort by per-class empirical routing: package and environment faults are excluded, purpose-tier reference rates fill gaps, `unpriced` / `unmeasured` flags mark missing data, provider balance breaks ties, and reviewers inherit the builder's class.
- `aa stats`: report run counts, landings, token spend, and model performance, plus a disjoint orchestrator activity token breakdown (`shaping_repair`, `dispatch`, `wait_poll`, `gate_verify`, `other`) and per-run `window_share`.

## Skills & References

- [skills/orchestrate/SKILL.md](skills/orchestrate/SKILL.md): self-contained delivery loop, pre-dispatch gate, and loop-switching rules.
- [skills/onboard/SKILL.md](skills/onboard/SKILL.md) & [references/onboard.md](references/onboard.md): interactive onboarding Q&A (backlog, gate, `never_send`, objectives, and specialist lanes).
- [skills/triage/SKILL.md](skills/triage/SKILL.md): pre-dispatch readiness & specialist routing (`READY_STANDARD`, `READY_SPECIALIST`, `SPIKE_FIRST`, `DESIGN_LOOP`, `NEEDS_HUMAN` / `NEEDS_SOURCE`).
- [skills/review/SKILL.md](skills/review/SKILL.md): evidence-only diff review checklist (objective fidelity + `[line withheld]` ignore rule).
- [templates/delivery-profile.md](templates/delivery-profile.md): drop-in project template for North Star / Never-Cheat rules, Specialist Lanes, and external skills.
- [references/prompt-standard.md](references/prompt-standard.md): right-first-time prompt checklist, spike/measure-first pattern, and 3-line rework delta format.
- [references/providers.md](references/providers.md): provider auth, keys, quota config, and common errors.
