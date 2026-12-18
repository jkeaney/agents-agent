"""`ap status` (in-flight runs, quota windows, orphan check) and local crash diagnosis."""
from __future__ import annotations

import os, subprocess, time
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path

from . import supervisor, worktree
from .config import Config, QuotaCfg, resolve_report_zone
from .executors import EXECUTORS
from .quota import QuotaBook, USAGE_PROBE_INTERVAL_S
from .state import (LIVENESS_STATES, LOCK_GRACE_SECONDS, LockHeld, OrchestratorLock, _lock_is_live,
                    append_log, fingerprint_matches, foreign_live, in_flight, is_foreign, list_runs,
                    pending_record, held_runs, resource_occupancy, pid_alive, save_run, state_dir)


def _to_epoch(ts) -> float | None:
    if ts is None or isinstance(ts, bool): return None
    if isinstance(ts, (int, float)): return float(ts)
    if isinstance(ts, datetime): return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).timestamp()
    if isinstance(ts, str):
        try: dt = datetime.fromisoformat(ts); return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
        except ValueError: return None
    return None


_iso = lambda ts: None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat()


def local_time(ts, zone: tzinfo | None = None) -> str:
    if (epoch := _to_epoch(ts)) is None: return "reset time unknown"
    return datetime.fromtimestamp(epoch, tz=zone or resolve_report_zone(None)).strftime("%a %b %-d, %H:%M %Z").rstrip()


