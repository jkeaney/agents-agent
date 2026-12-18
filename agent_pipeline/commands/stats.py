"""`aa stats`: empirical per-model/class metrics and orchestrator telemetry summary."""
from __future__ import annotations

import json
import time
from collections import Counter
from datetime import datetime, timezone

from ..usage import is_number
from .common import _fail, _load


def register(sub) -> None:
    p = sub.add_parser("stats", help="show empirical model metrics and orchestrator telemetry")
    p.add_argument("--since", default=None, help="window start (e.g. 7d, 24h, or ISO date)")
    p.add_argument("--runs", action="store_true", help="include per-run table (model, effort, outcome, cause, wall, tokens)")
    p.add_argument("--json", action="store_true", help="emit JSON output")


def _clean_window_share(raw) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    cleaned = {k: round(float(v), 6) for k, v in raw.items()
               if k not in ("overlap", "diagnostic") and is_number(v)}
    return cleaned or None


def _per_run_rows(runs: dict, starts: dict, since: float | None,
                  events: list[dict] | None = None, catalogue: dict | None = None) -> list[dict]:
    from ..selection.catalogue import load_catalogue
    from ..selection.route import _resolve_model
    from ..telemetry import is_review_item, run_usage_detail
    cat = load_catalogue() if catalogue is None else catalogue
    raw_shares = {ev["run_id"]: ev["window_share"] for ev in (events or ())
                  if isinstance(ev.get("run_id"), str) and isinstance(ev.get("window_share"), dict)}
    # A running worker may have a fingerprint before it has a settled attempt.
    per_run = {rid: {**ev, "first_ts": ev["ts"], "item": ev.get("item_id")}
               for rid, ev in starts.items()
               if ev.get("prompt_sha") and (since is None or ev["ts"] >= since)}
    per_run.update(runs)
    rows = []
    for r in sorted(per_run.values(), key=lambda x: (x.get("first_ts") or 0.0, x.get("run_id") or "")):
        measured = isinstance(r.get("tokens") or r.get("usage_norm") or r.get("usage"), dict)
        total, cache, remaining = run_usage_detail(r) if measured else (None, None, None)
        raw_usd = r.get("cost_usd")
        measured_usd = round(float(raw_usd), 6) if is_number(raw_usd) and raw_usd >= 0 else None
        rid = r.get("run_id")
        ws = _clean_window_share(raw_shares.get(rid) if rid in raw_shares else r.get("window_share"))
        _, model_entry = _resolve_model(r, cat)
        unpriced = (model_entry is None or not model_entry.price) and measured_usd is None
        rows.append({
            "run_id": rid,
            "item": r.get("item"),
            "class": r.get("task_class") or r.get("cls"),
            "model": r.get("model"),
            "effort": r.get("effort") or "default",
            "outcome": r.get("outcome"),
            "cause": r.get("cause"),
            "prompt_sha": starts.get(rid, {}).get("prompt_sha"),
            "wall_s": round(r["wall_s"], 1) if isinstance(r.get("wall_s"), (int, float)) else None,
            "tokens": total,
            "cache_read_tokens": cache,
            "remaining_tokens": remaining,
            "measured_cost_usd": measured_usd,
            "window_share": ws,
            "unpriced": unpriced,
            "review": is_review_item(r.get("item")),
        })
    return rows


def _window_shares(repo, m_stats: dict, runs: dict) -> None:
    """Set `window_share` on each model row: for each live measured window of the row's account,
    the sum of its runs' measured window deltas. Null when the account has no live measurement;
    a window whose runs carry no measured delta is null, never 0."""
    from ..quota import QuotaBook
    from ..config import normalize_task_class
    from ..scoring.log import read_log
    from ..selection.catalogue import canonical_runs, load_catalogue
    from ..selection.route import _is_trial, _resolve_model
    cat, now = load_catalogue(), time.time()
    book = QuotaBook(repo, readonly=True)  # cached utilization only; no provider call
    deltas = {ev["run_id"]: ev["window_share"] for ev in read_log(repo)
              if isinstance(ev.get("run_id"), str) and isinstance(ev.get("window_share"), dict)}
    by_key: dict[tuple[str, str, str], list[dict]] = {}
    for r in canonical_runs(list(runs.values()), cat):
        if not _is_trial(r): continue
        mkey, _ = _resolve_model(r, cat)
        key = (normalize_task_class(str(r.get("task_class") or r.get("cls") or "medium")), mkey, str(r.get("effort") or "default"))
        by_key.setdefault(key, []).append(deltas.get(r.get("run_id"), {}))
    live: dict[str, dict] = {}
    for cls, rows in m_stats.get("by_class", {}).items():
        for row in rows:
            model = cat.get(row.get("model"))
            if model is not None and model.account not in live:
                live[model.account] = book.utilization_status(model.account, now)
            names = live.get(model.account) if model is not None else None
            if not names:
                row["window_share"] = None
                continue
            shares = by_key.get((cls, row["model"], row["effort"]), [])
            row["window_share"] = {w: (round(sum(vals), 4) if (vals := [d[w] for d in shares if is_number(d.get(w))]) else None)
                                   for w in names}


