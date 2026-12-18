"""`aa models`: list, check, refresh, and recommend."""
from __future__ import annotations

import dataclasses
import json
import subprocess
from collections import defaultdict
from pathlib import Path

from ..config import CONFIG_NAME, ConfigError, load_config, normalize_task_class
from .common import _fail, _load, _resolve_run


def register(sub) -> None:
    p_mod = sub.add_parser("models", help="model catalogue, provider drift checks, and routing recommendations")
    msub = p_mod.add_subparsers(dest="models_command", metavar="<action>")

    msub.add_parser("check", help="compare enabled providers against the catalogue (exit 0 sync, 1 drift, 2 error)")
    msub.add_parser("refresh", help="update <state home>/models.refreshed.toml from provider listings and models.dev")

    p_list = msub.add_parser("list", help="show catalogued models with pricing and measured stats")
    p_list.add_argument("--all", action="store_true", help="include disabled and not-offered models")
    p_list.add_argument("--json", action="store_true", help="emit JSON output")

    p_rec = msub.add_parser("recommend", help="recommend a model and effort for a task class")
    p_rec.add_argument("--class", dest="task_class", default=None,
                       choices=("small", "medium", "large", "light", "standard", "heavy"),
                       help="task class (small|medium|large; aliases: light|standard|heavy)")
    p_rec.add_argument("--prompt-tokens", type=int, default=0, help="estimated prompt tokens")
    p_rec.add_argument("--exclude", action="append", default=[], help="model keys/ids to exclude")
    p_rec.add_argument("--role", choices=("worker", "reviewer"), default="worker",
                       help="pick from the [roles] workers or reviewers pool (default worker)")
    p_rec.add_argument("--of", default=None, metavar="RUN", help="builder run; with --role reviewer, skip its account and model family")
    p_rec.add_argument("--verbose", "-v", action="store_true", help="include full candidate table in JSON output")
    p_rec.add_argument("--json", action="store_true", help="emit JSON output")


def _rec_to_dict(rec) -> dict:
    if isinstance(rec, dict):
        return rec
    if hasattr(rec, "to_dict") and callable(rec.to_dict):
        return rec.to_dict()
    if dataclasses.is_dataclass(rec):
        return dataclasses.asdict(rec)
    return {k: getattr(rec, k) for k in ("model", "effort", "reason", "exploratory", "candidates") if hasattr(rec, k)}


def _recommend(args) -> int:
    from ..selection.route import recommend
    repo, cfg = _load(args)
    task_class = normalize_task_class(args.task_class or cfg.models.default_class or "medium")
    exclude = [x.strip() for item in (args.exclude or []) for x in item.split(",") if x.strip()] or None
    builder = None
    try:
        from ..selection import roles
        from ..selection.catalogue import load_catalogue, model_family
        cat = load_catalogue()
        if args.role == "reviewer":
            if not args.of: return _fail("--role reviewer needs --of RUN", 2)
            run, err = _resolve_run(repo, args.of)
            if err is not None: return 2
            if not args.task_class:
                task_class = normalize_task_class(run.cls or cfg.models.default_class or "medium")
            builder = run.account or (cat[run.model].account if run.model in cat else "")
            family = model_family(cat, run.executor, run.model, builder)
            skip = roles.reviewer_exclusions(cfg, cat, builder, family)
        else:
            skip = set(cat) - roles.pool(cfg, cat, "worker")
        exclude = [*(exclude or []), *sorted(skip)] or None
    except Exception as exc:
        return _fail(str(exc), 2)
    try:
        rec = recommend(repo, cfg, task_class=task_class, prompt_tokens=args.prompt_tokens, exclude=exclude)
    except Exception as exc:
        return _fail(str(exc), 2)
    data = _rec_to_dict(rec)
    if builder is not None and not data.get("model"):
        data = {**data, "model": None, "reason": roles.no_reviewer_reason(builder, family)}
    if args.json:
        if not getattr(args, "verbose", False):
            cands = data.get("candidates") or []
            data = {k: v for k, v in data.items() if k != "candidates"}
            data["eligible_count"] = sum(1 for c in cands if c.get("eligible"))
        else:
            for candidate in data.get("candidates") or []:
                if reason := candidate.pop("display_reason", None):
                    candidate["reason"] = reason
        print(json.dumps(data))
    elif not data.get("model"):
        print(data.get("reason"))
    else:
        exp = " [exploratory]" if data.get("exploratory") else ""
        print(f"{data.get('model')} (effort={data.get('effort')}){exp} — {data.get('reason')}")
    return 0


