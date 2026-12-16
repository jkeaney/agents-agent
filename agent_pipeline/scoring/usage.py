"""Diagnostic window snapshots and usage probes; primary accounting uses `scoring/tokens.py`."""
from __future__ import annotations

import math
import time

from ..quota import QuotaBook
from ..state import LIVENESS_STATES, list_runs, supervisor_alive
from ..usage import is_finite_number
from ..usage.agy import AGY_PROBE_TIMEOUT_S, probe_agy_usage
from .tokens import UNMEASURED

DEFAULT_WINDOW_NAMES = ("5h", "weekly")


def register_usage_readers():
    from agent_pipeline.usage import load_builtin
    load_builtin()


def window_snapshot(account: str, executor: str, *, model: str | None = None, lines=None,
                    book=None, now: float | None = None, keep_env=()) -> dict | None:
    """Return the account's window positions, or None when not measurable."""
    now = time.time() if now is None else now
    try:
        from agent_pipeline import usage
        kind = executor
        if book is not None:
            from agent_pipeline.config import CONFIG_NAME, EXECUTOR_NAMES, load_config
            if executor not in EXECUTOR_NAMES and (book.repo / CONFIG_NAME).is_file():
                cfg = load_config(book.repo)
                if (prof := next((p for p in getattr(cfg, "profiles", {}).values() if p.executor == executor), None)) is not None:
                    kind = prof.reader
        if snap := usage.stream_snapshot(kind, lines, now):
            return snap
        if cached := QuotaBook.cached_utilization(account, now):
            latest = max(cached.values(), key=lambda r: r["ts"])
            snap = {"ts": latest["ts"], "source": latest["source"] or executor,
                    "estimate": any(r.get("estimate", False) for r in cached.values()),
                    "windows": {n: r["value"] for n, r in cached.items()}}
            if resets := {n: r["resets_at"] for n, r in cached.items() if "resets_at" in r}:
                snap["resets"] = resets
            return snap
        if (readings := usage.read(account, kind, context={"model": model, "lines": lines, "book": book, "now": now, "keep_env": keep_env})):
            snap = {"ts": now, "source": readings[0].source, "estimate": readings[0].estimate,
                    "windows": {r.window: r.used for r in readings}}
            if (resets := {r.window: r.resets_at for r in readings if r.resets_at is not None}):
                snap["resets"] = resets
            return snap
        return None
    except Exception:
        return None


def window_share(start: dict | None, end: dict | None, overlap,
                 default_names=DEFAULT_WINDOW_NAMES) -> dict:
    """Diagnostic-only window delta; cost/routing rely on `scoring/tokens.py`."""
    before = start.get("windows") if start else (end["first"] if end and end.get("first") and end.get("events", 0) >= 2 else None)
    after = end.get("windows") if end else None
    reused = start and end and start.get("ts") is not None and start.get("ts") == end.get("ts")
    names = list(dict.fromkeys([*(after or {}), *(before or {})])) or list(default_names)
    share: dict = {n: round(max(0.0, a - b), 6) if not reused and is_finite_number(a := (after or {}).get(n)) and is_finite_number(b := (before or {}).get(n)) and a - b >= -1e-9 else UNMEASURED for n in names}
    share.update(overlap=overlap, diagnostic=True)
    return share


def overlap_count(repo, rec, start: float, end: float) -> int:
    """Count other runs on `rec.account` alive during `[start, end]` (diagnostic)."""
    n = 0
    for other in list_runs(repo):
        if other.run_id == rec.run_id or other.account != rec.account:
            continue
        if other.state in LIVENESS_STATES:
            if not supervisor_alive(other): continue
            o_end = math.inf
        elif other.ended and other.ended > 0:
            o_end = other.ended
        else:
            continue
        if other.started < end and o_end > start:
            n += 1
    return n
