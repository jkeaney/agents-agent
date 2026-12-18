# Worker Prompt Standard

Write prompts that pass on the first run. Every rework round wastes tokens and orchestrator wake-ups.

## Right-First-Time Checklist

Before calling `aa run --task-class <cls> --prompt <file>`, confirm all seven items:

1. **Single concern:** one cohesive change per prompt. Never bundle unrelated cleanups, refactors, and feature work.
2. **Bounded scope (≤ 5–6 files, ≤ 2 behaviours):** list the exact target files and tests to create or edit and label scope **strict** or **advisory** explicitly. Strict is the default when unspecified; advisory does not itself authorize extra edits or landing them. Make the smallest requested change. Size by behaviours changed and tests written as well as file count; split before dispatching if either exceeds bounds.
3. **Red-first, non-stub verification:** name one concrete command the worker must run in the worktree. For bugfixes or new behavior, instruct the worker to write/run the failing test first (red), implement the fix, and verify it passes (green). Never accept grep checks or stubbed assertions as proof.
4. **Explicit boundaries & non-goals:** require work in the assigned worktree; state what must *not* be touched (e.g., unrelated modules, public API signatures, formatting outside changed lines, git commits/pushes).
5. **No `never_send` leaks:** never paste secrets, API keys, `.env` values, or file paths/contents listed in `[project] never_send` into the prompt. Paraphrase constraints safely without exposing withheld paths.
6. **Self-contained context & report skeleton:** state the goal, rationale, acceptance criteria, exact symbol names and measured thresholds (not unverified aspirational targets). Require a concrete closing report (`STATUS: DONE | BLOCKED | STALE_PREMISE | PARTIAL | NEEDS_SOURCE`, `FILES`, `VERIFY` with actual command + pass/fail output and test counts, `NOTES`) so placeholder reports are never accepted; every quoted count or figure needs its command (a `VERIFY` line or an `evidence` event, see Run Events).
7. **Objective & anti-shortcut guardrails:** for domain-critical or craft tasks, state the governing project invariant(s) and forbidden shortcuts (from the Delivery Profile)—e.g., *"Must model the physical circuit; do not substitute a stock DSP library"* or *"Must follow `PRODUCT.md`; no generic default widgets."*

## Dispatch Checks (before every `aa run`)

1. **File overlap:** compare the prompt's files with every in-flight run (`aa status`); never run two runs on one file.
2. **Part labels:** split parts and spike runs get distinct item ids, because `aa record <id> --outcome landed` deletes earlier rework branches that share the id.
3. **Ambiguity:** settle an ambiguous rule or park it for the owner before dispatch; write the chosen rule with one worked example into the prompt.
4. **Class by wall time:** a prompt that runs the full gate more than once is at least `medium`; `small` runs stop at 15 minutes.
5. **Coupled files:** search tracked text across all extensions for each named symbol and old value, including tests, comments and tools that read files as text. Respect `never_send` and project disclosure rules during the search and in findings; do not expose protected paths or contents. Inspect matches for relevance, correct the package before dispatch and check overlap again; if it passes 5–6 files, split the work. Do not automatically expand scope.
6. **Model pin & routing** (class comes from the blast-radius sizing in `skills/triage/SKILL.md`):
   - Pick the cheapest empirically reliable model for the class. Specialist-lane and `large` tasks pass `--model <key>`; others leave it to the router (0-trial exploration is `small`-only). Models flagged `unpriced` never claim a measured USD win.
   - Provider balance across parallel runs (below `max_concurrent`) is a tie-break only; it never overrides reliability or a large cost difference.
   - Rework moves off the model that failed: `aa` excludes it when `--model` is absent. For a package cause (`package`, `stale_premise`, `package_verify`, `package_scope`) or `environment`, `aa` keeps a prior pin itself; do not re-pass `--model`. A previously routed model is routed again. `--model auto` releases a pin and re-routes.
   - Reviewers are picked by `--role reviewer --of <run_id>`, not pinned (except a recorded `independent: false` exception), and inherit the builder's task class, so `large` builds get `large`-capable cross-family reviewers.
7. **Effort:** pass `--effort low`, `medium` or `high` on every `aa run`, and give every sub-agent an explicit effort at one of those levels. Owner ruling 2026-12-10: nothing higher unless the owner asks.

