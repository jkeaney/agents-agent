"""`aa record`: record the outcome (landed, rework, abandoned) of a run."""
from __future__ import annotations

import json, math, subprocess, time
from contextlib import suppress
from pathlib import Path

from .. import procs, state, supervisor, worktree
from ..config import load_config
from .common import _fail, _resolve_run

_UNMERGED_CODES = frozenset({"UU", "AA", "DD", "AU", "UA", "DU", "UD"})
STOP_SETTLE_S = 15.0
REWORK_CAUSES = ("package", "model", "environment", "other")


def register(sub) -> None:
    p = sub.add_parser("record", help="record the outcome of a run (landed, rework, abandoned)")
    p.add_argument("run_id", metavar="RUN_OR_ITEM_ID", help="run id or item id")
    p.add_argument("--outcome", required=True, choices=("landed", "rework", "abandoned"),
                   help="final outcome for the run")
    p.add_argument("--notes", default=None, help="optional notes text or path to a notes file")
    p.add_argument("--cause", default=None, choices=REWORK_CAUSES,
                   help="root cause tag (required on rework)")
    p.add_argument("--force", action="store_true",
                   help="bypass pre-land conflict/marker safety checks")
    p.add_argument("--keep-worktree", action="store_true",
                   help="keep worktree and branch instead of removing on landed/abandoned")
    p.add_argument("--stop", action="store_true",
                   help="kill a still-live run's process group and wait for it to settle before recording")
    p.add_argument("--json", action="store_true", help="emit JSON output")


def _check_trunk_conflicts(repo: Path) -> str | None:
    res = subprocess.run(["git", "-C", str(repo), "status", "--porcelain=v1"], capture_output=True, text=True)
    if res.returncode == 0:
        unmerged = [line[3:].strip() for line in res.stdout.splitlines() if len(line) >= 3 and line[:2] in _UNMERGED_CODES]
        if unmerged:
            return f"unresolved merge conflicts in {', '.join(unmerged[:5])}"
    for diff_args in (["diff", "--check"], ["diff", "--check", "HEAD~1", "HEAD"]):
        dres = subprocess.run(["git", "-C", str(repo), *diff_args], capture_output=True, text=True)
        if dres.returncode != 0 and "leftover conflict marker" in dres.stdout:
            hit = next((ln.strip() for ln in dres.stdout.splitlines() if "leftover conflict marker" in ln), "leftover conflict marker")
            return f"conflict markers detected ({hit})"
    return None


def _cleanup_worktree(repo: Path, rec: state.RunRecord, *, keep_branch: bool = False, exclude: list[str] | None = None) -> bool:
    wt = Path(rec.worktree) if rec.worktree else None
    branch = "" if keep_branch else (rec.branch or "")
    if wt is None and not branch:
        return False
    existed = (wt is not None and wt.exists()) or (bool(branch) and worktree._branch_exists(repo, branch))
    if not existed:
        return False
    with suppress(RuntimeError, OSError):
        if keep_branch and wt is not None and wt.is_dir():
            worktree.snapshot(wt, f"ap rework snapshot {rec.run_id}", exclude=exclude, repo=repo)
        if wt is not None:
            worktree.remove(repo, wt, branch)
        elif branch and worktree._branch_exists(repo, branch) and not worktree._checked_out(repo, branch):
            worktree._git(repo, "branch", "-D", branch, check=False)
    return (wt is None or not wt.exists()) and (not branch or not worktree._branch_exists(repo, branch))


def _is_live(rec: state.RunRecord) -> bool:
    """A run is live while its supervisor runs, and also while a just-dispatched run is still
    launching: `build` saves the record before `supervisor.spawn` writes the supervisor pid."""
    if rec.state not in state.LIVENESS_STATES:
        return False
    if state.supervisor_alive(rec):
        return True
    return rec.supervisor_pid is None and time.time() - rec.started < supervisor.HANDSHAKE_S + 5


def _await_settle(repo: Path, run_id: str, timeout_s: float, poll_s: float = 0.05) -> state.RunRecord | None:
    """Wait for the supervisor to settle the run. Returns the settled record, or None if a
    finite deadline passes while the run is still live."""
    deadline = time.monotonic() + timeout_s if math.isfinite(timeout_s) else None
    while True:
        rec = state.load_run(repo, run_id)
        supervisor._reap(rec.supervisor_pid)
        if rec.state not in state.LIVENESS_STATES:
            return rec
        if state.is_foreign(rec):
            return None
        if not _is_live(rec):
            return supervisor.settle_orphan(repo, run_id)
        if rec.pgid:
            procs.kill_group(rec.pgid)
        if deadline is not None and time.monotonic() >= deadline:
            return None
        time.sleep(poll_s)


