---
id: AP-986
title: "De-personalize public docs, prompt standard, and devcontainer template for external users"
name: "De-personalize docs and container recipe"
status: done
depends: [AP-983]
class: standard
files: [references/prompt-standard.md, references/devcontainer.md, templates/devcontainer.json, .devcontainer/devcontainer.json, docs/install-and-update.md, docs/release-process.md, README.md, agent_pipeline/commands/doctor.py, .claude-plugin/marketplace.json, tests/test_install_entry.py, tests/test_cli_and_doctor.py]
verify: "python3 -m unittest tests.test_install_entry tests.test_cli_and_doctor"
slot: none
priority: P2
type: docs
scope: 1.9-public-docs
source: "v1.8.3 public-readiness review (2026-12-16)"
---

## Goal

Remove private project references (`<private-codename>`, `Trap-12`), hardcoded personal filesystem paths (`~/dev/tools/agent-pipeline/main`), and `OWNER/REPO` placeholders from all user-facing docs, templates, and doctor hints so a stranger can install and run `ap` cleanly on day one.

## Acceptance

1. `references/prompt-standard.md` contains zero references to `<private-codename>` or `Trap-12` (replace with generic project-specific incident-rule wording while keeping advisory-scope semantics intact).
2. `templates/devcontainer.json` and `references/devcontainer.md` contain no hardcoded personal host path (`~/dev/tools/agent-pipeline/main` or `~/dev/agent-pipeline/main`):
   - the container template installs `ap` cleanly via `pipx` from the public repository (or documents the optional local-checkout mount separately for `ap` maintainers), so an external project needs no host clone of `ap`.
3. Every `OWNER/REPO` placeholder in `README.md`, `docs/install-and-update.md`, and `agent_pipeline/commands/doctor.py:113` is replaced with the owner-confirmed public GitHub slug (Owner Call #2).
4. `.claude-plugin/marketplace.json` and all install/doctor strings use the owner-confirmed marketplace name (Owner Call #3: keep `agent-pipeline-local` or rename to `agent-pipeline`).
5. `grep -rnE "<private-codename>|Trap-12|dev/tools|OWNER/REPO" README.md references/ templates/ skills/ docs/install-and-update.md agent_pipeline/` returns zero matches.
6. `python3 -m unittest tests.test_install_entry tests.test_cli_and_doctor` and `python3 tools/run_tests.py --budget 120` pass; `git diff --stat` lists only the files in `files:`.

## Non-goals

- Do not edit `skills/orchestrate/SKILL.md` unless required by a marketplace rename (and if edited, keep it strictly `<= 380` words).
- Do not dispatch before Owner Calls #2 (public repo slug) and #3 (marketplace name & container install method) are answered.

## Context

- `references/prompt-standard.md:42,60` contain `<private-codename>` and `Trap-12`.
- `templates/devcontainer.json:22` and `references/devcontainer.md:5,9,52` have personal host paths.
- `README.md:29-34`, `docs/install-and-update.md:14-28`, `agent_pipeline/commands/doctor.py:113` contain `OWNER/REPO`.
- Overlap: `tests/test_install_entry.py` with `AP-984`; `README.md` with `AP-987` and `AP-988`. Run serially with those items.
