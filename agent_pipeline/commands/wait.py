"""`ap wait`: block until run(s) finish, snapshot diff_stat, and emit compact 1-line JSON."""
from __future__ import annotations

import argparse, json, math, os, re, tempfile, time
from contextlib import suppress
from pathlib import Path

from .. import state, supervisor, worktree
from ..config import load_config
from ..scoring.log import read_log_file
from ..selection.catalogue import load_catalogue
from ..selection.route import token_rates
from ..usage import is_finite_number
from .common import _fail

REPORT_MAX_CHARS = 4000
WORKER_STATUSES = frozenset({"done", "blocked", "stale_premise", "partial", "needs_source"})
BLOCKED_STATUSES = frozenset({"blocked", "stale_premise", "needs_source"})
_STATUS_LINE = re.compile(r"^[ \t>*_#-]*status\**[ \t]*:[ \t]*\**[ \t]*([a-z_]+)", re.I | re.M)


def _worker_status(report: str | None, events: list[dict]) -> str | None:
    """Last valid structured `STATUS:` line of the worker report, else `blocked` when an event blocks."""
    found = [v for m in _STATUS_LINE.finditer(report or "") if (v := m.group(1).lower()) in WORKER_STATUSES]
    if found: return found[-1]
    return "blocked" if any(e.get("blocking") is True for e in events) else None


def _write_report(repo: Path, rec: state.RunRecord, report: str) -> str | None:
    """Atomically store the untruncated report next to the run record."""
    try: dest = state.runs_dir(repo) / f"{rec.run_id}.report.txt"
    except (OSError, ValueError): return None
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{rec.run_id}.", suffix=".tmp")
        with os.fdopen(fd, "wb") as f: f.write(report.encode("utf-8", "replace")); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, dest)
        return str(dest)
    except OSError:
        if tmp:
            with suppress(OSError): os.unlink(tmp)
        return None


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
    p.add_argument("--full-report", action="store_true", help="return the untruncated report text")
    p.add_argument("--json", action="store_true", help="emit JSON (default)")


def _estimate_cost(rec: state.RunRecord) -> tuple[float | None, str]:
    model = None
    with suppress(Exception):
        model = next((m for m in load_catalogue().values()
                      if m.executor == rec.executor and rec.model in (m.model_id, m.key)), None)
    if not model or not model.price:
        return rec.cost_est, "unpriced"
    estimate = rec.cost_est
    fields = ("input", "output", "cache_read", "cache_write")
    usage, rates = rec.usage_norm or {}, token_rates(model.price)
    if estimate is None and isinstance(usage, dict):
        counts = {k: usage[k] for k in fields if usage.get(k) is not None}
        if counts and all(is_finite_number(n) and n >= 0 and (n == 0 or k in rates) for k, n in counts.items()):
            estimate = round(sum(n * rates.get(k, 0.0) for k, n in counts.items()) / 1e6, 6)
    return estimate, "list_price"


def _wait_tokens(usage_norm: dict | None) -> dict | None:
    if not isinstance(usage_norm, dict): return None
    if any(usage_norm.get(k) is not None for k in ("input", "output", "cache_read", "cache_write", "total")):
        return usage_norm
    return None


def _events_fields(events: list[dict], rejected: int, reasons: list | None = None, counts: dict | None = None) -> dict:
    collapsed = supervisor.collapse_events(events)
    result = {"events": collapsed, "events_rejected": rejected, "blocked": any(e.get("blocking") is True for e in collapsed),
              "evidence_events": sum(e.get("category") == "evidence" for e in events)}
    if rejected:
        if counts is None:
            counts = {}
            for entry in reasons or []:
                code = entry["reason"]
                counts[code] = counts.get(code, 0) + 1
        result["events_rejected_reasons"] = counts
        result["events_rejected_lines"] = [[r["line"], r["reason"]] for r in (reasons or [])[:20]]
    return result


def _live_events(rec: state.RunRecord, repo: Path) -> dict:
    if not rec.worktree or not Path(rec.worktree).is_dir():
        return _events_fields([], 0)
    never_send = None
    with suppress(Exception): never_send = load_config(repo, allow_missing=True).never_send
    counts = {}
    events, rejected, reasons = supervisor.read_run_events(Path(rec.worktree), never_send=never_send, counts=counts)
    return _events_fields(events, rejected, reasons, counts)


