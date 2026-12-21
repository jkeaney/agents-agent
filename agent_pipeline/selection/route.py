"""Empirical cheapest-capable model router with bounded exploration."""
from __future__ import annotations

import fcntl
import time
from collections import Counter, defaultdict
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from statistics import median

from .. import executors, state
from ..commands.record import PACKAGE_CAUSES
from ..config import DEFAULT_EXECUTORS, EXECUTOR_NAMES, PROFILE_PREFIX, ConfigError, QuotaCfg, normalize_task_class
from ..executors import profile_key_missing
from ..quota import MEASURED_FULL, QuotaBook, window_matches
from ..scoring.log import ledger_runs, read_log, read_runs, wall_seconds
from ..status import _fmt_age, until
from ..telemetry import is_review_item
from ..usage import is_finite_number
from .catalogue import Model, canonical_runs, catalogue_row, load_catalogue

NON_MODEL_CAUSES = (*PACKAGE_CAUSES, "environment")
MIN_TRIALS, EXPLORE_EVERY = 3, 4
DEMOTION_THRESHOLD = 0.5
DEMOTION_COOLDOWN_RUNS = 20
DEMOTION_MAX_AGE_DAYS = 30
CACHE_READ_PRICE_FRACTION = 0.1


@dataclass
class Recommendation:
    model: str
    effort: str
    reason: str
    exploratory: bool = False
    candidates: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def enabled_by_project(m: Model, cfg) -> bool:
    return not _project_disabled_reason(m, cfg)


def _project_disabled_reason(m: Model, cfg) -> str:
    if not m.offered: return "disabled"
    disabled = set(getattr(cfg, "disabled_models", ()) or ())
    if m.key in disabled or m.model_id in disabled: return "disabled"
    enabled = set(getattr(cfg, "enable_models", ()) or ())
    if not (m.enabled or m.key in enabled or m.model_id in enabled): return "disabled"
    if m.executor in getattr(cfg, "enabled_executors", DEFAULT_EXECUTORS): return ""
    return "disabled" if m.executor.startswith(PROFILE_PREFIX) else "executor not enabled"


def _allow_metered(m: Model, cfg) -> bool:
    if m.cost != "api": return True
    am = getattr(cfg, "allow_metered", False)
    if isinstance(am, bool): return am
    if isinstance(am, (list, tuple, set, frozenset)):
        return m.key in am or m.model_id in am or m.executor in am
    return False


def _has_purpose(m: Model, tag: str) -> bool:
    return tag in ((m.tags or {}).get("purpose") or ())


def _ref_price(m: Model) -> float:
    p = m.price or {}
    inp, outp = float(p.get("input") or 0.0), float(p.get("output") or 0.0)
    if p:
        return (inp + 3.0 * outp) / 4.0
    tags = {tag for group in (m.tags or {}).values() for tag in group}
    if m.cost == "api" or tags & {"frontier", "cost-high"}: return 20.0
    if tags & {"coding", "cost-mid"}: return 8.0
    if tags & {"fast", "cheap", "cost-low"}: return 1.0
    return 8.0


def _tier_rank(m: Model) -> tuple[int, float]:
    return (0 if m.cost in ("flat", "included") else 1 if m.cost in ("plan", "subscription") else 2), _ref_price(m)


def token_rates(price: dict | None) -> dict[str, float]:
    """Known USD/1M rates per token category; absent cache rates derive from the input rate."""
    p = price or {}
    rates = {k: float(p[k]) for k in ("input", "output", "cache_read", "cache_write") if p.get(k) is not None}
    if "input" in rates:
        ratio = p.get("cache_write_ratio")
        rates.setdefault("cache_read", rates["input"] * CACHE_READ_PRICE_FRACTION)
        rates.setdefault("cache_write", rates["input"] * float(1.25 if ratio is None else ratio))
    return rates


