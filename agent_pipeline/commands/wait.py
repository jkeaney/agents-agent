"""`ap wait`: block until run(s) finish, snapshot diff_stat, and emit compact 1-line JSON."""
from __future__ import annotations

import argparse, json, math, time
from contextlib import suppress
from pathlib import Path

from .. import state, supervisor, worktree
from ..config import load_config
from ..scoring.log import read_log_file
from ..selection.catalogue import load_catalogue
from .common import _fail

REPORT_MAX_CHARS = 4000


def _timeout_seconds(value: str) -> float:
    try:
        if math.isfinite(s := float(value)) and s >= 0: return s
    except ValueError: pass
    raise argparse.ArgumentTypeError("expected a non-negative finite number of seconds")


def register(sub) -> None:
    p = sub.add_parser("wait", help="wait for run(s) to finish and print compact JSON", epilog="exit codes: 0 finished, 2 invalid args, 3 idle or timeout")
    p.add_argument("run_id", nargs="?", help="specific run id to wait on")
    p.add_argument("--next", action="store_true", help="wait for the next finished run")
    p.add_argument("--all", action="store_true", help="wait for all live runs to finish")
    p.add_argument("--poll", type=float, default=2.0, help="poll interval in seconds")
    p.add_argument("--timeout", metavar="S", type=_timeout_seconds, help="return exit 3 after S seconds")
    p.add_argument("--json", action="store_true", help="emit JSON (default)")


def _estimate_cost(rec: state.RunRecord) -> float | None:
    if rec.cost_est is not None: return rec.cost_est
    if not isinstance(rec.usage_norm, dict): return None
    with suppress(Exception):
        m = next((x for x in load_catalogue().values() if x.executor == rec.executor and rec.model in (x.model_id, x.key)), None)
        if m and m.price:
            return round(sum((rec.usage_norm.get(k) or 0) * (m.price.get(k) or 0) for k in ("input", "output", "cache_read", "cache_write")) / 1e6, 6)
    return None


def _wait_tokens(usage_norm: dict | None) -> dict | None:
    if not isinstance(usage_norm, dict): return None
    if any(usage_norm.get(k) is not None for k in ("input", "output", "cache_read", "cache_write", "total")):
        return usage_norm
    return None


def _events_fields(events: list[dict], rejected: int) -> dict:
    collapsed = supervisor.collapse_events(events)
    return {"events": collapsed, "events_rejected": rejected, "blocked": any(e.get("blocking") is True for e in collapsed)}


def _live_events(rec: state.RunRecord, repo: Path) -> dict:
    if not rec.worktree or not Path(rec.worktree).is_dir():
        return _events_fields([], 0)
    never_send = None
    with suppress(Exception): never_send = load_config(repo, allow_missing=True).never_send
    events, rejected = supervisor.read_run_events(Path(rec.worktree), never_send=never_send)
    return _events_fields(events, rejected)


