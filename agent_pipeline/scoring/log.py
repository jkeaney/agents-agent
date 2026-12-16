"""Clean JSONL run logging (`runs.jsonl`): append runs, record outcomes, and fold per-run stats."""
from __future__ import annotations

import json, time
from pathlib import Path

from ..state import append_log, state_dir
from ..usage import is_finite_number

VALID_OUTCOMES = ("landed", "rework", "abandoned")
_LANDED_OUTCOMES = ("landed", "rework-landed")
_REWORK_OUTCOMES = ("rework", "rejected", "rework-landed")
_ABANDONED_OUTCOMES = ("abandoned", "escalated", "cancelled")
log_path = lambda repo, *, create=False: state_dir(repo, create=create) / "runs.jsonl"


def append_run(repo, entry: dict) -> dict:
    """Append a run event to `runs.jsonl`."""
    ev = {"event": "attempt", "ts": time.time(), "v": 1, **entry}
    append_log(repo, ev)
    return ev


def record_outcome(repo, run_id: str, outcome: str, **extra) -> dict:
    """Record or update an outcome (`landed`, `rework`, `abandoned`, etc.) for `run_id`."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string")
    if not isinstance(outcome, str) or not outcome.strip():
        raise ValueError("outcome must be a non-empty string")
    ev = {"event": "outcome", "run_id": run_id.strip(), "outcome": outcome.strip(), "ts": time.time(), "v": 1, **extra}
    append_log(repo, ev)
    return ev


def read_log_file(path) -> list[dict]:
    """Read all well-formed JSONL events from `path`, skipping torn lines."""
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and isinstance(ev.get("event"), str) and isinstance(ev.get("run_id"), str) and is_finite_number(ev.get("ts")):
            ev.setdefault("v", 1)
            out.append(ev)
    return out


read_log = lambda repo: read_log_file(log_path(repo, create=False))
wall_seconds = lambda r: float(w) if is_finite_number(w := r.get("wall_s")) and w >= 0 else None


def ledger_runs(events: list[dict]) -> dict[str, dict]:
    """Fold `runs.jsonl` events into one dict per `run_id`."""
    runs: dict[str, dict] = {}
    def _seed(ev: dict) -> dict:
        wall_s = float(ev["wall_s"]) if is_finite_number(ev.get("wall_s")) and ev["wall_s"] >= 0 else None
        toks = ev.get("tokens") if isinstance(ev.get("tokens"), dict) else (ev.get("usage_norm") if isinstance(ev.get("usage_norm"), dict) else None)
        tclass, outcome = str(ev.get("task_class") or ev.get("cls") or "medium"), ev.get("outcome")
        r = runs[ev["run_id"]] = {
            "run_id": ev["run_id"], "executor": str(ev.get("executor") or ""),
            "model": str(ev.get("model") or ""), "effort": str(ev.get("effort") or "default"),
            "task_class": tclass, "cls": tclass, "item": ev.get("item_id") or ev.get("item"),
            "attempt": ev["attempt"] if isinstance(ev.get("attempt"), int) and not isinstance(ev.get("attempt"), bool) else 1,
            "first_ts": ev["ts"] - (wall_s or 0.0), "last_ts": float(ev["ts"]), "wall_s": wall_s,
            "outcome": outcome, "landed": outcome in _LANDED_OUTCOMES,
            "rework": outcome in _REWORK_OUTCOMES,
            "abandoned": outcome in _ABANDONED_OUTCOMES,
            "no_diff": bool(ev.get("no_diff") or ev.get("diff_lines") == 0 or outcome == "no-diff"),
            "quota": outcome == "quota", "exploratory": bool(ev.get("exploratory") or ev.get("explore")),
            "tokens": toks, "usage_norm": toks,
            "cause": ev.get("cause") if isinstance(ev.get("cause"), str) else None,
            "reviewer_costs": list(ev.get("reviewer_costs")) if isinstance(ev.get("reviewer_costs"), list) else [],
            "cost_usd": float(ev["cost_usd"]) if is_finite_number(ev.get("cost_usd")) else None,
        }
        if isinstance(ev.get("reviewer_tokens"), dict):
            r["reviewer_costs"].append({"tokens": ev["reviewer_tokens"], "model": ev.get("reviewer_model")})
        return r
    for ev in events:
        if ev["event"] in ("attempt", "run"):
            _seed(ev)
    for ev in events:
        if ev["event"] in ("end", "landed", "rework", "abandoned", "rejected") and ev["run_id"] not in runs and ev.get("model"):
            _seed(ev)
    for ev in events:
        r, name = runs.get(ev["run_id"]), ev["event"]
        if r is None or name in ("attempt", "run"):
            continue
        r["last_ts"] = max(r["last_ts"], float(ev["ts"]))
        if is_finite_number(ev.get("wall_s")) and ev["wall_s"] >= 0 and r["wall_s"] is None: r["wall_s"] = float(ev["wall_s"])
        if isinstance(ev.get("tokens"), dict) and r["tokens"] is None: r["tokens"] = r["usage_norm"] = ev["tokens"]
        if isinstance(ev.get("cause"), str) and ev["cause"]: r["cause"] = ev["cause"]
        if ev.get("no_diff") is True or ev.get("diff_lines") == 0: r["no_diff"] = True
        if name == "outcome":
            if isinstance(out := ev.get("outcome"), str) and out:
                r.update(outcome=out, landed=out in _LANDED_OUTCOMES,
                         rework=r["rework"] or out in _REWORK_OUTCOMES,
                         abandoned=out in _ABANDONED_OUTCOMES, quota=out == "quota")
                if out == "no-diff": r["no_diff"] = True
            if is_finite_number(ev.get("cost_usd")): r["cost_usd"] = float(ev["cost_usd"])
            if isinstance(ev.get("reviewer_tokens"), dict):
                r["reviewer_costs"].append({"tokens": ev["reviewer_tokens"], "model": ev.get("reviewer_model")})
        elif name == "landed":
            out = ev.get("outcome") if ev.get("outcome") in ("landed", "rework-landed") else "landed"
            r.update(landed=True, outcome=out, rework=r["rework"] or out == "rework-landed")
        elif name in ("rejected", "rework"):
            r.update(rework=True, outcome="rework")
        elif name in ("abandoned", "escalated"):
            r.update(abandoned=True, outcome="abandoned")
        elif name == "cost" and (ev.get("role") == "reviewer" or isinstance(ev.get("tokens"), dict)):
            r["reviewer_costs"].append(ev)
        elif name in ("collected", "verified") and isinstance(ev.get("outcome"), str):
            r["outcome"] = ev["outcome"]
            if ev["outcome"] == "quota": r["quota"] = True
            elif ev["outcome"] == "no-diff": r["no_diff"] = True
    return runs


def read_runs(repo, since: float | None = None) -> dict[str, dict]:
    runs = ledger_runs(read_log(repo))
    return runs if since is None else {rid: r for rid, r in runs.items() if r["last_ts"] >= since}
