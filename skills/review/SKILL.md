---
name: review
description: Judge a worker diff against its prompt acceptance and test gate, returning evidence-only findings.
---

# Review: Judge a Worktree Diff

You are given the task prompt/acceptance, the worktree diff or `diff_stat`, and the test gate output. Judge from these alone. The reviewer differs from the builder in account and family unless the run says `independent: false`, in which case the orchestrator reads the verdict with that in mind. See `../../references/providers.md`.

## Checklist

1. **Acceptance met:** every acceptance requirement is satisfied by the diff. An empty diff is `REJECT`.
2. **Objective & invariant fidelity:** the diff honors the project's stated North Star / Never-Cheat constraints (no forbidden shortcuts, library workarounds, or hacks that game a test while violating the stated goal).
3. **Scoped change:** no unrelated refactors, extra files, or unrequested features. A file outside the prompt's list is a finding unless the prompt labelled scope advisory
   and the orchestrator recorded the justification.
4. **Test integrity:** assertions kept strong—deleted assertions, added skips, or loosened checks are `critical` if they hide failing behavior.
5. **Edge cases:** check error paths, boundary conditions, quoting, and cleanup.
6. **Redaction ignore rule:** never flag `[line withheld]` placeholders (or `[line withheld: ...]`) as bugs, missing code, or incomplete edits. Judge only visible diff and prompt lines.
7. **Gate-written / orchestrator-owned paths:** if the prompt lists paths that the project gate or orchestrator writes after the worker exits (e.g. generated baselines, restamps, indexes), never reject for those paths being untouched in the worker diff or rewritten by the gate.
8. **Verifiable counts:** every count, figure or measurement quoted in the worker report or diff (tests run, sizes, timings, word counts) must carry the command that produced it, via an `evidence` run event or a report `VERIFY` line, and must match the snapshot or gate output. An unbacked or mismatched figure is `important`.
9. **Evidence-only findings:** every finding MUST cite an exact `path:line` from the diff and state the concrete failure mode. Speculative, unverified, or style-only objections are not `critical` or `important`.

## Output

```text
APPROVE or REJECT
Findings: critical N, important N, minor N
1. [critical|important|minor] <path>:<line> <concrete failure mode and exact fix>
```

`APPROVE` only when `critical == 0` and `important == 0`. Report at most 3 `minor` notes. Keep each finding actionable in one step: exact file, line, condition that must hold, and any invariant to preserve.

## First review context

The orchestrator supplies exactly four inputs on the first review:

1. the acceptance criteria text;
2. the actual gate output copied from the run, not a summary;
3. the project's `gate_written` paths;
4. the diff.

## Second Round

A review after a rework gets four inputs:

1. the prior round's findings;
2. the risks the owner or orchestrator already accepted;
3. the delta: the diff since the prior round, not the whole branch;
4. the project's gate-written paths, so checklist item 7 applies.

Judge the delta only. For each prior finding, state fixed or still open, with `path:line`. Do not reopen an accepted risk. A new finding must sit in the delta and meet item 9.