def _finalize(repo: Path, rec: state.RunRecord, *, mark_reported: bool = False) -> dict:
    diff = {"files": 0, "insertions": 0, "deletions": 0, "paths": []}
    exclude = []
    with suppress(Exception): exclude = load_config(repo, allow_missing=True).gate_written
    excluded = (rec.excluded or {}).get("paths", [])
    has_worktree, snapshot_failed = bool(rec.worktree and Path(rec.worktree).is_dir()), False
    if has_worktree:
        snapshot_excluded = []
        try:
            if snap := worktree.snapshot(Path(rec.worktree), f"ap: snapshot {rec.run_id}", exclude=exclude, repo=repo, excluded=snapshot_excluded): rec.snapshot = snap
            excluded = snapshot_excluded
            rec.excluded = {"paths": excluded[:20], "count": len(excluded)}
        except Exception as exc:
            snapshot_failed = True
            note = f"snapshot_failed: {exc}"
            if note not in (rec.notes or ()):
                rec.notes = [*(rec.notes or []), note]
            if snapshot_excluded:
                excluded = snapshot_excluded
                rec.excluded = {"paths": excluded[:20], "count": len(excluded)}
        with suppress(RuntimeError, OSError): diff = worktree.diff_stat(Path(rec.worktree), rec.base_sha, repo=repo)
    rec.diff_stat, rec.cost_est = diff, _estimate_cost(rec)
    state.patch_run(repo, rec, (*state.WAIT_FIELDS, "notes") if snapshot_failed else state.WAIT_FIELDS)
    events = read_log_file(state.state_dir(repo, create=False) / "runs.jsonl")
    if not any(e.get("event") == "attempt" and e.get("run_id") == rec.run_id for e in events): state.settle_attempt(repo, rec)
    if mark_reported: state.append_log(repo, state.run_event(rec, "reported", snapshot=rec.snapshot))
    snapshot_absent = None
    if rec.snapshot is None:
        if not has_worktree: snapshot_absent = "no_worktree"
        elif snapshot_failed: snapshot_absent = "failed"
        elif (rec.excluded or {}).get("count", 0) > 0: snapshot_absent = "excluded_only"
        else: snapshot_absent = "clean"
    payload = {
        "run_id": rec.run_id, "item_id": rec.item_id, "model": f"{rec.executor}/{rec.model}", "status": rec.outcome or rec.state,
        **state.role_fields(rec), "exit": rec.exit_code, **({"stop_reason": rec.stop_reason} if rec.stop_reason else {}),
        "tokens": _wait_tokens(rec.usage_norm), "cost_est": rec.cost_est,
        "wall_s": round(rec.ended - rec.started, 2) if rec.ended and rec.started else None,
        "diff_stat": diff, "excluded": rec.excluded or {"paths": [], "count": 0}, "worktree_path": rec.worktree,
        "snapshot": rec.snapshot, **({"snapshot_absent": snapshot_absent} if snapshot_absent is not None else {}),
        **_events_fields(rec.events or [], rec.events_rejected or 0),
    }
    dirs = {d for p in diff.get("paths", []) for d in Path(p).parents if d != Path(".")}
    tracked = set()
    if rec.base_sha and excluded:
        with suppress(RuntimeError, OSError):
            tracked = set(worktree._git(repo, "ls-tree", "-r", "--name-only", "-z", rec.base_sha).split("\0"))
    risky = [p for p in excluded if any(d in dirs for d in Path(p).parents if d != Path(".")) or p in tracked]
    risky.sort(key=lambda p: p not in tracked)
    if risky: payload["warning"] = "Excluded paths may contain source changes: " + ", ".join(p.replace("\n", "\\n").replace("\r", "\\r") for p in risky[:20])
    if isinstance(rec.report, str) and (report := rec.report.strip()):
        if len(report) > REPORT_MAX_CHARS:
            payload["report"] = report[:REPORT_MAX_CHARS] + "\n...[truncated]"
            payload["report_truncated"] = True
        else:
            payload["report"] = report
    return payload


def _worktree_peek(rec: state.RunRecord, repo: Path) -> dict:
    if not rec.worktree or not Path(rec.worktree).is_dir():
        return {}
    wt = Path(rec.worktree)
    dirty: list[str] = []
    with suppress(RuntimeError, OSError):
        dirty = [p for ln in worktree._git(wt, "status", "--porcelain=v1", check=False).splitlines()
                 if len(ln) >= 3 and not worktree.is_run_meta((p := ln[3:].strip()).rstrip("/"))]
    committed = worktree.diff_stat(wt, rec.base_sha, repo=repo)
    return {
        "worktree_path": rec.worktree,
        "dirty_files": len(dirty),
        "committed_files": committed.get("files", 0),
        "changed_paths": sorted(set([*committed.get("paths", []), *dirty]))[:20],
    }


def _timeout_payload(rec: state.RunRecord, repo: Path) -> dict:
    now = time.time()
    return {
        "status": "timeout", "run_id": rec.run_id, "item_id": rec.item_id, "state": rec.state, **state.role_fields(rec),
        "age_s": round(now - rec.started, 1) if rec.started else None,
        "last_event_s": round(now - rec.last_event_ts, 1) if rec.last_event_ts else None,
        "events_seen": rec.events_seen, "tool_calls": rec.tool_calls,
        "tokens": (rec.usage_norm or {}).get("total") if isinstance(rec.usage_norm, dict) else None,
        **_worktree_peek(rec, repo),
        **_live_events(rec, repo),
    }