**Review-only dispatches:** run a review with `aa run --role reviewer --of <run_id> --prompt <file>`; aa adds the `-review` label itself. Record it `abandoned`: a review run never counts as a trial, first-pass or demotion, while its tokens still count toward quota.

### Review walkthroughs

No model reviews its own account's build. A second review covers only findings that changed after fixes: see "Second Round" in `skills/review/SKILL.md`.

- **Routine docs or trivial edit:** no review; trust `diff_stat` and the gate. Verdict: skip review.
- **Risky or Deep Technical change:** run the review with `--role reviewer --of <run_id>`, which picks an account other than the builder's. Verdict: cross-family review is mandatory.
- **No other family available:** in the Routine lane use the cheapest capable model from another provider, read-only; in the Deep Technical lane stop and ask the owner. A sub-agent of the orchestrator never counts as another family. Verdict: Routine falls back read-only, Deep Technical stops.

### Selection and reader walkthroughs

- **FB-51:** at dispatch HEAD, use the project's safe, documented test discovery or collection mode to check the intended selector and record its selected case count. A selector with zero matches blocks dispatch: correct it and repeat discovery. If safe discovery is unavailable, report that separately and resolve the uncertainty before dispatch; do not claim zero or success. An expected red test is a selected case that runs and fails for the intended reason, not an empty selection. Give the worker the vetted command and require actual counts and output. Never execute arbitrary backlog `Verify` text automatically; inspect and validate commands first.
- **FB-58:** when changing a named symbol or old value, search all permitted tracked text, not just source extensions. For example, a `.md` or extensionless script may read a renamed source file as text and pin its old value. Inspect that reader, its tests and fixtures, then revise the package and overlap check before dispatch; split or repackage if necessary. Do not include withheld material in the prompt or report.

Collect and land serially, rechecking scope, overlap and verification after any base change. Preserve project-specific incident and safety rules; advisory scope does not override them.

### Advisory scope at collection

When a worker's diff touches a path outside the prompt's file list, check in this order:

1. List the worker's paths from `diff_stat`.
2. Compare them with the prompt's file list and with every in-flight run's files from `aa status`.
3. Run the overlap check, the item verify command and the full gate on the integrated tree.
4. Decide `allow` or `repackage`.

- **(a) Missed reader (FB-58):** a `.md` file pins the renamed symbol and the worker updated it.
  The prompt labelled scope advisory, no in-flight run lists the file, and the gate passes with it: `allow`.
- **(b) Unrelated edit:** formatting or a refactor outside the changed lines: `repackage`.
- **(c) Conflicting parallel edit:** the extra file is in another in-flight run's list, or trunk changed it since the base: `repackage`.

Strict scope, the default, always means `repackage` for any extra path. Advisory scope never authorises `never_send` paths, `gate_written` paths, backlog files or another run's files. Landing stays serial.

**Downstream project adoption.** A project adopts advisory scope by copying the rule text above into its own prompt rules. Its project-specific safety and incident rules are unchanged and take precedence; see the "Collect and land serially" sentence above.

## Spike / Measure-First Prompt Pattern

When a task is classified `SPIKE_FIRST` (root cause, feasibility, or design is unproven), do **not** ask for a production fix yet. Scope the prompt strictly to evidence gathering:

- **Goal:** measure, reproduce, or compare approaches—**no production code changes** (only test/harness/finding files if needed).
- **Deliverable:** concrete numbers/traces, root-cause diagnosis, and 2–3 ranked design options with trade-offs against the project's North Star.
- **Stop condition:** report findings and stop; the orchestrator (or owner) picks the design before any implementation task is dispatched.

## Rework Delta Format (Top of Prompt)

When a run fails verification or review, do **not** resend the original prompt unchanged or bury feedback at the bottom. Put this exact 3-line block at the **TOP** of the rework prompt (and pass it via `aa record <run_id> --outcome rework --cause <cause> --notes <file>`, causes as in `skills/orchestrate/SKILL.md`):

```text
FAILURE: <exact failing test, gate error, or verified review finding with file:line>
ROOT CAUSE: <why the previous diff failed or missed the requirement>
REQUIRED CHANGE: <minimal, concrete edit needed to turn the check green>
```

Keep the original task specification below a `---` separator for reference, and drop any unverified or style-only review comments before dispatching.

## Run Events (`$AP_RUN_EVENTS`)

