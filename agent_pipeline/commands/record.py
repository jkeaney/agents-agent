"""`aa record`: record the outcome (landed, rework, abandoned) of a run."""
from __future__ import annotations

import json, math, re, subprocess, time
from contextlib import suppress
from pathlib import Path

from .. import procs, state, supervisor, worktree
from ..config import load_config
from .common import _fail, _resolve_run

_UNMERGED_CODES = frozenset({"UU", "AA", "DD", "AU", "UA", "DU", "UD"})
STOP_SETTLE_S = 15.0
REWORK_CAUSES = ("package", "stale_premise", "package_verify", "package_scope", "model", "environment", "other")
PACKAGE_CAUSES = ("package", "stale_premise", "package_verify", "package_scope")
GATE_STATUSES = ("pass", "fail", "remote_pass", "remote_fail", "skipped")
HOLDABLE_STATES = ("exited", "held")
_SUBTAG_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_TEXT_MAX = 200


def register(sub) -> None:
    p = sub.add_parser("record", help="record the outcome of a run (landed, rework, abandoned)")
    p.add_argument("run_id", metavar="RUN_OR_ITEM_ID", help="run id or item id")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--outcome", choices=("landed", "rework", "abandoned"), help="final outcome for the run")
    mode.add_argument("--hold", metavar="REASON", default=None,
                      help="park a finished run with a reason (<=200 chars) instead of recording an outcome")
    p.add_argument("--subtag", default=None, metavar="TAG", help="optional finer cause tag ([a-z0-9_-], <=32 chars)")
    p.add_argument("--gate-status", default=None, choices=GATE_STATUSES, help="external/remote gate result")
    p.add_argument("--gate-note", default=None, metavar="TEXT", help="gate provenance note (<=200 chars)")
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


def _validate_extras(args) -> str | None:
    hold = getattr(args, "hold", None)
    if hold is not None and (not hold.strip() or "\n" in hold or "\r" in hold or len(hold) > _TEXT_MAX):
        return f"--hold needs a non-empty single-line reason of at most {_TEXT_MAX} characters"
    note = getattr(args, "gate_note", None)
    if note is not None and len(note) > _TEXT_MAX:
        return f"--gate-note must be at most {_TEXT_MAX} characters"
    subtag = getattr(args, "subtag", None)
    if subtag is not None and not _SUBTAG_RE.match(subtag):
        return "--subtag must match ^[a-z0-9_-]{1,32}$"
    return None


def _hold(args, repo: Path, rec: state.RunRecord) -> int:
    if rec.state not in HOLDABLE_STATES or _is_live(rec):
        return _fail(f"{rec.run_id}: cannot hold a run in state {rec.state} (only finished, unrecorded runs)", 2)
    rec.state, rec.hold_reason = "held", args.hold
    if getattr(args, "gate_status", None): rec.gate_status = args.gate_status
    if getattr(args, "gate_note", None): rec.gate_note = args.gate_note
    rec = state.patch_run(repo, rec, state.RECORD_FIELDS, recorded=True)
    extra = {"hold_reason": rec.hold_reason}
    if rec.gate_status: extra["gate_status"] = rec.gate_status
    if rec.gate_note: extra["gate_note"] = rec.gate_note
    state.append_log(repo, state.run_event(rec, "held", **extra))
    payload = {"run_id": rec.run_id, "item_id": rec.item_id, "state": "held", "hold_reason": rec.hold_reason, "cleaned": False}
    if args.json:
        print(json.dumps(payload))
    else:
        print(f"{rec.run_id}: held ({rec.hold_reason})")
    return 0


def run(args) -> int:
    if (bad := _validate_extras(args)) is not None:
        return _fail(bad, 2)
    cause = getattr(args, "cause", None)
    if args.outcome == "rework" and not cause:
        return _fail(f"--outcome rework requires --cause ({', '.join(REWORK_CAUSES)})", 2)

    repo = Path(args.repo)
    rec, err = _resolve_run(repo, args.run_id)
    if err is not None:
        return err
    if getattr(args, "hold", None) is not None:
        return _hold(args, repo, rec)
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
    if cause: rec.cause = cause
    if getattr(args, "subtag", None): rec.subtag = args.subtag
    if getattr(args, "gate_status", None): rec.gate_status = args.gate_status
    if getattr(args, "gate_note", None): rec.gate_note = args.gate_note
    rec = state.patch_run(repo, rec, state.RECORD_FIELDS, recorded=True)

    extra = {"recorded": True}
    if notes:
        extra["notes"] = notes
    if cause:
        extra["cause"] = cause
    for key in ("subtag", "gate_status", "gate_note"):
        if getattr(rec, key): extra[key] = getattr(rec, key)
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
