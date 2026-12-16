> **Historical reference (pre-1.7 CLI):** This document covers the deprecated pre-1.7 CLI (`ap next`, `ap dispatch`, `ap land`, `ap review`, `ap reject`) and is retained for historical reference only. For the current CLI (`init`, `doctor`, `models`, `run`, `wait`, `record`, `status`, `stats`), see [`skills/orchestrate/SKILL.md`](../../skills/orchestrate/SKILL.md) and [`references/`](../../references/).

# Executors: measured facts (v1 spike, 2026-11-18)

Versions: Qwen Code `0.27.4` (Qwen Subscription auth), `agy` `1.5.9`, Codex CLI `0.162.1` (measured
2026-11-20, section 4b), Claude Code (current `claude` on
the host, model `claude-haiku-5-5` for tests). Every row is tagged:

- **measured**: observed on this machine on 2026-11-18.
- **source**: read from the installed Qwen Code bundle, not provoked.
- **documented-only**: from a vendor page, issue or forum post, with its URL. Never provoked: **no quota was
  burned to force a limit hit.**

C1 to C5 are the traps from spec §3. The C-numbers match.

## 1. SIGNALS table (copy into Task 6)

One line per executor and kind: `<executor> <kind> <python-regex>`. Kinds: `quota` (a limit hit),
`auth` (login lost), `busy` (capacity or overload: a busy server, not a used-up plan; no reset), `reset` (extracts the reset time; named group `reset`, plus `tz` where present).
Match against the concatenation of stdout and stderr. Apply with `re.search`.

```
qwen quota (?i)(used up your (weekly )?credits|insufficient_quota|free allocated quota exceeded|Quota exhausted:|Qwen OAuth quota exceeded)
qwen auth (?i)(login credentials are no longer valid|run /auth)
qwen busy (?i)(\b(?:429|503|529)\b[^\n]*(?:capacity|overloaded)|(?:capacity|overloaded)[^\n]*\b(?:429|503|529)\b)
qwen reset (?:expected to reset in |"reset_at"\s*:\s*")(?P<reset>\d+ days?(?: and \d+ hours?)?|\d+ hours?(?: and \d+ minutes?)?|\d+ minutes?|\d{4}-\d\d-\d\dT[^"\s]+)
agy quota (RESOURCE_EXHAUSTED|Individual quota reached|Resource has been exhausted)
agy auth (?i)(UNAUTHENTICATED|not logged in|run /login)
agy busy (MODEL_CAPACITY_EXHAUSTED|exhausted your capacity on this model)
agy reset Resets in (?P<reset>(?:\d+[dhms])+)
claude quota (?i)you[’']ve hit your (?:(?:session|weekly|opus|sonnet) )?limit|usage limit reached
claude auth (?i)(invalid api key|run /login|authentication_error|oauth token has expired)
claude busy overloaded_error
claude reset (?:resets|will reset at) (?P<reset>[^()"\\\n]+?)\s*(?:\((?P<tz>[A-Za-z_]+/[A-Za-z_]+)\)|["\\\n]|$)
codex quota You[’']ve hit your usage limit
codex auth (?i)(not logged in|codex login|invalid api key|incorrect api key|refresh token (?:was )?(?:expired|revoked|reused))
codex reset try again at (?P<reset>[^"\\\n]+?)\.?(?:["\\\n]|$)
```

Samples, one per line: `<executor>|<kind>|<expect>|<sample>`. `expect` is `match`, `nomatch`, or
`capture=<reset>[;tz=<zone>]`. In a sample, `\n` stands for a newline. A covering script parses both fenced
blocks and asserts every line; run it after any edit to either.

```
qwen|quota|match|You've used up your weekly credits. Your credits are expected to reset in 2 days and 5 hours. Please try again after the reset.
qwen|quota|match|429 {"code":"insufficient_quota","message":"Free allocated quota exceeded."}
qwen|busy|match|503 The server is overloaded, capacity exhausted. Please retry.
qwen|busy|nomatch|Your credits are expected to reset in 1 hour.
qwen|reset|capture=2026-11-30T10:00:00Z|{"code":"insufficient_quota","quota":{"member_type":"plus","reset_at": "2026-11-30T10:00:00Z"}}
qwen|auth|match|Your login credentials are no longer valid. Run /auth to sign in again.
qwen|reset|capture=2 days and 5 hours|Your credits are expected to reset in 2 days and 5 hours. Please
qwen|reset|capture=2 days|Your credits are expected to reset in 2 days. Please try again after the reset.
qwen|reset|capture=1 hour|Your credits are expected to reset in 1 hour.
qwen|reset|capture=1 hour and 30 minutes|Your credits are expected to reset in 1 hour and 30 minutes.
qwen|reset|capture=45 minutes|Your credits are expected to reset in 45 minutes.
agy|quota|match|agent executor error: RESOURCE_EXHAUSTED (code 429): Individual quota reached.
agy|quota|match|Resource has been exhausted (e.g. check quota).
agy|busy|match|MODEL_CAPACITY_EXHAUSTED: exhausted your capacity on this model
agy|quota|nomatch|MODEL_CAPACITY_EXHAUSTED
agy|reset|capture=53h16m34s|Contact your administrator to enable overages. Resets in 53h16m34s.
agy|reset|capture=52m35s|Individual quota reached. Resets in 52m35s.
agy|reset|capture=35s|Resource has been exhausted. Resets in 35s.
agy|reset|capture=3d4h1m2s|Individual quota reached. Resets in 3d4h1m2s.
claude|quota|match|You've hit your limit · resets 11pm (America/Anchorage)
claude|quota|match|You’ve hit your limit · resets 11pm (America/Anchorage)
claude|quota|match|You've hit your weekly limit · resets Mon 12:00am
claude|quota|match|Claude usage limit reached. Your limit will reset at 3pm
claude|quota|nomatch|429 {"type":"error","error":{"type":"rate_limit_error","message":"This request would exceed your account's rate limit."}}
claude|busy|match|{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}
claude|reset|capture=11pm;tz=America/Anchorage|You've hit your limit · resets 11pm (America/Anchorage)
claude|reset|capture=3:45pm|You've hit your session limit · resets 3:45pm
claude|reset|capture=Mon 12:00am|You've hit your weekly limit · resets Mon 12:00am
claude|reset|capture=11pm;tz=America/Anchorage|{"result":"You've hit your limit · resets 11pm (America/Anchorage)"}
claude|reset|capture=11pm;tz=America/Anchorage|You've hit your limit · resets 11pm (America/Anchorage)\nstderr: x
claude|reset|capture=3:45pm|{"result":"You've hit your session limit · resets 3:45pm"}
claude|reset|capture=3:45pm|{\"result\":\"... resets 3:45pm\"}
claude|reset|capture=Mon 12:00am|You've hit your weekly limit · resets Mon 12:00am\nstderr: x
claude|reset|capture=3pm|Claude usage limit reached. Your limit will reset at 3pm
codex|quota|match|You’ve hit your usage limit. Upgrade to Plus to continue using Codex (https://chatgpt.com/explore/plus), or try again at 8:17 PM.
codex|quota|match|You've hit your usage limit. Try again later.
codex|quota|nomatch|{"type":"error","status":429,"error":{"type":"rate_limit_exceeded","message":"Rate limit reached for requests."}}
codex|reset|capture=8:17 PM|You’ve hit your usage limit. Upgrade to Plus to continue using Codex (https://chatgpt.com/explore/plus), or try again at 8:17 PM.
codex|reset|capture=8:17 PM|{"type":"turn.failed","error":{"message":"You’ve hit your usage limit. Visit settings, or try again at 8:17 PM."}}
codex|reset|capture=Nov 21st, 2026 8:17 AM|You’ve hit your usage limit. Visit settings, or try again at Nov 21st, 2026 8:17 AM.
```