def _tokens_usd(tok: dict | None, m: Model | None) -> float | None:
    if not isinstance(tok, dict) or m is None or not m.price: return None
    if all(tok.get(k) is None for k in ("input", "output", "cache_read", "cache_write")):
        count = tok.get("total")
        if isinstance(count, (int, float)) and not isinstance(count, bool):
            return count * _ref_price(m) / 1_000_000.0
        return None
    rates = token_rates(m.price)
    return sum((tok.get(k) or 0) * rates.get(k, 0.0) for k in ("input", "output", "cache_read", "cache_write")) / 1_000_000.0


def _run_cost_usd(run: dict, m: Model | None, cat: dict[str, Model]) -> float | None:
    total = _tokens_usd(run.get("tokens") or run.get("usage_norm"), m)
    raw_cost = run.get("cost_usd")
    recorded = float(raw_cost) if is_finite_number(raw_cost) and raw_cost >= 0 else None
    if total is None: return recorded
    for rev in run.get("reviewer_costs") or ():
        if not isinstance(rev, dict): continue
        rm = catalogue_row(cat, str(rev["model"])) if rev.get("model") else m
        rtok = rev.get("tokens")
        if rtok and (not rm or not rm.price): return recorded
        if isinstance(rtok, dict): total += _tokens_usd(rtok, rm) or 0.0
        elif isinstance(rtok, (int, float)) and not isinstance(rtok, bool) and rm:
            total += (float(rtok) * _ref_price(rm)) / 1_000_000.0
    return recorded if total == 0.0 and recorded is not None else total


def _resolve_model(run: dict, cat: dict[str, Model]) -> tuple[str, Model | None]:
    name, ex = str(run.get("model") or ""), str(run.get("executor") or "")
    if (m := catalogue_row(cat, name)) is not None: return m.key, m
    if ex and name:
        for k, row in cat.items():
            if row.executor == ex and row.model_id == name: return k, row
    return (name or ex or "unknown"), None


def _run_ts(r: dict) -> float:
    ts = r.get("last_ts") if r.get("last_ts") is not None else r.get("first_ts")
    return float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else 0.0


def _is_trial(r: dict) -> bool:
    return (bool(r.get("outcome")) and r.get("outcome") not in ("cancelled", "quota")
            and not r.get("quota") and not is_review_item(r.get("item")))


def wilson95(successes: int, trials: int) -> list[float]:
    """95% Wilson score interval for a binomial proportion; [0, 1] at zero trials."""
    if trials <= 0: return [0.0, 1.0]
    z, p = 1.959964, successes / trials
    denom = 1 + z * z / trials
    centre = (p + z * z / (2 * trials)) / denom
    half = z * ((p * (1 - p) / trials + z * z / (4 * trials * trials)) ** 0.5) / denom
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def _first_pass_evidence(items: list[dict]) -> dict:
    succ = sum(1 for r in items if r.get("landed") and not r.get("rework"))
    n = len(items)
    return {"successes": succ, "trials": n, "rate_smoothed": round((succ + 1) / (n + 2), 4),
            "rate_raw": round(succ / n, 4) if n else None, "wilson95": wilson95(succ, n)}


def _first_attempts(items: list[dict]) -> list[dict]:
    """One trial per item: its first attempt (retries and repeats are dropped)."""
    seen: set = set()
    out = []
    for r in items:
        if int(r.get("attempt", 1) or 1) > 1: continue
        if (item := r.get("item")) is not None:
            if item in seen: continue
            seen.add(item)
        out.append(r)
    return out