def _models_list(args) -> int:
    from ..scoring.log import ledger_runs, read_log_file
    from ..selection.catalogue import load_catalogue, plan_usd_month
    from ..selection.route import enabled_by_project
    from ..selection.table import model_table
    from ..state import state_dir

    repo = Path(args.repo)
    try:
        catalogue = load_catalogue()
        cfg = load_config(repo) if (repo / CONFIG_NAME).exists() else None
        table = model_table(catalogue, cfg)
    except Exception as exc:
        return _fail(str(exc), 2)

    try:
        events = read_log_file(state_dir(repo, create=False) / "runs.jsonl")
    except (OSError, subprocess.CalledProcessError):
        events = []

    runs: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in ledger_runs(events).values():
        runs[(r.get("executor", ""), r.get("model", ""))].append(r)

    rows_out = []
    for row in table:
        key, market = row["key"], row["market"]
        m = catalogue[key]
        is_enabled = enabled_by_project(m, cfg)
        if not args.all and not is_enabled:
            continue
        price = market["price"] or {}
        plan = market["plan"]
        if m.cost == "plan":
            plan = {"kind": "flat", "fee_usd_month": plan_usd_month(market["access"]["account"])}
        hist = runs.get((market["provider"], market["model_id"]), [])
        landed = sum(1 for r in hist if r.get("landed"))
        rows_out.append({
            "key": key, "provider": market["provider"], "model_id": market["model_id"],
            "pool": ",".join(m.usage_groups) or m.account, "family": m.family,
            "enabled": is_enabled, "offered": market["offered"], "plan": plan,
            "price": price, "context": market["context"], "efforts": market["efforts"],
            "runs": len(hist), "landed": landed, "unpriced": not bool(price), "unmeasured": len(hist) == 0,
        })
    rows_out.sort(key=lambda r: (r["provider"], r["key"]))

    if args.json:
        print(json.dumps({"models": rows_out}))
        return 0

    header = ["key", "provider", "pool", "family", "plan", "in/out $/M", "context", "efforts", "runs", "landed"]
    body = []
    for r in rows_out:
        p = r["plan"]
        plan_s = "metered" if p["kind"] == "metered" else (
            "flat" if p.get("fee_usd_month") is None else f"flat ${p['fee_usd_month']:g}/mo")
        pr = r["price"]
        pr_s = "unpriced" if r["unpriced"] else f"{pr.get('input', '-')}/{pr.get('output', '-')}"
        body.append([
            r["key"], r["provider"], r["pool"], r["family"], plan_s, pr_s, f"{r['context']:,}",
            ",".join(r["efforts"]) or "-", "0*" if r["unmeasured"] else str(r["runs"]), str(r["landed"]),
        ])
    widths = [max(len(line[c]) for line in [header, *body]) for c in range(len(header))]
    for line in [header, *body]:
        print("  ".join(v.ljust(widths[c]) for c, v in enumerate(line)).rstrip())
    return 0


def run(args) -> int:
    from .. import models_check
    cmd = getattr(args, "models_command", None)
    if cmd not in ("check", "refresh", "list", "recommend"):
        return _fail("usage: aa models check|refresh|list|recommend", 2)
    if cmd == "list":
        return _models_list(args)
    if cmd == "recommend":
        return _recommend(args)
    try:
        cfg = load_config(Path(args.repo), allow_missing=True)
        lines, code = (models_check.run if cmd == "check" else models_check.run_refresh)(cfg)
    except ConfigError as exc:
        return _fail(str(exc), 2)
    for line in lines:
        print(line)
    return code