def until(resets_at, now) -> str:
    r_s, n_s = _to_epoch(resets_at), _to_epoch(now)
    if r_s is None or n_s is None or r_s <= n_s: return "reset time unknown"
    if (diff := r_s - n_s) < 3600: return "under 1h"
    w, rem = divmod(int(diff // 3600), 168); d, h = divmod(rem, 24)
    return " ".join([f"{v}{u}" for v, u in ((w, "w"), (d, "d"), (h, "h")) if v > 0][:2]) or "under 1h"


def _fmt_age(seconds: float) -> str:
    s = max(0, int(seconds)); h, rem = divmod(s, 3600); m, sec = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else (f"{m}m{sec:02d}s" if m else f"{sec}s")


def _quota_section(repo: Path, cfg: Config, now: float) -> dict:
    held = QuotaBook(repo, cfg.quota, readonly=True).persisted_windows()
    cfgs, rules = dict(cfg.quota), QuotaBook(repo, {}, readonly=True)
    for acct, names in held.items():
        if acct not in cfgs and names and rules._reader_kind(acct) is None: cfgs[acct] = QuotaCfg(windows=names)
    book = QuotaBook(repo, cfgs, readonly=True)
    accounts = sorted({*held, *cfg.quota, *(s.account for s in EXECUTORS.values()), *(p.account for p in cfg.profiles.values())})
    out = {}
    for acct in accounts:
        readings = book.utilization_status(acct, now)
        raw = book._read_raw().get(acct, {}).get("utilization", {})
        wins = [{**w, "anchor": _iso(w["anchor"]), "paused_until": _iso(w["paused_until"]), "reopened_at": _iso(w["reopened_at"]),
                 "used_fraction": (rd := readings.get(w["name"], {})).get("value"), "resets_at": _iso(rd.get("resets_at")),
                 "sampled_at": _iso(rd.get("ts")), "age_s": (age := max(0.0, now - rd["ts"]) if rd else None),
                 "source": raw.get(w["name"], {}).get("source") if rd else None,
                 **({"stale": True} if age is not None and age > DRIVER_STALE_S else {})}
                for w in book.window_status(acct, now)]
        pools = {n.split(":", 1)[1] for n in {*readings, *(w["name"] for w in wins)} if ":" in n}
        out[acct] = {"status": book.status(acct, now), "headroom": round(book.headroom(acct, now), 4), "windows": wins,
                     **({"stale": True} if any(w.get("stale") for w in wins) else {}),
                     **({"pools": {p: {"status": book.status(acct, now, groups=(p,)), "headroom": round(book.headroom(acct, now, groups=(p,)), 4)} for p in sorted(pools)}} if pools else {})}
    return out


def _run_row(r, now: float) -> dict:
    return {"id": r.item_id, "run_id": r.run_id, "executor": r.executor, "model": r.model, "cls": r.cls,
            "state": r.state, "outcome": r.outcome, "worktree": r.worktree, "resources": list(r.resources or ()),
            "age_s": round(now - r.started, 1) if r.started else None,
            "last_event_s": round(now - r.last_event_ts, 1) if r.last_event_ts else None,
            "events_seen": r.events_seen, "tool_calls": r.tool_calls,
            "tokens": (r.usage_norm or {}).get("total") if isinstance(r.usage_norm, dict) else None}


DRIVER_STALE_S = 900


def _driver_section(repo: Path, cfg: Config, now: float) -> dict:
    from . import telemetry
    acct, session = telemetry.driver_session(repo)
    wins, reached = [], False
    q = cfg.quota.get(acct) if acct else None
    if acct:
        for name, rd in sorted(QuotaBook(repo, cfg.quota, readonly=True).utilization_status(acct, now).items()):
            age = round(max(0.0, now - rd["ts"]), 1)
            wins.append({"name": name, "used_fraction": rd["value"], "resets_at": _iso(rd.get("resets_at")), "age_s": age,
                         **({"stale": True} if age > DRIVER_STALE_S else {})})
            reached = reached or (q is not None and q.reserve_for_orchestrator and rd["value"] >= q.reserve_at)
    on = bool(q and q.reserve_for_orchestrator)
    return {"account": acct, "session": session, "windows": wins,
            "reserve": {"enabled": on, "reserve_at": q.reserve_at if on else None, "reached": reached if on else False}}


def format_driver(d: dict, now: float | None = None) -> str:
    now_s = float(time.time() if now is None else now)
    if not d.get("account"): return "driver: none detected"
    tok = d["session"].get("tokens")
    bits = [f"driver: {d['account']}", f"session={'unknown' if tok is None else tok}"]
    session = d["session"]
    if session.get("model") is not None:
        bits.append(f"model={session['model']}@{session.get('effort')}")
    if session.get("context_used") is not None and session.get("context_window") is not None:
        bits.append(f"ctx={session['context_used']}/{session['context_window']}")
    for w in d["windows"]:
        pct = "?" if w["used_fraction"] is None else round(w["used_fraction"] * 100)
        when = until(w["resets_at"], now_s) if w.get("resets_at") else "reset time unknown"
        bits.append(f"{w['name']}={pct}% resets {when}" + (" (stale)" if w.get("stale") else ""))
    r = d["reserve"]
    bits.append(f"reserve={'on at ' + str(round(r['reserve_at'] * 100)) + '%' if r['enabled'] else 'off'}")
    return " ".join(bits)


def roles_section(cfg: Config, catalogue=None, down: set[str] | frozenset = frozenset()) -> dict:
    """Who drives, builds and reviews; `down` accounts are dropped from reviewers before gaps are found."""
    from .selection import roles
    from .selection.catalogue import load_catalogue
    cat = load_catalogue() if catalogue is None else catalogue
    built = {(cat[k].account, cat[k].family) for k in roles.pool(cfg, cat, "worker")}
    review = {(cat[k].account, cat[k].family) for k in roles.pool(cfg, cat, "reviewer") if cat[k].account not in down}
    workers, reviewers = {a for a, _ in built}, {a for a, _ in review}
    # A worker account is a gap when one of its families has no reviewer on another account and of another family.
    gaps = {a for a, f in built if not any(ra != a and rf != f for ra, rf in review)}
    return {"orchestrator": cfg.roles.orchestrator, "workers": sorted(workers), "reviewers": sorted(reviewers),
            "review_gaps": sorted(gaps)}


def status(repo, cfg: Config, now: float | None = None, driver: bool = False) -> dict:
    repo, now = Path(repo), float(time.time() if now is None else now)
    from . import telemetry
    absolute, resolved = Path(os.path.abspath(repo)), repo.resolve()
    aliases = (resolved,) if absolute == resolved else (resolved, absolute)
    host_path = None if cfg.roles.orchestrator else telemetry._host_path(aliases)
    acct = cfg.roles.orchestrator or (host_path[0] if host_path else None)
    if acct:
        book = QuotaBook(repo, cfg.quota)
        readings = book.utilization_status(acct, now)
        if not readings or now - max(rd["ts"] for rd in readings.values()) > USAGE_PROBE_INTERVAL_S:
            book.refresh_usage(now, accounts={acct}, cfg=cfg, respect_probe_switches=True)
    live = in_flight(repo)
    rows = [_run_row(r, now) for r in live]
    pending = [_run_row(r, now) for r in pending_record(repo)]
    held = [{"run_id": r.run_id, "item_id": r.item_id, "hold_reason": r.hold_reason,
             "age_s": round(now - r.started, 1) if r.started else None} for r in held_runs(repo)]
    foreign = [{"run_id": r.run_id, "item_id": r.item_id, "host": r.host, "age_s": round(now - r.started, 1) if r.started else None}
               for r in foreign_live(repo)]
    occupancy = resource_occupancy(repo, cfg.limits.resources)
    out = {"in_flight": rows, "pending_record": pending, "held": held, "wip": len(rows), "wip_cap": cfg.limits.max_parallel,
           "queued": sum(r.state == "queued" for r in live), "resources": occupancy,
           "foreign": foreign, "orphans": supervisor.find_orphans(repo, now), "quota": _quota_section(repo, cfg, now),
           "roles": roles_section(cfg)}
    if driver: out["driver"] = _driver_section(repo, cfg, now)
    return out


def _fmt_run(r: dict) -> str:
    bits = [f"{r['executor']}/{r['model']}", _fmt_age(r["age_s"] or 0)]
    if r.get("last_event_s") is not None: bits.append(f"last={_fmt_age(r['last_event_s'])}")
    if r.get("tool_calls"): bits.append(f"tools={r['tool_calls']}")
    return f"{r['run_id']}({','.join(bits)})"


def _window_fraction(w: dict) -> float | None:
    frac = w.get("used_fraction")
    if frac is None:
        frac = w.get("share")
    if frac is None and w.get("limit"):
        frac = min(1.0, max(0.0, (w.get("used") or 0) / w["limit"]))
    return frac


def _is_unmetered_account(q: dict) -> bool:
    if q.get("status") != "open":
        return False
    wins = q.get("windows") or []
    return all(_window_fraction(w) is None and w.get("limit") is None for w in wins)


def _account_headroom_label(q: dict) -> str:
    return "unmetered" if _is_unmetered_account(q) else f"{round(q['headroom'] * 100)}%"


def format_compact(st: dict) -> str:
    def token(a, q):
        different = [(p, v) for p, v in sorted(q.get("pools", {}).items()) if v["status"] != q["status"]]
        age = max((w["age_s"] for w in q.get("windows", []) if w.get("stale") and w.get("age_s") is not None), default=0)
        if different:
            label = "[" + ", ".join(f"{p}:{v['status']}({round(v['headroom'] * 100)}%)" for p, v in different) + "]"
            if q.get("stale"): label += f" (sampled {_fmt_age(age)} ago)"
        else:
            label = f"({_account_headroom_label(q)}" + (f", sampled {_fmt_age(age)} ago" if q.get("stale") else "") + ")"
        return f"{a}:{q['status']}{label}"
    q_parts = [token(a, q) for a, q in sorted(st["quota"].items())]
    pending_str = f" pending_record={len(st['pending_record'])}" if st.get("pending_record") else ""
    held_str = f" held={len(st['held'])}" if st.get("held") else ""
    foreign_str = f" foreign={len(st['foreign'])}" if st.get("foreign") else ""
    queued_str = f" queued={st['queued']}" if st.get("queued") or st.get("resources") else ""
    res_str = (" resources=[" + ", ".join(f"{n}:{o['used']}/{o['limit']}" for n, o in st["resources"].items()) + "]") if st.get("resources") else ""
    runs_str = " runs=[" + ", ".join(_fmt_run(r) for r in st["in_flight"]) + "]" if st["in_flight"] else ""
    r = st.get("roles")
    roles_str = "" if r is None else (f" roles=[orchestrator:{r['orchestrator'] or 'none'} workers:{len(r['workers'])} reviewers:{len(r['reviewers'])}]"
                                      + (f" review-gap:{','.join(r['review_gaps'])}" if r["review_gaps"] else ""))
    return f"in_flight={st['wip']}/{st['wip_cap']}{queued_str}{pending_str}{held_str}{foreign_str}{res_str} orphans={len(st['orphans'])} quota=[{', '.join(q_parts)}]{roles_str}{runs_str}"


def format_quota(st: dict, now: float | None = None) -> str:
    now_s = float(time.time() if now is None else now)
    quota = st.get("quota") or {}
    if not quota:
        return "No quota accounts configured."
    lines: list[str] = []
    for acct, q in sorted(quota.items()):
        lines.append(f"{acct}  {q['status']} ({_account_headroom_label(q)})")
        wins = q.get("windows") or []
        width = max((len(w["name"]) for w in wins), default=0)
        for w in wins:
            frac = _window_fraction(w)
            w_state = w.get("state") or "open"
            parts: list[str] = []
            if frac is not None:
                rem = round(max(0.0, 1.0 - frac) * 100)
                parts.append(f"{rem}% left")
                if w_state != "open":
                    parts.append(w_state)
            elif w_state != "open":
                parts.append(w_state)
            else:
                parts.append("unmetered")
            reset_ts = w.get("resets_at") or w.get("paused_until")
            if reset_ts:
                cd = until(reset_ts, now_s)
                parts.append(f"resets in {cd}" if cd != "reset time unknown" else cd)
            lines.append(f"  {w['name']:<{width}}  {', '.join(parts)}")
    return "\n".join(lines)


@dataclass
class Finding:
    text: str; state: str = "problem"
    @property
    def line(self) -> str: return {"fixed": "fixed: ", "info": "note: ", "warn": "warning: "}.get(self.state, "") + self.text


def _tree_state(path: Path) -> str:
    if not Path(path).is_dir(): return "clean"
    try: res = subprocess.run(["git", "-C", str(path), "status", "--porcelain=v1", "--untracked-files=all"], capture_output=True, text=True)
    except OSError: return "unknown"
    return "unknown" if res.returncode != 0 else ("dirty" if res.stdout.strip() else "clean")


def _group_alive(pgid: int | None) -> bool:
    if not pgid or pgid <= 1: return False
    try: os.killpg(pgid, 0); return True
    except OSError: return False


def _check_lock(repo: Path, fix: bool, out: list[Finding]) -> OrchestratorLock | None:
    path, stale, live, pid = state_dir(repo) / "orchestrator.lock", False, False, None
    if path.exists(): held, pid = _lock_is_live(path); stale, live = not held, held and pid is not None
    if not fix:
        if stale: out.append(Finding(f"orchestrator lock held by dead pid {pid}: `aa doctor --fix` reclaims it"))
        elif live: out.append(Finding(f"orchestrator lock held by live pid {pid}", "info"))
        return None
    lock = OrchestratorLock(repo, wait_s=0)
    try: lock.__enter__()
    except LockHeld as exc: out.append(Finding(f"orchestrator lock held by live pid {exc.pid}: reporting only", "info")); return None
    if stale: out.append(Finding(f"orchestrator lock held by dead pid {pid}: reclaimed", "fixed"))
    return lock


def _survivor_finding(prefix: str, pgid: int, leader_confirmed_absent: bool) -> tuple[Finding | None, list[int]]:
    """A manual `kill` is only ever suggested once the leader (pid == pgid) is confirmed
    gone: while it is still alive, a failed verification means the pgid was reused by an
    unrelated program, and naming its members for a by-hand kill would target that program."""
    survivors = supervisor._group_member_pids(pgid)
    if not survivors: return None, survivors
    if not leader_confirmed_absent:
        return Finding(f"{prefix}; leader present but unverified: left alone", "info"), survivors
    kill_cmd = "kill -9 " + " ".join(map(str, survivors))
    return Finding(f"{prefix}; surviving pid(s) {', '.join(map(str, survivors))} left "
                    f"running: run `{kill_cmd}` by hand to clear them", "info"), survivors


def _check_groups(repo: Path, fix: bool, out: list[Finding]) -> None:
    for rec in list_runs(repo):
        if not rec.pgid or rec.pgid == os.getpgrp() or is_foreign(rec): continue
        supervisor._reap(rec.supervisor_pid)
        live = pid_alive(rec.supervisor_pid) and fingerprint_matches(rec.supervisor_fingerprint, rec.supervisor_pid)
        if live or not _group_alive(rec.pgid): continue
        what = f"executor process group {rec.pgid} of run {rec.run_id} has no live supervisor"
        ok, why = supervisor.verify_group_owner(rec.pgid, rec.pgid_fingerprint)
        leader_gone = not pid_alive(rec.pgid)
        if rec.state not in LIVENESS_STATES:
            if not fix:
                if ok:
                    out.append(Finding(f"{what}; state is {rec.state}: `aa doctor --fix` kills it and clears pgid", "info"))
                else:
                    finding, survivors = _survivor_finding(f"{what}; state is {rec.state}", rec.pgid, leader_gone)
                    if survivors: out.append(finding)
                    else: out.append(Finding(f"{what}; state is {rec.state}: `aa doctor --fix` clears stale pgid ({why})", "info"))
            else:
                if ok:
                    supervisor._kill_group(None, rec.pgid)
                    append_log(repo, {"ts": time.time(), "event": "doctor-killed-group", "run_id": rec.run_id, "pgid": rec.pgid})
                finding, survivors = _survivor_finding(f"{what}; state is {rec.state}", rec.pgid, not pid_alive(rec.pgid))
                if survivors: out.append(finding)
                else:
                    rec.pgid = None; rec.pgid_fingerprint = None; save_run(repo, rec)
                    out.append(Finding(f"{what}; state is {rec.state}: {'killed and ' if ok else ''}cleared stale pgid", "fixed"))
            continue
        if not ok:
            finding, survivors = _survivor_finding(f"{what}, but {why}", rec.pgid, leader_gone)
            out.append(finding if survivors else Finding(f"{what}, but {why}; left alone", "info"))
        elif not fix: out.append(Finding(f"{what}: `aa doctor --fix` kills it"))
        else:
            supervisor._kill_group(None, rec.pgid)
            append_log(repo, {"ts": time.time(), "event": "doctor-killed-group", "run_id": rec.run_id, "pgid": rec.pgid})
            rec.pgid = None; rec.pgid_fingerprint = None; save_run(repo, rec)
            out.append(Finding(f"{what}: killed it", "fixed"))


def _check_foreign(repo: Path, out: list[Finding]) -> None:
    for rec in foreign_live(repo):
        out.append(Finding(f"run {rec.run_id} is {rec.state} on host {rec.host}: foreign, left alone", "info"))


def _check_orphans(repo: Path, fix: bool, now: float | None, out: list[Finding]) -> None:
    orphans = supervisor.find_orphans(repo, now)
    swept = set(supervisor.sweep_orphans(repo, now)) if fix and orphans else set()
    for rid in orphans:
        if rid in swept: out.append(Finding(f"run {rid} supervisor dead: marked orphaned", "fixed"))
        elif fix: out.append(Finding(f"run {rid} settled while sweep ran", "fixed"))
        else: out.append(Finding(f"run {rid} supervisor dead: `aa doctor --fix` marks it orphaned"))


def _check_strays(repo: Path, cfg: Config, fix: bool, out: list[Finding]) -> None:
    runs = list_runs(repo)
    rec_trees, rec_branches, root = {Path(r.worktree).resolve() for r in runs if r.worktree}, {r.branch for r in runs if r.branch}, worktree.default_root(repo).resolve()
    entries, cur = [], {}
    for line in worktree._git(repo, "worktree", "list", "--porcelain", check=False).splitlines() + [""]:
        if not line:
            if cur: entries.append(cur); cur = {}
        elif line.startswith("worktree "): cur["path"] = line[9:]
        elif line.startswith("branch refs/heads/"): cur["branch"] = line[18:]
    for e in entries[1:]:
        path, branch = Path(e["path"]).resolve(), e.get("branch")
        if path in rec_trees or not ((branch or "").startswith("task/") and root in path.parents): continue
        if not fix: out.append(Finding(f"stray worktree {path} has no run record")); continue
        ahead = worktree._git(repo, "rev-list", "--count", f"{cfg.trunk}..{branch or 'HEAD'}", check=False)
        if _tree_state(path) == "clean" and ahead.isdigit() and int(ahead) == 0:
            worktree.remove(repo, path, branch or ""); out.append(Finding(f"stray worktree {path}: removed", "fixed"))
        else: out.append(Finding(f"stray worktree {path} has work; left in place", "info"))
    for br in worktree._git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/task/", check=False).splitlines():
        if br and br not in rec_branches and not worktree._checked_out(repo, br):
            if not fix: out.append(Finding(f"stray branch {br} has no run record"))
            elif (ahead := worktree._git(repo, "rev-list", "--count", f"{cfg.trunk}..{br}", check=False)).isdigit() and int(ahead) == 0:
                worktree._git(repo, "branch", "-D", br, check=False); out.append(Finding(f"stray branch {br}: removed", "fixed"))


def _check_leftovers(repo: Path, fix: bool, out: list[Finding]) -> None:
    sd, cutoff = state_dir(repo), time.time() - LOCK_GRACE_SECONDS
    for f in sorted([*sd.glob(".lock.*.tmp"), *sd.glob("orchestrator.lock.reclaim.*")]):
        try:
            if f.stat().st_mtime > cutoff: continue
        except FileNotFoundError: continue
        if not fix: out.append(Finding(f"leftover lock file {f.name}"))
        else: f.unlink(missing_ok=True); out.append(Finding(f"leftover lock file {f.name}: removed", "fixed"))


def diagnose(repo, cfg: Config, fix: bool = False, now: float | None = None) -> list[Finding]:
    repo, out = Path(repo), []
    if not state_dir(repo, create=False).is_dir() and not fix: return out
    lock = _check_lock(repo, fix, out); fix = fix and lock is not None
    try:
        _check_groups(repo, fix, out); _check_foreign(repo, out); _check_orphans(repo, fix, now, out)
        _check_strays(repo, cfg, fix, out); _check_leftovers(repo, fix, out)
    finally:
        if lock is not None: lock.__exit__(None, None, None)
    return out


def models_note(cfg: Config) -> str | None:
    if os.environ.get("AP_MODELS_CHECK", "").lower() == "off": return None
    from . import models_check
    return models_check.doctor_note(cfg)