def _demotion_status(
    items: list[dict],
    bucket_key: tuple[str, str, str],
    tc_seq: list[tuple[tuple[float, int], tuple[str, str, str]]],
    cutoff_ts: float,
    *,
    floor: int = MIN_TRIALS,
) -> tuple[dict | None, bool]:
    """Return demotion evidence, if demoted, and whether a retest is due."""
    recent = [r for r in items if _run_ts(r) >= cutoff_ts and r.get("cause") not in NON_MODEL_CAUSES]
    r_trials = len(recent)
    if r_trials < floor:
        return None, False
    r_first_pass = sum(1 for r in recent if r.get("landed") and not r.get("rework") and int(r.get("attempt", 1) or 1) <= 1)
    r_fpr = round((r_first_pass + 1) / (r_trials + 2), 4)
    r_no_diff = sum(1 for r in recent if r.get("no_diff"))
    r_ndr = round(r_no_diff / r_trials, 4)
    if not (r_ndr >= DEMOTION_THRESHOLD or r_fpr < DEMOTION_THRESHOLD):
        return None, False
    positions = [pos for pos, (_, bk) in enumerate(tc_seq) if bk == bucket_key]
    last_pos = positions[-1]
    if len(tc_seq) - 1 - last_pos >= DEMOTION_COOLDOWN_RUNS:
        return None, True
    if len(positions) >= 2 and (last_pos - positions[-2] - 1) >= DEMOTION_COOLDOWN_RUNS and recent[-1].get("landed"):
        return None, False
    return {"trials": r_trials, "first_pass": r_first_pass, "no_diff": r_no_diff,
            "first_pass_rate": r_fpr, "no_diff_rate": r_ndr, "threshold": DEMOTION_THRESHOLD,
            "min_trials": floor}, False


def _fold_stats(
    runs: dict[str, dict], cat: dict[str, Model], now: float | None = None, floor: int = MIN_TRIALS,
) -> tuple[dict[tuple[str, str, str], dict], dict[str, int], dict[tuple[str, str, str], dict]]:
    now_ts = time.time() if now is None else now
    cutoff_ts = now_ts - DEMOTION_MAX_AGE_DAYS * 86400
    canon = canonical_runs(runs.values(), cat)
    buckets: dict[tuple[str, str, str], list[tuple[tuple[float, int], dict]]] = defaultdict(list)
    class_trials_order: dict[str, list[tuple[tuple[float, int], tuple[str, str, str]]]] = defaultdict(list)
    totals = {"runs": len(canon), "landed": 0, "rework": 0, "abandoned": 0}
    for idx, r in enumerate(canon):
        if r.get("landed"): totals["landed"] += 1
        elif r.get("rework"): totals["rework"] += 1
        elif r.get("abandoned"): totals["abandoned"] += 1
        if not _is_trial(r): continue
        mkey, _ = _resolve_model(r, cat)
        tc = normalize_task_class(str(r.get("task_class") or r.get("cls") or "medium"))
        eff = str(r.get("effort") or "default")
        bucket_key = (tc, mkey, eff)
        order_key = (_run_ts(r), idx)
        buckets[bucket_key].append((order_key, r))
        if r.get("cause") not in NON_MODEL_CAUSES:
            class_trials_order[tc].append((order_key, bucket_key))
    for tc_seq in class_trials_order.values():
        tc_seq.sort(key=lambda x: x[0])
    stats: dict[tuple[str, str, str], dict] = {}
    demotions: dict[tuple[str, str, str], dict] = {}
    for (tc, mkey, eff), keyed_items in buckets.items():
        keyed_items.sort(key=lambda x: x[0])
        items = [r for _, r in keyed_items]
        m, trials = cat.get(mkey), len(items)
        landed = sum(1 for r in items if r.get("landed"))
        capability = [r for r in items if r.get("cause") not in NON_MODEL_CAUSES]
        first_pass = sum(1 for r in capability if r.get("landed") and not r.get("rework") and int(r.get("attempt", 1) or 1) <= 1)
        walls = [w for r in items if (w := wall_seconds(r)) is not None]
        fpr = round((first_pass + 1) / (len(capability) + 2), 4)
        ndr = round(sum(1 for r in capability if r.get("no_diff")) / len(capability), 4) if capability else 0.0
        total_usd, costed_landings = 0.0, 0
        for r in items:
            if (cost := _run_cost_usd(r, m, cat)) is not None:
                total_usd += cost
                costed_landings += bool(r.get("landed"))
        bucket_key = (tc, mkey, eff)
        evidence, retest = _demotion_status(items, bucket_key, class_trials_order[tc], cutoff_ts, floor=floor)
        if evidence is not None:
            demotions[bucket_key] = evidence
        first_attempts = _first_attempts(items)
        window = sum(1 for r in capability if _run_ts(r) >= cutoff_ts)
        trigger = None if evidence is None else ("first_pass" if evidence["first_pass_rate"] < DEMOTION_THRESHOLD else "no_diff")
        stats[bucket_key] = {
            "priced": bool(m and m.price),
            "first_pass": _first_pass_evidence(first_attempts),
            "first_pass_excl_package": _first_pass_evidence([r for r in first_attempts if r.get("cause") not in PACKAGE_CAUSES]),
            "demotion": {"demoted": evidence is not None, "trigger": trigger, "window_trials": window,
                         "min_trials": floor, "threshold": DEMOTION_THRESHOLD},
            "model": mkey, "effort": eff, "trials": trials, "landed": landed, "first_pass_rate": fpr,
            "effective_cost_per_landed": round(total_usd / costed_landings, 6) if costed_landings else None,
            "median_wall_s": round(median(walls), 2) if walls else None, "no_diff_rate": ndr,
            "demoted": evidence is not None, "retest": retest,
        }
    return stats, totals, demotions