The older form `Claude usage limit reached. Your limit will reset at 3pm` **does** yield a capture (`3pm`, no `tz`),
because the regex also accepts `will reset at`. If a message matches `quota` but `reset` finds nothing, the
caller falls back to the unknown-reset path (spec §5.5: compute from the window anchor, else pause 6 h and
probe). The `claude` `reset` regex has no end anchor: it stops the capture at `(`, `"`, a backslash, a newline or
the end of the buffer, so JSON-wrapped and multi-line buffers work. Each `quota` and `reset` regex was run
against the samples above. The `auth`
rows for `agy` and `claude` are **unverified guesses**: no real auth-failure text was captured. Treat an
unmatched non-zero exit as `error`, never as `quota`. The `qwen` `reset` value is a **relative duration**
(`2 days and 5 hours`, `1 hour`), rounded up to whole hours; add it to the time the message was read. The
`claude` `reset` value is a wall-clock time in the named zone (`11pm`, `3:45pm`, `Mon 12:00am`), and may have
no `tz`.

Do not use a bare `429` as a quota signal. Qwen (`rate_limit`, `throttl`) and Claude (`rate_limit_error`) both
send 429 for transient throttling, which is not a window exhaustion.

## 2. `qwen`

**Invocation (measured).** From the worktree, under a supervisor:
`qwen -p <brief> -m <model> -o stream-json --approval-mode yolo`, with `QWEN_CODE_UNATTENDED_RETRY` unset.
Models: `qwen3.8-flash`, `qwen3.8-max`, `qwen4-max`. See the pilot project's notes for the
supervisor code.

**Traps (all measured).**
- C1: `default` mode hides write and shell tools but reports `success` with no denials. Use `yolo`; judge by disk.
- C2: `auto-edit` writes files, then stalls forever waiting for shell approval.
- C3: it never exits after the `result` event. It ignores `--max-wall-time`, SIGTERM and SIGALRM. The supervisor
  SIGKILLs the process group 5 s after `result` or at the deadline. The return code seen is -9.
- C4: no `timeout` on macOS; the watchdog is Python.
- C5: `yolo` is full user-level access (stderr warns `running headless with --yolo ... no sandbox`).
  One worktree per run; nothing private in the brief.
- New (measured): after `result` it fires a `managed-auto-memory-extractor` request (about 6k tokens), which
  a 5 s SIGKILL may cut off.

**Usage source (measured).**
- `qwen -p "/usage" -o json -m qwen3.8-flash` does **not** return quota. It returns the current session's
  counters locally, with no API call: `Session duration: 0s / Prompts: 1 / API requests: 0 / Tokens ...: 0`.
  The JSON array holds a `result` event with `usage.input_tokens: 0`, `num_turns: 0` and a `stats` object
  (`models: {}`, `tools`, `files`, `skills`). `/stats` returns the same; `/stats model` says
  `No model usage data yet.`; `/status` prints version, model and `Auth: Qwen Subscription`. There is no
  `usage` entry in the slash-command list.
- A real call's `result` event (stream-json) carries
  `usage: {input_tokens, output_tokens, cache_read_input_tokens, total_tokens}` and `duration_api_ms`, but
  **no `stats` field and no request count**. Example (`Reply with exactly: pong`): `input_tokens: 15161,
  output_tokens: 21`.
- **The usable source is a local log:** `~/.qwen/usage/token-usage-<YYYY-MM>.jsonl`, one line per API request,
  written live (it survives SIGKILL): `timestamp`, `localDate`, `sessionId`, `model`, `authType`
  (`qwen-subscription`), `source` (`main` or `managed-auto-memory-extractor`), `inputTokens`, `outputTokens`,
  `cachedTokens`, `thoughtsTokens`, `totalTokens`, `apiDurationMs`. Request count per window = line count by
  timestamp. `~/.qwen/usage_record.jsonl` is a per-session summary with per-model `requests`, but is written
  only on a clean exit, so killed runs never appear.
- No server-side remaining-quota figure is readable headless. Proactive `near` marking must be counted
  locally against a learned limit.