def run(args) -> int:
    cause = getattr(args, "cause", None)
    if args.outcome == "rework" and not cause:
        return _fail(f"--outcome rework requires --cause ({', '.join(REWORK_CAUSES)})", 2)

    repo = Path(args.repo)
    rec, err = _resolve_run(repo, args.run_id)
    if err is not None:
        return err
    if args.outcome == "landed" and rec.role == "reviewer":
        return _fail(f"{rec.run_id}: reviewer runs cannot land", 2)

    foreign = rec.state in state.LIVENESS_STATES and state.is_foreign(rec)
    if foreign:
        if getattr(args, "stop", False):
            return _fail(f"{rec.run_id}: run is live on host {rec.host}; --stop cannot signal another machine's processes", 2)
        if args.outcome != "abandoned":
            return _fail(f"{rec.run_id}: run is live on host {rec.host}; only --outcome abandoned can be recorded from here", 2)
    elif _is_live(rec):
        if not getattr(args, "stop", False):
            return _fail(f"{rec.run_id}: run is still live (state={rec.state}); pass --stop to kill it and record anyway", 2)
        procs.kill_group(rec.pgid)
        settled = _await_settle(repo, rec.run_id, state.env_float("AP_STOP_SETTLE_S", STOP_SETTLE_S))
        if settled is None:
            return _fail(f"{rec.run_id}: still live after --stop; worker did not die, nothing recorded", 2)
        rec = settled

    if args.outcome == "landed" and not getattr(args, "force", False):
        if conflict_err := _check_trunk_conflicts(repo):
            return _fail(f"refusing to record landed: {conflict_err} (resolve first or pass --force)", 2)

    cfg = load_config(repo, allow_missing=True)
    notes = args.notes
    if notes and Path(notes).is_file():
        with suppress(OSError, UnicodeDecodeError):
            notes = Path(notes).read_text(encoding="utf-8").strip() or notes

    rec.state = args.outcome
    rec.outcome = args.outcome
    if notes:
        rec.notes = [*(rec.notes or []), notes]
    rec = state.patch_run(repo, rec, state.RECORD_FIELDS, recorded=True)

    extra = {"recorded": True}
    if notes:
        extra["notes"] = notes
    if cause:
        extra["cause"] = cause
    if foreign:
        extra["foreign_host"] = rec.host
    if rec.diff_stat is not None:
        extra["diff_stat"] = rec.diff_stat
    if rec.worktree:
        extra["worktree"] = rec.worktree
    state.append_log(repo, state.run_event(rec, args.outcome, **extra))

    cleaned = False
    foreign_note = f"foreign run on host {rec.host}: settled without signalling; worktree left in place" if foreign else None
    if not args.keep_worktree and not foreign:
        if args.outcome == "rework":
            cleaned = _cleanup_worktree(repo, rec, keep_branch=True, exclude=cfg.gate_written)
        elif args.outcome in ("landed", "abandoned"):
            cleaned = _cleanup_worktree(repo, rec)
            # Only a landing retires earlier rework branches; an abandoned retry leaves them as the next base.
            if args.outcome == "landed" and rec.item_id:
                for prior in state.list_runs(repo):
                    if prior.run_id != rec.run_id and prior.item_id == rec.item_id and (prior.state == "rework" or prior.outcome == "rework"):
                        _cleanup_worktree(repo, prior)

    payload = {"run_id": rec.run_id, "item_id": rec.item_id, "outcome": args.outcome, "notes": notes, "cleaned": cleaned}
    if cause:
        payload["cause"] = cause
    if foreign:
        payload["host"], payload["foreign"] = rec.host, foreign_note
    if args.json:
        print(json.dumps(payload))
    else:
        suffix = f" ({notes})" if notes else ""
        cause_note = f" [cause={cause}]" if cause else ""
        clean_note = " [worktree cleaned]" if cleaned else (f" [{foreign_note}]" if foreign else "")
        print(f"{rec.run_id}: recorded {args.outcome}{suffix}{cause_note}{clean_note}")
    return 0