def model_stats(repo: Path, cfg, since: float | None = None, *, runs: dict[str, dict] | None = None) -> dict:
    """Per-class model statistics and totals, optionally from a prefiltered run snapshot."""
    if runs is None:
        runs = read_runs(repo, since=since)
    stats, totals, _ = _fold_stats(runs, load_catalogue())
    by_class: dict[str, list[dict]] = defaultdict(list)
    for (tc, _, _), row in sorted(stats.items()):
        by_class[tc].append(row)
    for rows in by_class.values():
        rows.sort(key=lambda r: (r["demoted"], r["effective_cost_per_landed"] is None,
                                 r["effective_cost_per_landed"] if r["effective_cost_per_landed"] is not None else float("inf"),
                                 -r["first_pass_rate"], r["model"]))
    return {"by_class": dict(by_class), "totals": totals}


def _record_demotions(repo: Path, cls: str, routes: dict, events: list[dict], now: float) -> None:
    def latest_transitions(log):
        return {(event.get("model"), event.get("effort")): event for event in log
                if event["event"] in ("demoted", "demotion_cleared") and event.get("cls") == cls}

    def changes(previous):
        for (model, effort), evidence in routes.items():
            prior = previous.get((model, effort), {})
            was_demoted = prior.get("event") == "demoted"
            if was_demoted != (evidence is not None) and prior.get("ts", 0) <= now:
                yield model, effort, evidence

    if not any(changes(latest_transitions(events))):
        return
    # Serialize the log check and append across concurrent recommendations.
    with suppress(OSError), (state.state_dir(repo) / "demotions.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for model, effort, evidence in changes(latest_transitions(read_log(repo))):
            state.append_log(repo, {
                "event": "demoted" if evidence is not None else "demotion_cleared",
                "run_id": f"route:{cls}:{model}", "ts": now,
                "model": model, "cls": cls, "effort": effort, **(evidence or {}),
            })


def _check_provider(m: Model, cfg, bin_cache: dict[str, bool]) -> tuple[bool, str, str]:
    profiles = getattr(cfg, "profiles", {}) or {}
    if m.executor.startswith(PROFILE_PREFIX):
        if (prof := profiles.get(m.executor[len(PROFILE_PREFIX):])) is None:
            return False, "profile not configured", m.account
        if prof.models and m.model_id not in prof.models: return False, "model not allowed by provider profile", prof.account
        if profile_key_missing(prof): return False, "profile API key missing", prof.account
        base, account = "claude", prof.account
    else:
        if m.executor not in EXECUTOR_NAMES:
            return False, "executor not enabled", m.account
        base, account = m.executor, m.account
    if base not in bin_cache:
        bin_cache[base] = executors.program_installed(base)
    return (True, "", account) if bin_cache[base] else (False, f"{base} CLI not installed", account)


def _blocked_reason(book: QuotaBook, account: str, groups: tuple[str, ...] | None,
                    reason: str, now: float) -> str:
    if reason == "quota paused":
        measured_resets = [r["resets_at"] for name, r in book.utilization_status(account, now).items()
                           if window_matches(name, groups) and r["value"] >= MEASURED_FULL and "resets_at" in r]
        reset = max(book.paused_until(account, now, groups=groups) or 0, max(measured_resets, default=0))
        if reset:
            return f"paused, resets in {until(reset, now)}"
        return "paused (reset time unknown)"
    if reason == "executor not enabled":
        return "disabled"
    return reason


def automatic_effort(effort: str) -> str:
    return "high" if effort in ("xhigh", "max", "ultra") else effort


def recommend(repo: Path, cfg, task_class: str = "medium", prompt_tokens: int = 0,
              exclude: set[str] | list[str] | None = None) -> Recommendation:
    """Recommend the empirically cheapest capable model, with bounded exploration on small tasks."""
    tclass, excluded, cat, now = normalize_task_class(task_class), set(exclude or ()), load_catalogue(), time.time()
    book = QuotaBook(Path(repo), getattr(cfg, "quota", None) or {}, readonly=True)
    refreshed_accounts: set[str] = set()

    def quota_status(account: str, groups: tuple[str, ...] | None) -> str:
        if account not in refreshed_accounts:
            refreshed_accounts.add(account)
            with suppress(ConfigError, OSError):
                writer = QuotaBook(book.repo, book.cfgs, legacy_fallback=True)
                writer.refresh_usage(now, accounts={account}, cfg=cfg, respect_probe_switches=True)
        return book.status(account, now, groups=groups)

    quota_cfgs = getattr(cfg, "quota", None) or {}
    orchestrator = getattr(getattr(cfg, "roles", None), "orchestrator", None)

    def reserved_usage(account: str, groups: tuple[str, ...] | None) -> float | None:
        q = quota_cfgs.get(account)
        if q is None or not q.reserve_for_orchestrator: return None
        return max((v for n, v in book.utilization(account, now).items()
                    if v >= q.reserve_at and window_matches(n, groups)), default=None)

    events = read_log(repo)
    stats, _, demotions = _fold_stats(ledger_runs(events), cat, now=now)
    class_trials = sum(s["trials"] for (tc, _, _), s in stats.items() if tc == tclass)
    bin_cache: dict[str, bool] = {}
    eligible: list[tuple[Model, str, dict | None]] = []
    candidates: list[dict] = []
    near_models: set[str] = set()
    accounts: dict[str, str] = {}

    # Pending local dispatches are a soft spread signal. Enforce capacity using
    # the same supervisor liveness and identity checks as build admission.
    local_runs = [r for r in state.list_runs(repo) if r.state in state.LIVENESS_STATES and not state.is_foreign(r)]
    busy_executors = {r.executor for r in local_runs}
    live_counts = Counter(r.executor for r in local_runs if state.supervisor_alive(r))
    exploration_slot = class_trials % EXPLORE_EVERY == 0

    for m in cat.values():
        eff = automatic_effort(m.default_effort or (m.efforts[0] if m.efforts else "default"))
        st = stats.get((tclass, m.key, eff))
        acct, groups, display_reason = m.account, m.usage_groups or None, None
        reason = "excluded" if m.key in excluded or m.model_id in excluded else _project_disabled_reason(m, cfg)
        if not reason and not _allow_metered(m, cfg): reason = "metered (allow_metered off)"
        elif not reason:
            ok_p, why_p, acct = _check_provider(m, cfg, bin_cache)
            ctx = (m.limits or {}).get("context") or (m.context_k * 1000)
            if not ok_p: reason = why_p
            elif live_counts[m.executor] >= executors.spec_for(m.executor, cfg).max_concurrent:
                reason = "executor at max_concurrent"
            elif prompt_tokens > 0 and prompt_tokens > ctx: reason = f"context {ctx} < {prompt_tokens}"
            elif (qst := quota_status(acct, groups)) in ("paused", "backoff"): reason = f"quota {qst}"
            elif (used := reserved_usage(acct, groups)) is not None:
                reserve_at = quota_cfgs[acct].reserve_at
                reason = f"reserved for orchestrator ({used:.0%} used, reserve at {reserve_at:.0%})"
                display_reason = (f"held in reserve for the orchestrator ({round((1 - used) * 100)}% left, "
                                  f"reserve at {round((1 - reserve_at) * 100)}% left)")
            elif qst == "near": near_models.add(m.key)
        if not reason and not m.price and st is None and not exploration_slot:
            reason = "unpriced and awaiting exploration"
        accounts[m.key] = acct
        candidates.append({
            "model": m.key, "effort": eff, "executor": m.executor, "cost": m.cost,
            "eligible": not reason, "demoted": bool(st and st["demoted"]),
            "trials": st["trials"] if st else 0, "landed": st["landed"] if st else 0,
            "first_pass_rate": st["first_pass_rate"] if st else 0.5,
            "effective_cost_per_landed": st["effective_cost_per_landed"] if st else None,
            "reason": reason or ("demoted" if st and st["demoted"] else "eligible"),
        })
        if display_reason: candidates[-1]["display_reason"] = display_reason
        if orchestrator and acct == orchestrator: candidates[-1]["orchestrator_account"] = True
        if not reason: eligible.append((m, eff, st))

    def driver_account_note(rec: Recommendation) -> Recommendation:
        if not orchestrator or not rec.model or accounts.get(rec.model) != orchestrator:
            return rec
        readings = book.utilization_status(orchestrator, now)
        reserve_at = (quota_cfgs.get(orchestrator) or QuotaCfg()).reserve_at
        if readings:
            top = max(readings.values(), key=lambda d: (d["value"], d["ts"]))
            usage = (f"{top['value']:.0%} used, reserve at {reserve_at:.0%}, "
                     f"sampled {_fmt_age(now - top['ts'])} ago")
        else:
            usage = f"usage unavailable, reserve at {reserve_at:.0%}"
        rec.reason += f"; shares the orchestrator's quota ({usage})"
        return rec

    if not eligible:
        blockers: dict[str, set[str]] = defaultdict(set)
        for candidate in candidates:
            key = candidate["model"]
            account = accounts[key]
            reason = candidate.get("display_reason") or candidate["reason"]
            blockers[account].add(_blocked_reason(book, account, cat[key].usage_groups or None, reason, now))
        details = []
        for account, reasons in sorted(blockers.items()):
            if len(reasons) > 1: reasons.discard("disabled")
            labels = sorted(reasons, key=lambda r: (r == "metered (allow_metered off)", r))
            if book.status(account, now) == "near": labels.append("near limit")
            details.append(f"{account}: {', '.join(labels)}")
        reason = "no eligible models available"
        if details: reason += f" ({'; '.join(details)})"
        return Recommendation(model="", effort="default", reason=reason, candidates=candidates)

    _record_demotions(repo, tclass, {
        (m.key, eff): demotions.get((tclass, m.key, eff)) for m, eff, _ in eligible
    }, events, now)

    near_suffix = lambda mkey: "; provider near its limit" if mkey in near_models else ""

    pool = [x for x in eligible if not (x[2] and x[2]["demoted"])] or eligible
    reason_suffix = ""
    if tclass == "large":
        capable = (
            [x for x in pool if _has_purpose(x[0], "frontier")]
            or [x for x in pool if _has_purpose(x[0], "coding")]
        )
        if capable:
            pool = capable
    elif tclass == "medium":
        everyday = [x for x in pool if _has_purpose(x[0], "coding") and not _has_purpose(x[0], "frontier")]
        capable = everyday or [x for x in pool if _has_purpose(x[0], "frontier")]
        if capable:
            pool = capable
    elif tclass == "small":
        non_frontier = [x for x in pool if not _has_purpose(x[0], "frontier")]
        if non_frontier:
            pool = non_frontier
        else:
            reason_suffix = "; no non-frontier model eligible"
    if (retests := [x for x in pool if x[2] and x[2].get("retest")]):
        retests.sort(key=lambda x: (x[0].executor in busy_executors, x[0].key in near_models, _tier_rank(x[0]), _ref_price(x[0])))
        rm, reff, _ = retests[0]
        return driver_account_note(Recommendation(model=rm.key, effort=reff, exploratory=True, candidates=candidates,
                              reason=f"retesting demoted model after {DEMOTION_COOLDOWN_RUNS}-run cooldown{reason_suffix}{near_suffix(rm.key)}"))
    if (measured := [x for x in pool if x[2] and x[2]["trials"] >= MIN_TRIALS and x[2]["priced"] and x[2]["effective_cost_per_landed"] is not None]):
        measured.sort(key=lambda x: (x[0].key in near_models, x[2]["effective_cost_per_landed"],
                                     -x[2]["first_pass_rate"], x[0].executor in busy_executors, _tier_rank(x[0])))
        best_m, best_eff, best_st = measured[0]
        cheaper = [x for x in pool if (x[2]["trials"] if x[2] else 0) < MIN_TRIALS
                   and (_tier_rank(x[0]) < _tier_rank(best_m) or _ref_price(x[0]) < _ref_price(best_m))]
        if tclass == "small" and cheaper and exploration_slot:
            cheaper.sort(key=lambda x: (x[0].executor in busy_executors, x[0].key in near_models, _tier_rank(x[0]), (x[2]["trials"] if x[2] else 0)))
            em, eeff, est = cheaper[0]
            return driver_account_note(Recommendation(model=em.key, effort=eeff, exploratory=True, candidates=candidates,
                                  reason=f"exploring cheaper unmeasured model ({est['trials'] if est else 0}/{MIN_TRIALS} trials in {tclass}){reason_suffix}{near_suffix(em.key)}"))
        measured_executors = {x[0].executor for x in measured}
        untried = [x for x in pool if x[0].executor not in measured_executors and (x[2]["trials"] if x[2] else 0) < MIN_TRIALS]
        if tclass == "small" and untried and exploration_slot:
            untried.sort(key=lambda x: (x[0].executor in busy_executors, x[0].key in near_models, _tier_rank(x[0]), (x[2]["trials"] if x[2] else 0)))
            em, eeff, est = untried[0]
            return driver_account_note(Recommendation(model=em.key, effort=eeff, exploratory=True, candidates=candidates,
                                  reason=f"exploring untried provider ({em.executor}, {est['trials'] if est else 0}/{MIN_TRIALS} trials in {tclass}){reason_suffix}{near_suffix(em.key)}"))
        return driver_account_note(Recommendation(model=best_m.key, effort=best_eff, exploratory=False, candidates=candidates,
                              reason=f"cheapest capable (${best_st['effective_cost_per_landed']:.4f}/landed, {best_st['first_pass_rate']:.0%} first-pass, n={best_st['trials']}){reason_suffix}{near_suffix(best_m.key)}"))

    pool.sort(key=lambda x: (
        (x[0].executor in busy_executors, x[0].key in near_models, (x[2]["trials"] if x[2] else 0), _tier_rank(x[0]))
        if tclass == "large"
        else (x[0].executor in busy_executors, x[0].key in near_models, _tier_rank(x[0]), (x[2]["trials"] if x[2] else 0))
    ))
    pm, peff, pst = pool[0]
    tr = pst["trials"] if pst else 0
    return driver_account_note(Recommendation(model=pm.key, effort=peff, exploratory=tr < MIN_TRIALS, candidates=candidates,
                          reason=f"cheapest eligible unmeasured model (${_ref_price(pm):.2f}/1M ref, {tr}/{MIN_TRIALS} trials){reason_suffix}{near_suffix(pm.key)}"))