def _attribute(m_stats: dict, runs: dict, events: list[dict]) -> None:
    """Add `by_lane` and `overrides` ({runs, landed} counts) to each model row. Lane and basis
    come from the first ledger event that carries them; older runs count as lane "none", router."""
    from ..config import normalize_task_class
    from ..selection.catalogue import canonical_runs, load_catalogue
    from ..selection.route import _is_trial, _resolve_model
    lane, basis = {}, {}
    for ev in events:
        if isinstance(ev.get("lane"), str): lane.setdefault(ev["run_id"], ev["lane"])
        if isinstance(ev.get("basis"), str): basis.setdefault(ev["run_id"], ev["basis"])
    cat, groups = load_catalogue(), {}
    for r in canonical_runs(list(runs.values()), cat):
        if not _is_trial(r): continue
        key = (normalize_task_class(str(r.get("task_class") or r.get("cls") or "medium")),
               _resolve_model(r, cat)[0], str(r.get("effort") or "default"))
        groups.setdefault(key, []).append(r)
    def count(rs): return {"runs": len(rs), "landed": sum(1 for r in rs if r.get("landed"))}
    for cls, rows in m_stats.get("by_class", {}).items():
        for row in rows:
            rs = groups.get((cls, row["model"], row["effort"]), [])
            lanes = {l: count([r for r in rs if (lane.get(r["run_id"]) or "none") == l])
                     for l in sorted({lane.get(r["run_id"]) or "none" for r in rs})}
            manual = [r for r in rs if basis.get(r["run_id"]) == "manual"]
            row["by_lane"] = lanes
            row["overrides"] = {"manual": count(manual), "router": count([r for r in rs if r not in manual])}


def _attribution_text(rows: list[dict]) -> str:
    lanes: dict[str, list[int]] = {}
    for r in rows:
        for name, c in (r.get("by_lane") or {}).items():
            tot = lanes.setdefault(name, [0, 0]); tot[0] += c["runs"]; tot[1] += c["landed"]
    ov = {k: [sum(r["overrides"][k][f] for r in rows if "overrides" in r) for f in ("runs", "landed")] for k in ("manual", "router")}
    return ("  lanes (runs/landed): " + (", ".join(f"{n} {a}/{b}" for n, (a, b) in sorted(lanes.items())) or "-")
            + " | overrides: " + ", ".join(f"{k} {a}/{b}" for k, (a, b) in ov.items()))


def _share_text(ws) -> str:
    if not isinstance(ws, dict) or not ws: return "-"
    return ",".join(f"{w}:{v:.1%}" if is_number(v) else f"{w}:-" for w, v in ws.items())


def _telemetry_window(scope: str, since: str | None, start_ts: float | None) -> str:
    if scope == "since": return f"since {since}"
    if scope == "session":
        if start_ts is None: return "orchestrator session (start not recorded)"
        return "orchestrator session from " + datetime.fromtimestamp(start_ts, timezone.utc).isoformat(timespec="seconds")
    return "all time (no orchestrator transcript found)"


def _tok_text(val) -> str:
    return f"{val:,}" if isinstance(val, int) and not isinstance(val, bool) else "unknown"


def _ratio_text(val, landed: int) -> str:
    if landed <= 0:
        return "-"
    return f"{val:,.0f}" if is_number(val) else "unknown"


def _usd_text(usd, per_usd, landed: int) -> str:
    if not is_number(usd):
        return "unmeasured"
    if landed > 0 and is_number(per_usd):
        return f"${usd:.2f} (${per_usd:.2f}/land)"
    return f"${usd:.2f} (-/land)"