def _finalize(repo: Path, rec: state.RunRecord, *, mark_reported: bool = False, full_report: bool = False) -> dict:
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
    rec.diff_stat = diff
    rec.cost_est, cost_source = _estimate_cost(rec)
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
    worker_status = _worker_status(rec.report, rec.events or [])
    attention = set()
    if worker_status is None: attention.add("no_status_line")
    elif worker_status != "done": attention.add("worker_" + worker_status)
    if rec.events_rejected: attention.add("events_rejected")
    if snapshot_failed: attention.add("snapshot_failed")
    if worker_status in ("done", "partial") and not any(e.get("category") == "evidence" for e in (rec.events or [])): attention.add("no_evidence")
    scope = {*rec.scope_files, *rec.new_files}
    if scope and any(p not in scope for p in diff.get("paths", [])): attention.add("out_of_scope")
    payload = {
        "run_id": rec.run_id, "item_id": rec.item_id, "worker_status": worker_status, "attention": sorted(attention), "status": rec.outcome or rec.state, "model": f"{rec.executor}/{rec.model}",
        **state.role_fields(rec), "exit": rec.exit_code, **({"stop_reason": rec.stop_reason} if rec.stop_reason else {}),
        "tokens": _wait_tokens(rec.usage_norm), "cost_est": rec.cost_est,
        "cost_source": cost_source, "window_share": rec.window_share,
        "wall_s": round(rec.ended - rec.started, 2) if rec.ended and rec.started else None,
        "diff_stat": diff, "excluded": rec.excluded or {"paths": [], "count": 0}, "worktree_path": rec.worktree,
        "snapshot": rec.snapshot, **({"snapshot_absent": snapshot_absent} if snapshot_absent is not None else {}),
        **_events_fields(rec.events or [], rec.events_rejected or 0, rec.events_rejected_reasons or [], rec.events_rejected_counts or None),
    }
    payload["worker_status"] = _worker_status(rec.report, payload["events"])
    if payload["worker_status"] in BLOCKED_STATUSES: payload["blocked"] = True
    if scope := {*rec.scope_files, *rec.new_files}:
        payload["out_of_scope_paths"] = [p for p in diff.get("paths", []) if p not in scope]
    dirs = {d for p in diff.get("paths", []) for d in Path(p).parents if d != Path(".")}
    tracked = set()
    if rec.base_sha and excluded:
        with suppress(RuntimeError, OSError):
            tracked = set(worktree._git(repo, "ls-tree", "-r", "--name-only", "-z", rec.base_sha).split("\0"))
    risky = [p for p in excluded if any(d in dirs for d in Path(p).parents if d != Path(".")) or p in tracked]
    risky.sort(key=lambda p: p not in tracked)
    if risky: payload["warning"] = "Excluded paths may contain source changes: " + ", ".join(p.replace("\n", "\\n").replace("\r", "\\r") for p in risky[:20])
    if isinstance(rec.report, str) and (report := rec.report):
        if path := _write_report(repo, rec, report): payload["report_path"] = path
        if full_report:
            payload["report"], payload["report_truncated"] = report, False
        elif not (report := report.strip()):
            pass
        elif len(report) > REPORT_MAX_CHARS:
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


def _wait_one(repo: Path, ident: str, poll: float, deadline: float | None, full_report: bool = False) -> int:
    try: run_id = state.resolve_run(repo, ident).run_id
    except state.AmbiguousRun as exc: return _fail(str(exc), 2)
    except (OSError, ValueError, FileNotFoundError): run_id = ident
    while True:
        try: rec = state.load_run(repo, run_id)
        except (OSError, ValueError) as exc: return _fail(f"{run_id}: {exc}", 1)
        supervisor._reap(rec.supervisor_pid)
        if rec.state not in state.LIVENESS_STATES: print(json.dumps(_finalize(repo, rec, full_report=full_report))); return 0
        if state.is_foreign(rec):
            print(json.dumps({"status": "foreign", "run_id": rec.run_id, "host": rec.host}), flush=True); return 3
        if not state.supervisor_alive(rec):
            settled = supervisor.settle_orphan(repo, run_id)
            if settled.state not in state.LIVENESS_STATES: print(json.dumps(_finalize(repo, settled, full_report=full_report))); return 0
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


def _wait_pool(repo: Path, *, wait_all: bool, poll: float, deadline: float | None, full_report: bool = False) -> int:
    emitted = False
    pre_failed = {r.run_id for r in state.list_runs(repo) if r.state == "failed"}
    while True:
        supervisor.sweep_orphans(repo)
        if finished := _unreported_finished(repo, ignore_failed=pre_failed):
            for rec in (finished if wait_all else finished[:1]):
                print(json.dumps(_finalize(repo, rec, mark_reported=True, full_report=full_report)), flush=True); emitted = True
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
    full = bool(getattr(args, "full_report", False))
    return _wait_one(repo, args.run_id, args.poll, deadline, full) if args.run_id is not None else _wait_pool(repo, wait_all=args.all, poll=args.poll, deadline=deadline, full_report=full)
