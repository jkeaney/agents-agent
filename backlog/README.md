# agent-pipeline backlog

Each item is one markdown file in `backlog/items/`, named `AP-<n>-<slug>.md`. The item files are the only record of backlog state. There is no index; to list the items, read the files. Owner decision 2026-12-10.

How the orchestrator picks and drives items: `skills/orchestrate/SKILL.md`.

## Item file

Front matter (a complete example is `backlog/items/AP-907-*.md`).

| Field | Meaning |
|---|---|
| `id` | `AP-<n>`, unique. Ids are never reused. |
| `title` | One line, about 100 characters. |
| `name` | Plain phrase of at most 40 characters saying what the work does for the user. No ids, file names, functions or flags. |
| `status` | `ready`, `blocked`, `done`, `parked` or `cancelled` (lifecycle below). |
| `class` | `light`, `standard` or `heavy`: how much model the work needs. |
| `depends` | Ids that must be `done` first. `[]` when there are none. |
| `files` | Repo paths the item will touch, new files included. This is the scope allow-list. |
| `verify` | The item's own test command, naming its test modules or classes. |
| `slot` | A single-resource slot the item needs, or `none`. |
| `priority` | `P1` current release; `P2` next release; `P3` later; `P4` v2 bucket. |
| `type` | `feat`, `fix`, `test`, `docs` or `chore`. |
| `scope` | Free-text area tag, such as `quota` or `worktree`. |
| `source` | Where the item came from. |

Body: these four headings, in this order, and no others:

- `## Goal`: what and why, in a few sentences.
- `## Acceptance`: testable bullets. A test or a command can show each one.
- `## Non-goals`: what the item must not do, and which item owns it.
- `## Context`: background and citations as `path:line`.

Filing is frozen (owner ruling 1A, 2026-11-26). Only a blocker, or a finding that turns the gate red, becomes a new item. Any other idea goes as one line in `backlog/PARKING.md`.

## Status lifecycle

```
blocked --(all depends done)--> ready --(landing)--> done
ready or blocked --> parked     (deliberately not now; Goal or Context says what unparks it)
ready or blocked --> cancelled
```

- `ready`: dispatchable once every id in `depends` is `done`.
- `blocked`: waiting on `depends` and nothing else. Once they are all `done`, it is dispatchable.
- `parked`: deliberately deferred. Never deleted.
- `done`: landed.
- `cancelled`: dropped. Kept in place with its id.

Set `ready` only when `files`, `verify` and `class` are filled and every Acceptance bullet can be answered yes or no.

The orchestrator sets `status` at landing: the landing commit changes the item from `ready` to `done`. Other status edits are ordinary docs commits. In-flight run states (claimed, running, awaiting landing) are not written into item files; `ap status` shows them.

## 1.9 public launch

AP-978 through AP-989 landed. On 2026-12-16 origin main and v1.9.0 resolved to 3828e5dd, and v1.8.4 to 397424d7. Preserve both tags. See the launch items below.

- [AP-990](items/AP-990-public-launch.md) covers privacy approval, GitHub publication and installation checks.
- [AP-991](items/AP-991-distribution.md) covers the PyPI name collision and optional publication. Decide the channel before announcing install instructions.

Both are owner checklists excluded from automated dispatch. Follow the [release process](../docs/release-process.md) for any changed candidate. The unrelated filing freeze continues.

## 2.1 soak alignment

`AP-1019` through `AP-1030` address the `v2.0.1` two-day soak feedback across path preflight, named resource concurrency queues, structured `aa wait` worker statuses and full-report paths, `aa record --hold` and granular package rework causes, empirical per-class model routing and flat-plan quota draw, orchestrator activity telemetry, `aa doctor` binary/plugin checks, portable worker-safe `AGENTS.md` initialization, and critical-path wave triage. See the [2.1 alignment and wave dispatch plan](../docs/design/2026-12-17-2.1-soak-alignment.md).