**Limit signal (source).** Wire forms in the installed 0.27.4 bundle:
HTTP 402 with `code: "insufficient_quota"` and `quota: {member_type, reset_at}` (`reset_at` is epoch seconds)
is the subscription path. HTTP 429 with `insufficient_quota` and `free allocated quota exceeded` is the old
free-tier path. Rendered: `You've used up your weekly credits. Your credits are expected to reset in 2 days
and 5 hours. Please try again after the reset.` (`lite`/`plus` plans append `You can wait or run /upgrade to
get more credits.`; a non-weekly plan says `You've used up your credits.`; ` (request_id: ...)` may follow).
Other prefixes: `Quota exhausted: `, `Qwen OAuth quota exceeded:`. Auth lost: `Your login credentials are no
longer valid. Run /auth to sign in again.`
Corroboration, documented-only: QwenLM/qwen-code issue #1742 (`Free allocated quota exceeded`) and PR #2458
(https://github.com/QwenLM/qwen-code/pull/2458: the check is 429 + `insufficient_quota` + that message);
Alibaba Coding Plan FAQ (https://www.alibabacloud.com/help/en/model-studio/coding-plan-faq) lists
`hour/week/month allocated quota exceeded`.
Exit code: **not observed** (C3; the supervisor sees -9). Whether the error appears as a stream `result` with
`is_error: true` or only on stderr is **unmeasured**.

**Reset format (source).** Relative duration, hour granularity, rounded up in the 0.27.4 bundle (no minutes form exists in 0.27.4; the section 1 regex also accepts `N minutes` and `N hours and M minutes`): `1 hour`, `N hours`, `1 day`, `N days`,
`N days and M hours` (recorded real hit, AP-188: `4 days and 20 hours`). Derived from `quota.reset_at` (epoch seconds).

**Quota sharing (source, medium confidence).** The message speaks of "your credits" for the account, never per
model, and the usage log has no per-model quota. Assume **one pool across all three Qwen models**. Windows are
5-hour and weekly (ModelStudio plan listing: "5-hour/weekly quotas"). Not provoked.

## 3. `agy`

**Invocation (measured by a pilot project).**
`agy -p <brief> --model <base>-<effort> --mode accept-edits --print-timeout <n>s --output-format json
--settings '{"permissions":{"allow":["write_file(*)","command(*)"]}}'`. It exits by itself (rc 0).
agy names one model id per effort, so ap sends the run's effort as the id suffix (the catalogue id's
suffix replaced, e.g. `gemini-4-neon-xhigh`) and **no `--effort` flag**. The `ap models ask` probe
sends the catalogue id the same way.

**Traps.** C5: `status: "SUCCESS"` is returned with every write denied; check `denied_actions`, then the disk.
`--sandbox` does not contain it; use a worktree. Never run alongside a gate (`F25.22`).

**Usage source (measured, free, zero tokens).** `agy -p "/usage" --model gemini-3.8-flash-low --output-format
json` returns in under a second with `num_turns: 0`, `usage.total_tokens: 0`, and a **structured
`command.data.groups[]`**. Each group has `buckets[]` with `id`, `window` (`5h` or `weekly`),
`remaining_fraction` (0 to 1) and `reset_time` (ISO-8601 UTC). The `response` field holds a TSV rendering.
Observed 2026-11-18:

| Group | Models | Bucket | remaining | reset_time |
|---|---|---|---|---|
| Gemini Models | Gemini 4 Hydrogen, Gemini 3.8 Flash | `gemini-weekly` | 0.0604 | 2026-11-21T22:11:49Z |
| Gemini Models | (same) | `gemini-5h` | 1.0 | 2026-11-18T04:14:10Z |
| Claude and GPT models | Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B | `3p-weekly` | 0.992 | 2026-11-23T01:42:52Z |
| Claude and GPT models | (same) | `3p-5h` | 1.0 | 2026-11-18T04:14:10Z |
| Gemini 4 Argon | Gemini 4 Argon | `gemini-argon-wtu-weekly` | 1.0 | 2026-11-24T23:14:10Z |

**Finding for routing:** the Gemini weekly bucket stood at about 6% remaining at spike time. `gemini-3.8-flash`
and `gemini-4-hydrogen` are nearly exhausted for the week; `gemini-4-argon` and the Claude/GPT group are open.
(`reset_time` for the 5h buckets was in the past relative to the call; read `remaining_fraction`, and treat a
past `reset_time` as "already reset".)

**Limit signal (documented-only).**
- `RESOURCE_EXHAUSTED` with HTTP 429, generic text `Resource has been exhausted (e.g. check quota).`, no reset:
  https://discuss.ai.google.dev/t/antigravity-is-returning-http-429-resource-exhausted-errors-even-though-users-still-appear-to-have-quota-available/182413
- With a reset: `agent executor error: RESOURCE_EXHAUSTED (code 429): Individual quota reached. Contact your
  administrator to enable overages. Resets in 53h16m34s.` Forum report found by search; thread URL not
  confirmed.
- Timer variant `You have exhausted your capacity on this model. Your quota will reset after ...`, and
  `MODEL_CAPACITY_EXHAUSTED`: https://agentpedia.codes/blog/agy-cli-errors-troubleshooting (unofficial).
- Several reports show the 429 while quota still shows as available (a false lockout; `/logout` then `/login`
  is the folk fix). A `RESOURCE_EXHAUSTED` is therefore a **signal to cross-check with `/usage`**, not proof:
  if `/usage` shows `remaining_fraction > 0` for the model's group, class it `error`, not `quota`.
- Exit code: **not observed**. `status` was `SUCCESS` with rc 0 in the no-permission case; expect the same
  masking for quota, so read `response` and stderr text.

**Reset format.** `Resets in 53h16m34s` (relative, in the error text); ISO-8601 UTC in `/usage`.

**Quota sharing (measured/documented).** Per **model group**, not per model and not per account. Within a group
"models share a weekly limit and a five-hour limit". Groups: Gemini (Hydrogen, 3.8 Flash), Claude and GPT, and
Gemini 4 Argon (separate on Pro plans). Source: https://antigravity.google/docs/cli/commands/usage and the
`/usage` output above. Quota is consumed in proportion to token cost.

## 4. `claude`

Builder invocations use project and local settings only, excluding user settings including any
`apiKeyHelper` or `env` in `~/.claude/settings.json`. They use strict MCP configuration and
load `.mcp.json` when it is a file in the child working directory.

**Invocation.** `claude -p <brief> --model <haiku|sonnet|opus> --output-format stream-json --verbose
--permission-mode bypassPermissions --setting-sources project,local --strict-mcp-config
[--mcp-config .mcp.json]`, with the executor agent definition via `--agent <name>` (§ below).
`bypassPermissions` is the owner's ruling at the final review (I7): without a mode, `-p` on a default install denies
Edit, Write and Bash, so every run would be a no-diff. A claude executor therefore has full user-level access, like
qwen (`yolo`) and agy, isolated only by its external worktree; verify judges what reached the disk.

**Agent definitions headless (measured).**
- The flag is **`--agent <name>`**. A project agent in `.claude/agents/` (here `f-implementer`) is applied in
  `-p` mode when run from the worktree.
- Positive and control, same prompt `Reply with only the name of the agent definition you are running as, or
  NONE.` and `--model haiku`: with `--agent f-implementer` the reply was `f-implementer` (result `success`,
  `claude-haiku-5-5`); without `--agent` it was `NONE`.
- `--agent no-such-agent` fails fast, rc 1, stderr `--agent 'no-such-agent' not found. Available agents:
  claude, Explore, f-implementer, f-investigator, general-purpose, ...`. So a missing definition is
  detectable and is not silently ignored.
- `--agents <json-or-file>` defines ad-hoc agents (with `--print`, a file path is allowed); it is the way to
  inject a definition for a repo that does not carry one. *Untested.*
- `--model haiku` is honoured over the definition's `model: sonnet` (the call ran on `claude-haiku-5-5`).

**Traps.** Startup is slow and variable: 38 s time-to-first-token on the first call, and a later
`stream-json --verbose` call did not emit a `result` within 100 s (a second printed nothing). Always give `claude -p` a deadline, kill
the process group, and judge by disk. The spike killed its own stragglers; none remain.

**Usage source.**
- **Measured 2026-11-20, free, zero turns:** `claude -p "/usage" --output-format json` returns a
  result with `local_command: "usage"`, `num_turns: 0` and `total_cost_usd: 0`.
  The `result` text reports the plan percentages and reset times,
  for example `Current week (all models): 11% used · resets Nov 24 at 8pm
  (Australia/Melbourne)`. Model-specific weekly lines and a session line use the same
  `N% used · resets ... (<IANA zone>)` form. ap accepts only the zero-turn local-command shape,
  parses the reset in its stated zone, and leaves any changed or unrecognised line unknown.
  The probe has a 10 s timeout and is cached for 10 minutes. It runs from `ap status`,
  `ap doctor`, and the task-opening path used by `ap plan --next`, `ap build` and automatic
  dispatch after landing. A probe reading replaces a stream reading for the same window
  only when it is newer.
- **Also measured and useful:** stream-json carries a `rate_limit_event` before the result:
  `{"type":"rate_limit_event","rate_limit_info":{"status":"allowed","resetsAt":1795510800,"rateLimitType":
  "seven_day","overageStatus":"rejected","overageDisabledReason":"org_level_disabled","isUsingOverage":false,
  "unifiedWindows":{"seven_day":{"utilization":0.12,"resetsAt":1795510800,"status":"allowed"}}}}`.
  `utilization` is the fraction of the window used and `resetsAt` is epoch seconds. This is a **proactive
  usage source for Claude**, free with every run. Only the `seven_day` window was present on the observed
  runs; whether a five-hour window appears when it is the binding one is **unmeasured** (probably, by the
  `unifiedWindows` name). `status` was `allowed`; the hit value is expected to be `rejected` (**inferred**).
- The `result` event carries `total_cost_usd`, `usage`, `modelUsage` per model, `is_error`, `api_error_status`
  and `terminal_reason` (`completed` on success).

**Limit signal (documented-only).**
- Text: `You've hit your limit · resets 11pm (America/Anchorage)` (https://github.com/anthropics/claude-code/issues/19472).
  Variants in guides and issues: `You've hit your session limit · resets 3:45pm`, `You've hit your weekly
  limit · resets Mon 12:00am`, and the older `Claude usage limit reached. Your limit will reset at 3pm`
  (https://github.com/anthropics/claude-code/issues/9236).
- Headless reports it as `You've hit your session limit` (issue 86272, an account-at-11% false positive, so
  confirm with `rate_limit_event.utilization` before classing as `quota`):
  https://claudeissues.com/issue/86272-headless-claude-p-reports-youve-hit-your-session-limit-while-the-account-is-at-1
  and non-interactive false positive 84690 on the same site.
- Raw API 429 (transient, **not** a window hit): `{"type":"error","error":{"type":"rate_limit_error","message":
  "This request would exceed your account's rate limit. Please try again later."}}`.
- Exit code and the exact `-p` JSON for a limit hit (`is_error`, `result` text, `api_error_status`) are
  **unmeasured**; no source documents them. Expect `is_error: true` and the message in `result`.

**Reset format.** `/usage` gives `<Mon D> at <12-hour time> (<IANA zone>)` for weekly windows;
a session line may omit the date. Limit-hit text gives `resets <12-hour time>` plus an IANA zone
in parentheses for session limits, and `resets <Dow> <time>` for weekly, observed without a zone.
Parse in the stated zone, falling back to the local zone for limit-hit text without one. The
5-hour window is rolling from the first request.

**Quota sharing (documented-only).** Interactive, `-p` and resumed sessions share one pool per account plan
(sendy-hq write-up and the issues above). The plan has a 5-hour and a weekly window, and Opus and Sonnet may
carry their own weekly meter (`you've hit your opus limit` appears in guides, hence the regex). The
orchestrator's own session draws from the same pool, so executor calls reduce the orchestrator's headroom.

## 4a. Credential strip and `keep_env`

Every executor starts from the orchestrator's environment with credential-like names removed: any name
containing `TOKEN`, `KEY`, `SECRET`, `PASSWORD` or `CREDENTIAL` (case-insensitive). The removed names are
logged, never their values.

- **Claude's keep-list** (`CLAUDE_KEEP_ENV` in `agent_pipeline/executors.py`) restores what Claude's own auth
  needs: the `ANTHROPIC_*` and `CLAUDE_CODE_*` prefixes; the Bedrock keys `AWS_ACCESS_KEY_ID`,
  `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` and `AWS_BEARER_TOKEN_BEDROCK`; `GOOGLE_APPLICATION_CREDENTIALS`;
  and, by exact name for EKS web identity and container credentials, `AWS_WEB_IDENTITY_TOKEN_FILE`,
  `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI`, `AWS_CONTAINER_CREDENTIALS_FULL_URI`,
  `AWS_CONTAINER_AUTHORIZATION_TOKEN` and `AWS_SHARED_CREDENTIALS_FILE`.
- The keep-list is narrow on purpose. It never keeps an `AWS_*` or `GOOGLE_*` prefix, so `AWS_FOO_KEY` and
  `GOOGLE_API_KEY` are stripped.
- **`[executors] keep_env`** in `.agent-pipeline.toml` is the escape hatch for other setups, such as Vertex
  access-token variables or Azure Foundry. List the exact names, or a `PREFIX_*` for a prefix match. Keep the
  list to what the executor needs.

## 4b. `codex` (OpenAI Codex CLI, AP-172)

Codex CLI `0.162.1`, installed and logged in on this host (`~/.codex/auth.json`, ChatGPT login). Measured
2026-11-20 unless tagged otherwise.

**Invocation (measured).** `codex exec --json --sandbox workspace-write -C . -m <model> <brief text>`. The
supervisor starts the process with cwd set to the worktree and stdin on `/dev/null`, so `-C .` is the worktree.
`--full-auto` is removed from this version; do not use it. Without stdin on `/dev/null`, codex prints
`Reading additional input from stdin...` to stderr and waits. It exits by itself.

**Auth.** The default is the saved ChatGPT login: `ExecSpec.keep_env` is empty and the credential strip still
applies, so a `CODEX_API_KEY` or `OPENAI_API_KEY` in the orchestrator's environment is **not** passed on. API-key
mode is opt-in through one named entry in `[executors] keep_env` (for example `["CODEX_API_KEY"]`; owner ruling
2026-11-20).

**Stream (measured).** One JSON object per line on stdout:
`thread.started {thread_id}` (the session id), `turn.started`, `item.started` and `item.completed` (item types
include `agent_message {text}`, `command_execution`, and `error`, a non-fatal warning such as unknown model
metadata), `error {message}`, `turn.failed {error: {message}}` and `turn.completed {usage}`. The failure
path was recorded from real runs (an unsupported model, and a real usage-limit hit; the parser tests carry
both as fixtures). The success path was measured by a live run on 2026-11-20 (run AP-192-88e469ee): it exited `0`
after 94 s, `thread.started` carried the session id (`thread_id`), and `turn.completed.usage` was
`{input_tokens, cached_input_tokens, output_tokens, reasoning_output_tokens}`. The success fixture in
`tests/test_executors.py` follows the documented shape (https://learn.chatgpt.com/docs/non-interactive-mode.md),
which that run matched. The parser maps it into the shape `metrics.normalise_usage` reads: `input_tokens` is
`input - cached_input` (codex's input counts the cached share, like qwen's; never negative),
`cache_read_input_tokens` is `cached_input`, `output_tokens` is kept whole (it already counts the reasoning
share) and `reasoning_output_tokens` rides along for information. The report is the last `agent_message` text.
**The codex quota unit (AP-193).** codex's JSON reports usage but no request count, so there is no request to
count. The quota book counts **one unit per completed turn** (one `turn.completed` event) and records that for the
`codex` account; a run with no completed turn (only a `turn.failed`) counts 1. The unit is a turn, not an API
request, so `usage_norm.requests` stays unmeasured (None) and the book's `limit` for `codex` is in turns. This is
what lets the book mark codex `near`.

**Exit code on failure (measured).** `1`, for both a `turn.failed` caused by an unsupported model
(`-m no-such-model-xyz`: `The 'no-such-model-xyz' model is not supported when using Codex with a ChatGPT
account`, `model_not_found`) and a usage-limit hit. In both runs an `error` event came first and `turn.failed`
carried the same message, so the two are folded into one raw line for the classifier. A bare `error` event is not
treated as a failure on its own (codex may emit one as a retry notice); only `turn.failed` sets `is_error`.

**Limit signal (measured).** A real hit on 2026-11-20, `turn.failed`, exit 1, no `turn.completed`:
`You’ve hit your usage limit. Upgrade to Plus to continue using Codex (https://chatgpt.com/explore/plus), or try
again at 8:17 PM.` The apostrophe is the curly U+2019; the quota regex accepts the straight one too. The
hint reads "Upgrade to Plus", so the login on this host was on a plan with no usage left when it was hit; the
wording of the hint is expected to differ by plan, the `try again at` tail is the part the regexes rely on. Named by
docs/archive/design/2026-11-20-provider-research.md as the source of the wording, not read for this item: `https://github.com/openai/codex/blob/main/codex-rs/protocol/src/error.rs`.

**Reset format (measured).** `try again at <time>`: a bare 12-hour clock time with **no date and no zone**
(`8:17 PM`). It is parsed in the host's local zone, the same zone codex used to render it, as the next such time
strictly after now (`quota.parse_reset` with no `tz`). A dated form (`Nov 21st, 2026 8:17 AM`) is expected for
long windows (**documented-only**). `executors.classify` turns it into an ISO-8601 stamp with the host's UTC
offset (`2026-11-21T08:17+00:00`, built in the local zone), which `quota.parse_reset` reads through its ISO path,
so a reset two days out is two days out. A dated reset with no year takes the next such date; text that does not
parse is left as captured and the quota book falls back to its own default.

**Opt-in (owner ruling 2026-11-20).** `codex` is a known executor but not in the default `[executors] enabled`
list (`config.DEFAULT_EXECUTORS`): provider choice is the developer's, so it is routed only when a project lists it
(`enabled = ["qwen", "agy", "claude", "codex"]`). It has no default draw-down rank: rank it
yourself with `[accounts.codex] drawdown` if you want it drawn on after the free pools.

**Sandbox root (pinned by test).** The argv carries `-C .`, and the supervisor starts the process with cwd set
to the worktree (`tests.test_executors.CodexCwdTests` asserts both), so the sandbox root is the worktree.

**Quota sharing (documented-only).** One ChatGPT plan pool for every model, with its own short and weekly
windows; the orchestrator's own ChatGPT use draws from the same pool. The account is `codex`, one pool for all
catalogue entries.

**Unmeasured.** The live run above did not exercise these, and nobody has measured them since; the answers
belong in this section when someone does:
- Whether `workspace-write` allows `git add` and `git commit` in a linked worktree. A linked worktree's `.git`
  is a pointer file (`gitdir: <main repo>/.git/worktrees/<name>`), so the real git dir is outside the worktree
  and, by the sandbox's definition (cwd plus tmp), outside the writable roots. **Expected: commits and index
  writes fail.** That is harmless here: the executor protocol forbids `git commit`, and the orchestrator
  snapshots the diff. A `git status` and `git diff` only need to read.
- Whether network-off breaks an item's verify command. `workspace-write` has network off by default, so a
  verify command that needs the network (a package install, an HTTP call) fails inside the sandbox; the
  orchestrator's own re-run of the verify command is outside it. A python `unittest` command does not need the
  network. **Expected: no effect on stdlib test commands; they fail on commands that fetch.**
- Concurrency: 2, the same as every other executor (`ExecSpec.max_concurrent`). Not load-tested; the plan's own
  rate limit is the real bound.

## 4c. Claude-compatible provider profiles (AP-170)

Some providers (Kimi, GLM, MiniMax, DeepSeek among them) expose an Anthropic-compatible endpoint that Claude
Code can drive. A project adds one by config rather than by a new CLI: each `[profiles.<name>]` table becomes
the executor `claude-<name>`, which runs the `claude` CLI with section 4's argv, stream parser and usage
handling, against that provider.

```toml
[profiles.example]                # a neutral example; real provider values belong to provider items
base_url = "https://provider.example/anthropic"   # required: ANTHROPIC_BASE_URL
key_env = "EXAMPLE_API_KEY"       # required: the variable holding this provider's key
key_as = "ANTHROPIC_API_KEY"      # required: ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN
model = "example-model"           # required: every model variable is set to this
small_model = "example-small"     # optional: ANTHROPIC_SMALL_FAST_MODEL (default: model)
context_tokens = 128000           # optional, recorded for routing; not passed to the CLI
effort = "high"                   # optional (low..max), recorded for routing; not passed to the CLI
max_concurrent = 1                # optional, default 1
account = "claude-example"        # optional quota account, default the executor name
signals = { quota = "(?i)quota exceeded", reset = "retry after (?P<reset>\\d+ hours?)" }
```

**Key.** `key_env` names the provider's own variable; an `ANTHROPIC_*` or `CLAUDE_*` name is a config error (a
profile never uses the orchestrator's Anthropic credentials, owner ruling). When `key_env` is unset or empty
the run fails before anything is spawned: outcome `auth`, and the `end` event carries `missing_env` (the
variable's name, never a value). There is no fallback to any other credential: with the base URL set, Claude
Code would otherwise find the keychain login or an `apiKeyHelper` and send it to the provider.

**Child environment.** The credential strip (section 4a) keeps exactly `[key_env]` for a profile, never
`CLAUDE_KEEP_ENV`: its `ANTHROPIC_*` and `CLAUDE_CODE_*` prefixes would hand the orchestrator's own Claude
credentials to another provider. After the strip the supervisor sets `ANTHROPIC_BASE_URL`; copies the value of
`key_env` under `key_as`; unsets `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN`
unless one is the profile's own key (even if `[executors] keep_env` kept it); unsets every Anthropic access
switch (`CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `CLAUDE_CODE_USE_FOUNDRY`,
`ANTHROPIC_BEDROCK_BASE_URL`, `ANTHROPIC_VERTEX_PROJECT_ID`, `ANTHROPIC_CUSTOM_HEADERS`, and any other ambient
`ANTHROPIC_*` or `CLAUDE_CODE_USE_*` name the profile does not set itself); and sets `ANTHROPIC_MODEL`,
`ANTHROPIC_DEFAULT_OPUS_MODEL`, `ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_HAIKU_MODEL`,
`ANTHROPIC_DEFAULT_FABLE_MODEL` and `CLAUDE_CODE_SUBAGENT_MODEL` to `model`, so no request falls through to a
Claude model id. `CLAUDE_CONFIG_DIR` is `<state dir>/profiles/<name>/claude-config`: the profile shares no
login or settings with the orchestrator's Claude.

**Signals.** `signals` may declare `quota`, `auth` and `reset` (the reset regex needs a `(?P<reset>...)`
group); a kind not declared uses the `claude` row of section 1. The provider's real limit and auth texts are
unmeasured until a provider item records them.

**Quota.** Providers send no `rate_limit_event`, so nothing measures the window. The quota book counts
requests locally against the profile's account, and `near` works only from a declared limit:
`[quota.claude-example] windows = ["5h"]` with `limits = { "5h" = 500 }`.

**Where the work goes.** Briefs and code go to whichever provider the developer connects. The choice of
provider is the developer's (owner ruling 2026-11-20); `ap` sends nothing to a profile unless the project
declares it.

**Routing and dispatch.** A profile is opt-in like codex: add `claude-<name>` to `[executors] enabled`. It is not
in the model catalogue, so scored routing never picks it; route to it with a manual override
(`[routing] light = [["claude-example", "example-model"]]`) or one dispatch with
`ap build ID --route claude-example/example-model`. Its only model is the profile's `model` (any other is
refused, and the argv always names it). It is an external executor: pinned items never go to it, its worktree
is the sparse `never_send` checkout, and it has its own `max_concurrent` and quota account.

### 4c.1 Kimi K3.1 Pro profile (AP-171)

This repo declares `[profiles.kimi]` in `.agent-pipeline.toml` and enables `claude-kimi`: `base_url`
`https://api.kimi.com/coding/`, `key_env` `KIMI_API_KEY`, `key_as` `ANTHROPIC_API_KEY`, model `k3.1-pro`,
`max_concurrent` 1. Thinking is on (Claude Code's default; the profile passes no switch). One named key per
profile (owner ruling 2026-11-20).

Tags: **measured** is observed on this machine; **documented-only** comes from Kimi's error reference and has
not been seen here.

| Fact | Tag |
|---|---|
| The Kimi Code key works against `https://api.kimi.com/coding/`: `GET /v1/models` returns 200 with `kimi-for-coding`, `kimi-for-coding-highspeed`, `k3-256k`, `k3.1-pro-highspeed`, `k3`, `k3.1-pro` (2026-11-20) | measured |
| `api.kimi.ai` returns 403 for this key | measured |
| Quota texts: `You've reached your 5-hour usage limit`, `weekly (7-day)`, `monthly usage limit` (the profile's `quota` signal), `concurrent request limit` (its `busy` signal) | documented-only |
| `engine is currently overloaded` is an overload, not a quota pause: it is left out of `quota` and classifies as `busy` | documented-only |
| Stream shape, exit codes and error text of a `claude -p` run against Kimi | unmeasured: the live smoke run |

**Live smoke run (pending).** Executors may not call providers, so the orchestrator runs it after landing: one
`ap build --route claude-kimi/k3.1-pro` item that edits a file in a worktree and passes verify. Its stream
shape, exit code and any error text are recorded here, tagged measured. Quota is never provoked: the limit texts
above stay documented-only until a real hit is logged.

## 4d. `ap models check`: the catalogue against what each provider offers (AP-198)

Read-only; sends no prompt. For each enabled executor it asks the provider what it offers and compares that
with the catalogue (`models.toml`): `new` (offered, not catalogued), `missing` (catalogued, not offered) and
`unknown` (could not ask, with the reason; never guessed). Exit 0 in sync, 1 on drift, 2 on error. Each probe
has a 5 s timeout.

| Executor | Source | Notes |
|---|---|---|
| `agy` | `agy models` | tab-separated `<id>\t<name>`; effort variants are one family; skips `claude-*`, `gpt-oss-*` and orchestrator ids |
| `codex` | `codex debug models` | JSON; only `visibility == "list"` |
| `claude-<profile>` | `GET <base_url>/v1/models` | the profile's own key; a rejected key is `unknown`; the key goes in `x-api-key` or `Authorization: Bearer` per `key_as`, a redirect is refused (never followed with the key) and the key is never printed |
| `claude` | https://models.dev/api.json | no key; labelled `models.dev (may lag)` |
| `qwen` | none | reported once as `unknown (no listing the qwen CLI offers)` and never adds models: models.dev's Alibaba list is the API catalogue, not what the qwen CLI offers (52 false `new` entries measured 2026-11-20) |

`claude` catalogue ids are aliases (`opus`), matched inside the full ids models.dev lists. `ap doctor` runs
the same check inside a 10 s soft total budget (each probe gets what is left, but an HTTP probe's timeout
is per socket operation, so a slow server can overrun it a little) and prints one `note:` line on drift; never a failure.
`AP_MODELS_CHECK=off` skips it, and `AP_MODELS_DEV_URL` points it at another copy of the catalogue.

### `ap models refresh` (AP-201)

Writes `<state home>/models.refreshed.toml` (atomically: temp file, then `os.replace`), the overlay that
`load_catalogue` layers between the shipped file and your `models.toml`. It never edits either of those. It
prints a plain summary (new, retired, prices changed, unknown) and exits 0, or 2 on error (a bad config or
catalogue, or no source reachable at all, in which case nothing is written).

- **Sources.** The `check` listings (`agy models`, `codex debug models`, the profile's `/v1/models`, models.dev for
  `claude`) say what is offered; one keyless request to https://models.dev/api.json (15 s timeout) adds price, limits,
  facts and release date. Kimi's own `/v1/models` adds its `display_name` (written as a comment above the row),
  context limit, input modalities and reasoning efforts. qwen is `unknown` and never adds models, as in `check`.
  Text from a provider is collapsed to one safe line (control characters and newlines removed, 80 characters at
  most) before it is written, so nothing in a reply can add a table or a key to the overlay.
- **Per model** (catalogued or offered): `price` (+ `price_source`, `price_fetched`), `limits = { context, output }`,
  `released`, `offered`, and `tags.facts`: `vision` (image input), `reasoning`, `tools`, `long-context` (>= 500K),
  and a cost band `cost-high` / `cost-mid` / `cost-low` (top / middle / bottom third by output price within the
  executor). The shipped `purpose` tags are carried over.
- **New models** are added to the overlay; `ap models ask` records advisory self-described tags, which routing does not read.

**Objective.** ap looks for the sweet spot of model, effort, cost and task: each model is called on for the job ap is confident it is set up to deliver. The cheapest model that clears a fixed quality bar is not the goal.

Each model is stored as market facts (access, price, windows, context, efforts and `aliases`) and use facts (where it can be used); ap measures performance from its own results. `ap models list` shows three groups: **How it goes to market**, **How we can use it**, and **How it performed (measured by ap)**. Aliases connect earlier model IDs to their current row so their history follows the model. `ap models map` is planned to show model choices by task; it is not available in this version.

The hand-set `tier`, `speed`, `classes`, `opt_in`, quality bar, `[models] allow_metered` and shipped role rows are retired; a user model file that still sets retired model fields warns once when loaded. Reviewers are chosen by measured catch rate, and `[roles] orchestrator` sets the driver.

Builder routing opens every size to every eligible model. The only size-based drop is context: for a known limit, ap budgets 20,000 tokens plus one token per three bytes of listed files and drops a model if that exceeds 60% of its context window. Other hard rules still apply, including disabled models and unavailable accounts. The two effort arms are the size's base effort and a higher effort where available (standard has one); selection uses the base arm.

Confidence is formed from scored results in layers: task kind, then model, then effort band, with sparse results drawn toward their broader pool. A model with fewer than five results on a kind has its prior moved toward items matching its price band, fading with each result: heavy matches the top third by output price of the provider’s models switched on for building, standard the middle, and light the bottom; models tagged `frontier` take no band. A refreshed cost fact tag takes precedence over the price ranking. Its band shows the uncertainty around the estimate. At pick time ap samples each candidate's confidence; `[routing] explore_every = 0` turns sampling off and uses the mean.

The safety floor requires `[routing] risky_min_results` measured risky results (default 5) for heavy, protected or risky work, when a qualified candidate is available. The unmeasured cap limits models with fewer than `[routing] unmeasured_min_results` results on the kind (default 5) to one in `[routing] unmeasured_one_in` starts (default 5); zero turns the cap off.

The plan allowance cost estimates a run's share of the binding window, its room per hour until reset, and the plan fee; metered accounts use list price. As a flat plan's use runs ahead of its window, pacing raises the price of its remaining allowance; room that resets soon costs less.

The value score is P(first pass) × item value − allowance cost − review cost − `wall_rate` × wall time. `[routing] select = "value"` is the default; `[routing.value]` sets landed item values (light 1, standard 3, heavy 8 plan dollars) and `[routing] wall_rate` defaults to 1 plan dollar per hour. The old `select = "lens"` and `select = "cost"` selectors and their tables are rejected. A manual `[routing]` order or `ap build --route` overrides selection.

```toml
# [routing]
# select = "value"
# wall_rate = 1.0
# explore_every = 5
# [routing.value]
# light = 1.0
# standard = 3.0
# heavy = 8.0
```

## 4e. `[verify] affected`: tests that import a changed file (AP-218)

Verify runs the item's verify command first, then, unless `[verify] affected = false`, one
`python3 -m unittest <module>` per affected module in the worktree.

- **What is affected.** A `tests/` (or scanned package) module that imports a changed `.py` file by `import X`,
  `import pkg.X`, `from pkg import X`, `from pkg.X import ...` or a same-directory relative form. Only files whose
  name starts with `test` or ends in `_test` run.
- **Unittest only.** A module is selected when a class in it reaches a base whose name ends in `TestCase`, or it
  defines `load_tests`. The base may be in the same file or imported from another `tests` module, through any number of
  levels (`class A(Mid)` where `Mid(Base)` and `Base(unittest.TestCase)` live in other files). This is resolved from the
  source with `ast`; no module is imported or executed, and an inheritance cycle ends that branch. Pytest function-only
  modules are never selected.
- **Skipped when already run.** A module named in the verify command, or matched by a `unittest discover` in it, is not
  run twice.
- **Shared deadline.** The modules share one time budget (the command timeout, counted from the first). Each gets what
  is left; when it runs out the module that was running is reported `(timed out)` and the rest are not started.
- **Turn it off.** `[verify]` `affected = false` in `.agent-pipeline.toml` (it must be a boolean).

## 4f. Dispatch after landing

After a successful landing, `ap land` lists the items freed by a completed dependency
or a cleared file overlap under `now ready:`, with their route or the reason they cannot run.
Use `ap land --dispatch-next` or set `dispatch_on_land = true` under `[policy]` in
`.agent-pipeline.toml` to start eligible items in `ap plan --next` order up to the available
in-flight slots under `[policy] wip`. Each dispatch prints its run ID.

## Driving ap from any model (AP-252)

The driver is whichever client calls `ap`; no particular model or context window is assumed. The
five-line loop is:

1. Run `ap plan --next` and dispatch the first routable item with `ap build <ID>`.
2. Run one background `ap wait --next`; read its one JSON line and follow `next`.
3. For `review`, get the reviewer from `ap models roles` / `ap models roles reviewer --run <id>`, then record `ap review`.
4. For `land`, run `ap land --approved`; for `reject`, run `ap reject` with the reviewer's notes.
5. Follow `release`, `dispatch`, `ask-owner`, or `none`; after acting, return to step 1.

The complete `next` vocabulary is `review`, `land`, `reject`, `release`, `dispatch`, `ask-owner`,
and `none`. `agent_pipeline.driver.CONTRACT` is the source of this table:

| Command | Allowed exit codes | Output contract |
|---|---|---|
| `next` | 0, 1, 2 | Prose; `ap:` diagnostic on failure |
| `dispatch` | 0, 1, 2 | Prose; `ap:` diagnostic on failure |
| `wait --next` | 0, 1, 2, 3 | One JSON line on a result (0, 1) or idle (3); usage refusal (2) prints an `error:` diagnostic |
| `land --approved` | 0, 1, 2 | Prose; `ap:` or `failure:` diagnostic on failure |
| `review` | 0, 1, 2 | Prose; `ap:` diagnostic on failure |
| `reject` | 0, 1, 2 | Prose; `ap:` diagnostic on failure |

For `wait --next`, every JSON object has `next`. A finished run also has `run_id`, `item`,
`outcome`, `verify`, `diff_lines`, `failures`, `review`, and `reviewer`; a landing result has
`run_id`, `item`, and `outcome`. Idle exit 3 means dispatch if `next` is `dispatch`, otherwise stop
or handle the named blocker. The other commands retain their existing prose output: their exit
codes are pinned so a change cannot silently alter the loop, not a promise that they emit JSON.

## 4g. The driver's context budget and compact signal (AP-247, AP-399, AP-400, AP-401, AP-463)

`[policy] driver_context_k` (an integer of at least 20, default 150, in thousands of tokens)
is a budget for the driver: the session that calls `ap`. When the last call of the newest
Claude Code transcript used more context than that, the driver is over budget and `ap` says
whether compacting now is safe. The exit codes and the existing stdout fields of the commands do
not change, `ap wait` stays one JSON line, and no command refuses work over the budget. No
transcript (or an unreadable one) means no signal.

**The two signals.** Over budget, the signal is one of two readings:

- `*OK to compact*`: no landing is running or open, the main tree has no tracked edits, no
  worktree outside ap's own runs has tracked edits or commits off trunk, trunk is not ahead of its upstream,
  and no sub-agent call is waiting for its result.
- `**Do not compact yet, wait for compact signal**` with the reason in brackets, for example
  `(landing running or open)`, `(main tree has tracked edits)` or `(sub-agent call has no
  matching tool result)`. Wait, then check again.

**When it prints.** The signal is printed on stderr as `ap: context <N>k of <budget>k: <signal>`
by `ap status` and `ap wait`, and again only when it changes (for example from wait to OK).
It is not repeated on every call. Under the budget the signal is cleared.

**Status line and wait keys.** While over budget and for non-`--json` output, `ap status` ends
with a line `CONTEXT <N>k of <budget>k` followed by `OK to compact` or `Do not compact yet
(<reason>)`; under budget, or with `--json`, no CONTEXT line is added. `ap wait` prints JSON, and
while over budget it adds the keys `compact` (`ok` or `wait`) and `compact_reason` (the reason,
or null when ok).

## 4h. Where account facts live (AP-311)

An account's facts (its plan, its window limits and its orchestrator reserve) belong to the user, not the project: teammates on one repo have different plans. `load_config` reads them from the per-machine file `<state home>/accounts.toml` (`$AP_STATE_HOME/accounts.toml`, else `~/.local/state/agent-pipeline/accounts.toml`, the state home that `models.refreshed.toml` also uses) and layers the project's own `[quota.<account>]` and `[accounts.<account>]` tables in `.agent-pipeline.toml` over it key by key: a key the project sets wins, a key only the user file sets applies, `limits` is layered per window, and an absent file changes nothing. The file holds `[quota.<account>]` tables in the project file's shape (`windows`, `limits`, `reserve_for_orchestrator`, `reserve_at`) and `[accounts.<account>]` tables with an optional `plan = "<text>"`; other tables and keys are ignored, so a newer file still loads. The result is `Config.quota` (the same `QuotaCfg` that routing and the quota book already read, so neither changes) and `Config.accounts` (`AccountCfg.plan`, recorded only). A file that cannot be read, is not TOML, or holds a bad value raises `ConfigError` naming the file, even where the project file overrides the bad value. `drawdown` and `plan_usd_month` do not move: they stay in `[accounts.<name>]` of the user's `models.toml` (`$AP_CONFIG_HOME`).

## 4i. How usage and reset times are shown (AP-548)

Owner-facing reports format every consumed window as a whole percent used (`0%`–`100%`) of its period in the order 5-hour, daily, weekly, monthly, then any other name (`agent_pipeline/reporting/when.py`), showing pooled windows `<window>:<pool>` as `<window> (<pool>)` and meterless windows as `limit unknown` with their token and request totals (or `about <N>% used` when a limit is learned from run-outs). A reached limit reports the time left until reset in its two largest whole units of weeks, days, and hours (`1w 2d`, `2d 4h`, `5h`, `under 1h`, or `reset time unknown`), followed by the reset moment in the user's time zone (`[report] timezone` in `accounts.toml`, else `TZ`, else the system zone; an unknown zone is a `ConfigError` naming the key) and `LC_TIME` locale; machine output (`--json`, run logs, and state files) keeps UTC ISO times.

## 4j. The progress report: `[release]`, the baseline and the stage words

**`[release]`.** Set `name` and `start` in `.agent-pipeline.toml`:

```toml
[release]
name = "v1.2"
start = 2026-11-25
```

`start` is an ISO date or datetime. Progress against the release is shown only when both keys are set. The release scope is the open items of the sprint priority plus the items landed since `start`; the ids added or dropped since the baseline are counted against it.

**Baseline.** The first report at or after `start` writes the scope to `<git-common-dir>/agent-pipeline/release-<name>.json`, a JSON list of backlog ids, if that file is missing. An unreadable file is left alone. `ap report --rebaseline` replaces the baseline with the current scope before it reports.

**Stage words.** Each run in flight is shown with one of five stage words, in this order. `ap report --brief` prints the one-screen progress report using the same words.

| Stage | Covers the run states |
|---|---|
| `building` | `starting`, `running`, `exited` |
| `checking` | `collected` |
| `review` | `verified`, not yet approved |
| `landing` | `approved`, `waiting_to_land`, or in a landing |
| `landed` | `landed` |

## 5. Open unknowns (carry into the plan)

1. qwen: whether a quota hit arrives as a stream `result` (`is_error: true`) or only on stderr; the exit code
   (C3 hides it). First observed hit must be logged raw, and §1 regexes tightened.
2. claude: exact `-p` output and exit code on a limit hit; whether `rate_limit_event` reports a five-hour
   window and flips to `rejected`.
3. agy: exit code and stream form on a quota hit; auth-failure text for `agy` and `claude`.
4. claude `-p` runs sometimes take over 100 s to produce a result.
5. agy's 5-hour `reset_time` values came back already in the past; confirm they roll.
6. codex: git in a linked
   worktree, network-off effect on verify, and concurrency 2 are unmeasured (section 4b). The auth-failure text
   is an unverified guess, like the `agy` and `claude` rows.
