# CLAUDE.md — Thin `ap` Repository Rules

## Objectives & Delivery Profile

See [docs/ap-profile.md](docs/ap-profile.md) for `ap`'s North Star objectives, Never-Cheat rules, and Specialist Lanes. Read it once per session before dispatching tasks.

## Architecture: Python vs Markdown

- **Python (`agent_pipeline/`)** owns execution mechanics only: git worktree isolation, headless executor supervision, quota/usage meters, model catalogue management, and JSONL ledger/stats recording.
- **Markdown (`skills/`, `references/`)** owns orchestration judgement: preflight routing, onboarding Q&A, prompt sizing, diff review, and rework/escalation decisions.
- Never reintroduce backlog parsing, prompt assembly, verify pipelines, automated review runners, or landing/rebase engines into Python.

## 7-Verb CLI (+ `init`)

The public CLI surface is intentionally small:
- `run` (alias `build`), `wait`, `status`, `models`, `stats`, `record`, `doctor` (plus `init` for project setup).

## Configuration

`.agent-pipeline.toml` accepts `[accounts]`, `[models]`, `[limits]`, `[project]`, `[roles]`, `[quota]` with per-account tables, and `[profiles]` with named profile tables. See [the project config template](templates/pipeline.toml) for supported keys. The loader rejects unknown sections and keys.

`[project] never_send_mode` (`"sparse"` default, or `"wall"`) sets how `never_send` paths are withheld from worker checkouts; see [the onboarding guide](references/onboard.md).

## Testing

The canonical gate command runs the full test suite on Python 3.11+.

```sh
python3 tools/run_tests.py --budget 120
```

Plain unittest discovery runs the equivalent test suite.

```sh
python3 -m unittest discover -s tests
```

## Size & Quality Discipline

- Keep Python modules minimal, single-purpose, and dependency-free (stdlib only).
- Keep `skills/orchestrate/SKILL.md` strictly **≤ 380 words** and self-contained.
- Keep `references/` focused and concise; never duplicate rules across multiple files.
- Every push to `origin` bumps the version (`agent_pipeline/__init__.py`, `.claude-plugin/plugin.json`, a `CHANGELOG.md` section, the README heading), because installs and `claude plugin update` only see a new version string. Follow [docs/release-process.md](docs/release-process.md) and run `python3 tools/release_check.py --remote` first; the owner approves each push.
- Never commit API keys, secrets, or paths matching `never_send`; trunk is `main`.