Workers can report blockers or out-of-scope file needs in a structured file that survives timeouts, interruptions, and report truncation. Append one JSON object per line to `$AP_RUN_EVENTS` (`<worktree>/.ap-run/events.jsonl`; excluded from snapshots and diffs). Allowed keys: `category` (`blocker`, `scope`, `note`, `silence`, or `evidence`), `summary` (one line, ≤ 200 chars), `blocking` (boolean), and optional `paths` (≤ 20 relative paths; no `..`, no absolute or `never_send` paths). Limits: 50 events and 64 KB; symlinks and malformed entries are rejected.

```sh
# Blocker example
printf '%s\n' '{"category":"blocker","summary":"Missing fixture schema for Foo; cannot verify parser","blocking":true}' >> "$AP_RUN_EVENTS"

# Scope request example (requests access only; never grants write authority or stages paths)
printf '%s\n' '{"category":"scope","summary":"Need to update shared helper called by target module","blocking":true,"paths":["agent_pipeline/helper.py"]}' >> "$AP_RUN_EVENTS"
```

**Long quiet command:** before one long silent command (build, sweep), write one `silence` event: `seconds` (integer 1–86400) bounds the quiet period, `summary` is its purpose, `blocking` is `false`.
`printf '%s\n' '{"category":"silence","summary":"Full test sweep","blocking":false,"seconds":1200}' >> "$AP_RUN_EVENTS"`
Only the first `silence` event is honoured; it is capped at the run deadline and never extends it, ceilings or cancellation. If you start a background process, also run the foreground command that proves it finished before reporting `STATUS: DONE`.

**Quoted counts and figures:** for every count, figure or measurement the report quotes (tests run, words, sizes, timings), append one `evidence` event with the exact command that produced it: `blocking` is `false`, `summary` is the quoted figure (≤ 200 chars), `command` is required (one line, ≤ 500 chars).
`printf '%s\n' '{"category":"evidence","summary":"tests.test_parser: Ran 23 tests, OK","blocking":false,"command":"python3 -m unittest tests.test_parser"}' >> "$AP_RUN_EVENTS"`

A rejected evidence line and its correction (each object is one line):

```json
{"category":"evidence","summary":"tests passed","blocking":false,"command":"python3 -m unittest\ndone"}
{"category":"evidence","summary":"tests passed","blocking":false,"command":"python3 -m unittest"}
```

The first is refused as `command_multiline`; a missing required key is `missing_key`. Evidence requires `blocking`, `category`, `command`, and `summary`. Other rejection codes include `summary_too_long` and `unknown_key`. `aa wait` reports counts in `events_rejected_reasons` and refused line numbers with reasons in `events_rejected_lines` (up to 20).

**Orchestrator rule:** `aa wait` surfaces accepted events in `events` and sets `blocked: true` whenever any accepted event has `blocking: true`. When `blocked: true`, hold landing until every blocking event is resolved (even if `status` is `ok`); a `scope` event never authorizes editing or landing extra paths on its own.
`worker_status` is the last valid `STATUS:` line of the report (`done`, `blocked`, `stale_premise`, `partial`, `needs_source`), else `blocked` when an event blocks; `blocked`, `stale_premise` and `needs_source` also set `blocked: true`. `attention` lists signals such as `no_status_line`, `worker_partial`, `events_rejected`, `snapshot_failed`, `no_evidence`, and `out_of_scope`; `evidence_events` counts accepted evidence events. `aa wait` truncates long reports (`report_truncated: true`); the full text is at `report_path`, or rerun with `--full-report`.

## Reading your limits

`$AP_RUN_STATUS` (`<worktree>/.ap-run/status.json`) is the supervisor's read-only view, rewritten atomically at spawn, every heartbeat and at stop; writing to it changes nothing.
Keys: `schema` (1); `updated_at` (epoch s); `elapsed_s` since the run started; `deadline_s` seconds left before the hard stop (never negative).
`ceiling`: `limit` tokens (null = no ceiling), `used` and `fraction` (null until usage is seen), `source`; `warning` is true once `used` reaches 80% of `limit`.
`no_signal_s`: the no-usage startup guard window (null if none); `silence`: the epoch your accepted `silence` event expires (null if none).
Choose intent from it: **quick** when `warning` is true or under 25% of `deadline_s` is left (`deadline_s < 0.25 * (elapsed_s + deadline_s)`): finish the smallest correct change and report. Otherwise **thorough**.