def run(args) -> int:
    from ..scoring.log import ledger_runs, read_log
    from ..selection.route import model_stats
    from ..telemetry import _parse_ts, summarize_detail

    repo, cfg = _load(args)
    since_ts = _parse_ts(args.since) if args.since is not None else None
    try:
        events = read_log(repo)
        runs = ledger_runs(events)
        if since_ts is not None:
            runs = {rid: r for rid, r in runs.items() if r["last_ts"] >= since_ts}
        m_stats = model_stats(repo, cfg, runs=runs)
        rework_by_cause = Counter(r.get("cause") or "unknown" for r in runs.values()
                                  if r.get("rework") and not r.get("landed"))
        m_stats["rework_by_cause"] = dict(rework_by_cause)
        _window_shares(repo, m_stats, runs)
        _attribute(m_stats, runs, events)
        t_stats, detail = summarize_detail(repo, since=since_ts, cfg=cfg)
        t_stats.update(
            review_tokens=detail["roles"]["review"]["total"],
            worker_cache_read_tokens=detail["worker_cache_read_tokens"],
            landed_builders=detail["landed_builders"],
            **{k: detail[k] for k in ("repeat_reads", "repeat_reads_withheld", "repeat_read_count", "worker_overlap",
                                     "polling", "gate_watch", "double_read_count_label", "orchestrator_activities", "wrapped_unreadable")},
            roles=detail["roles"],
            totals=detail["totals"],
            legacy_tokens_per_landing=detail["legacy_tokens_per_landing"],
            units=detail["units"],
            tokens_include_cache_read=True,
        )
        run_rows = None
        if getattr(args, "runs", False):
            starts = {ev["run_id"]: ev for ev in events if ev["event"] == "start"}
            run_rows = _per_run_rows(runs, starts, since_ts, events=events)
    except Exception as exc:
        return _fail(str(exc), 2)
    windows = {"runs": f"since {args.since}" if since_ts is not None else "all time",
               "telemetry": _telemetry_window(detail["scope"], args.since, detail["start_ts"])}

    if args.json:
        payload = {"models": m_stats, "telemetry": t_stats, "windows": windows}
        if run_rows is not None:
            payload["runs"] = run_rows
        print(json.dumps(payload))
        return 0

    totals = m_stats.get("totals", {})
    print(f"RUNS ({windows['runs']}): {totals.get('runs', 0)} total | landed {totals.get('landed', 0)} | "
          f"rework {totals.get('rework', 0)} | abandoned {totals.get('abandoned', 0)}")
    if rework_by_cause:
        print("  Rework by cause " + ", ".join(f"{cause}={count}" for cause, count in sorted(rework_by_cause.items())))
    by_class = m_stats.get("by_class", {})
    for cls, rows in by_class.items():
        if not rows:
            continue
        print(f"\n[{cls}] (routing $/land is list-price estimate from token volume)")
        print(_attribution_text(rows))
        for r in rows:
            model = f"{r.get('model', '?')}@{r.get('effort', '-')}"
            trials = r.get("trials", r.get("runs", 0))
            landed = r.get("landed", 0)
            fpr = r.get("first_pass_rate")
            fpr_s = f"{fpr:.0%}" if isinstance(fpr, (int, float)) else "-"
            ecpl = r.get("effective_cost_per_landed")
            ecpl_s = f"${ecpl:.2f}/land" if isinstance(ecpl, (int, float)) else "-"
            wall = r.get("median_wall_s")
            wall_s = f"{wall:.0f}s" if isinstance(wall, (int, float)) else "-"
            flag = " [demoted]" if r.get("demoted") else ""
            print(f"  {model:<30} trials={trials:<3} landed={landed:<3} fpr={fpr_s:<4} wall={wall_s:<6} {ecpl_s}"
                  f"  share={_share_text(r.get('window_share'))}{flag}")
            if isinstance(fp := r.get("first_pass"), dict) and isinstance(ex := r.get("first_pass_excl_package"), dict):
                lo, hi = fp["wilson95"]
                line = (f"    first-pass {fp['successes']}/{fp['trials']} "
                        f"({ex['successes']}/{ex['trials']} excl. package) 95% {lo:.2f}-{hi:.2f}")
                dm = r.get("demotion") or {}
                if dm.get("demoted"):
                    line += f"  demoted by {dm['trigger']} over {dm['window_trials']} trials (min {dm['min_trials']})"
                print(line)

    if run_rows is not None:
        print("\nPER-RUN")
        for r in run_rows:
            m = f"{r.get('model') or '?'}@{r.get('effort') or '-'}"
            wall_s = f"{r['wall_s']:.0f}s" if isinstance(r.get("wall_s"), (int, float)) else "-"
            tok_s = f"{r['tokens']:,}" if isinstance(r.get("tokens"), int) else "-"
            split_s = (f" cache_read={_tok_text(r.get('cache_read_tokens'))} remaining={_tok_text(r.get('remaining_tokens'))}"
                       if isinstance(r.get("tokens"), int) else "")
            usd_s = f" usd=${r['measured_cost_usd']:.2f}" if isinstance(r.get("measured_cost_usd"), (int, float)) else ""
            share_s = f" share={_share_text(r.get('window_share'))}"
            unpriced_s = " unpriced" if r.get("unpriced") else ""
            cause_s = f" cause={r['cause']}" if r.get("cause") else ""
            review_s = " [review]" if r.get("review") else ""
            print(f"  {str(r.get('run_id') or '-'):<16} {str(r.get('item') or '-'):<12} {str(r.get('class') or '-'):<6} "
                  f"{m:<26} {str(r.get('outcome') or '-'):<10} wall={wall_s:<6} tok={tok_s}{split_s}{usd_s}{share_s}{unpriced_s}{cause_s}{review_s}")

    landed_b = t_stats.get("landed_builders", 0)
    tpl = t_stats.get("tokens_per_landing")
    tpl_s = f"{tpl:,.0f}" if isinstance(tpl, (int, float)) else "-"
    legacy_label = (t_stats.get("legacy_tokens_per_landing") or {}).get(
        "label", "legacy (orchestrator + subagent) / landed_builders"
    )
    print(f"\nTELEMETRY (window: {windows['telemetry']}; tokens include cache_read; "
          f"token volume != measured USD; landed_builders={landed_b})")
    print(f"  {legacy_label}={tpl_s}")
    print("  roles (token volume vs measured USD):")
    role_rows = [*((name, t_stats["roles"][name]) for name in ("orchestrator", "subagent", "builder", "review")),
                 ("all", t_stats["totals"])]
    for name, role in role_rows:
        pl = role["per_landed_builder"]
        print(f"    {name:<13} total={role['total']:,}  cache_read={_tok_text(role['cache_read'])}  "
              f"remaining={_tok_text(role['remaining'])}  "
              f"per_landed={_ratio_text(pl['total'], landed_b)} "
              f"(cache_read={_ratio_text(pl['cache_read'], landed_b)}, remaining={_ratio_text(pl['remaining'], landed_b)})  "
              f"measured_usd={_usd_text(role['measured_cost_usd'], pl['measured_cost_usd'], landed_b)}"
              + (f"  unmeasured_runs={role['unmeasured_runs']}" if role.get("unmeasured_runs") else ""))
    if isinstance(acts := t_stats.get("orchestrator_activities"), dict):
        print("  orchestrator activities:")
        for name in ("shaping_repair", "dispatch", "wait_poll", "gate_verify", "other"):
            if not isinstance(act := acts.get(name), dict):
                continue
            print(f"    {name:<15} turns={act['turns']:<4} total={act['total']:,}  "
                  f"cache_read={_tok_text(act['cache_read'])}  remaining={_tok_text(act['remaining'])}  "
                  f"per_landed={_ratio_text(act['per_landed_builder'], landed_b)}")
    if isinstance(acts, dict) and acts.get("unattributed", {}).get("total"):
        print(f"    unattributed={acts['unattributed']['total']}")
    print(f"  worker_tokens={t_stats.get('worker_tokens', 0):,}  "
          f"review_tokens={t_stats.get('review_tokens', 0):,}  "
          f"double_reads={t_stats.get('double_read_count', 0)}  "
          f"rework_loops={t_stats.get('rework_loops', 0)}")
    rr, wo, po, gw = (t_stats[k] for k in ("repeat_reads", "worker_overlap", "polling", "gate_watch"))
    print(f"  repeat reads: {t_stats['repeat_read_count']} across {len(rr)} shown file(s)"
          + (f" (top {rr[0]['path']} {rr[0]['reads']}x)" if rr else "") + f"; withheld={t_stats['repeat_reads_withheld']}")
    print(f"  worker overlap: {wo['files']} file(s) re-read after a green worker diff; withheld={wo['withheld']}")
    print(f"  polling turns: {po['turns']} (" + ", ".join(f"{k}={v}" for k, v in po["commands"].items()) + ")")
    print(f"  gate-watch turns: {gw['turns']} (tokens={_tok_text(gw['tokens'])}; mixed_turns={gw['mixed_turns']})")
    for w in t_stats.get("warnings", []):
        print(f"  warning: {w}")
    return 0