def _wait_one(repo: Path, ident: str, poll: float, deadline: float | None) -> int:
    try: run_id = state.resolve_run(repo, ident).run_id
    except state.AmbiguousRun as exc: return _fail(str(exc), 2)
    except (OSError, ValueError, FileNotFoundError): run_id = ident
    while True:
        try: rec = state.load_run(repo, run_id)
        except (OSError, ValueError) as exc: return _fail(f"{run_id}: {exc}", 1)
        supervisor._reap(rec.supervisor_pid)
        if rec.state not in state.LIVENESS_STATES: print(json.dumps(_finalize(repo, rec))); return 0
        if state.is_foreign(rec):
            print(json.dumps({"status": "foreign", "run_id": rec.run_id, "host": rec.host}), flush=True); return 3
        if not state.supervisor_alive(rec):
            settled = supervisor.settle_orphan(repo, run_id)
            if settled.state not in state.LIVENESS_STATES: print(json.dumps(_finalize(repo, settled))); return 0
        if deadline is not None and (rem := deadline - time.monotonic()) <= 0:
            print(json.dumps(_timeout_payload(rec, repo)), flush=True); return 3
        time.sleep(max(0.0, min(poll, deadline - time.monotonic())) if deadline is not None else poll)


_SETTLED_EVENTS = frozenset({"reported", "landed", "rework", "abandoned", "rejected", "escalated", "cancelled", "outcome"})


def _unreported_finished(repo: Path, ignore_failed: set[str] | None = None) -> list[state.RunRecord]:
    settled = {e.get("run_id") for e in read_log_file(state.state_dir(repo, create=False) / "runs.jsonl")
               if e.get("event") in _SETTLED_EVENTS}
    skip = ignore_failed or set()
    return sorted((r for r in state.list_runs(repo)
                   if ((r.state == "exited") or (r.state == "failed" and r.run_id not in skip))
                   and r.run_id not in settled),
                  key=lambda r: (r.ended or r.started, r.started, r.run_id))


def _wait_pool(repo: Path, *, wait_all: bool, poll: float, deadline: float | None) -> int:
    emitted = False
    pre_failed = {r.run_id for r in state.list_runs(repo) if r.state == "failed"}
    while True:
        supervisor.sweep_orphans(repo)
        if finished := _unreported_finished(repo, ignore_failed=pre_failed):
            for rec in (finished if wait_all else finished[:1]):
                print(json.dumps(_finalize(repo, rec, mark_reported=True)), flush=True); emitted = True
            if not wait_all: return 0
        active = [r for r in state.list_runs(repo) if r.state in state.LIVENESS_STATES and not state.is_foreign(r)]
        if not active and not _unreported_finished(repo, ignore_failed=pre_failed):
            if not emitted:
                print(json.dumps({"status": "idle", "active": 0}), flush=True)
            return 0 if emitted else 3
        if deadline is not None and (rem := deadline - time.monotonic()) <= 0:
            now = time.time()
            active_runs = [{
                "run_id": r.run_id, "item_id": r.item_id, "model": f"{r.executor}/{r.model}",
                "age_s": round(now - r.started, 1) if r.started else None,
                "last_event_s": round(now - r.last_event_ts, 1) if r.last_event_ts else None,
                "tool_calls": r.tool_calls,
                **_worktree_peek(r, repo),
                **_live_events(r, repo),
            } for r in active]
            print(json.dumps({"status": "timeout", "active": len(active), "run_ids": [r.run_id for r in active], "active_runs": active_runs}), flush=True)
            return 3
        time.sleep(max(0.0, min(poll, deadline - time.monotonic())) if deadline is not None else poll)


def run(args) -> int:
    if args.next and args.all: return _fail("use either --next or --all, not both", 2)
    if (args.next or args.all) and args.run_id is not None: return _fail("--next/--all cannot be combined with a run_id", 2)
    if not (args.next or args.all or args.run_id is not None): return _fail("provide a run_id, --next, or --all", 2)
    repo, deadline = Path(args.repo), (None if args.timeout is None else time.monotonic() + args.timeout)
    return _wait_one(repo, args.run_id, args.poll, deadline) if args.run_id is not None else _wait_pool(repo, wait_all=args.all, poll=args.poll, deadline=deadline)
