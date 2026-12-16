"""Pooled usage readings from the agy local usage command."""
import json, os, re, subprocess
from datetime import datetime
from . import Reading, register, run_usage_program

AGY_PROBE_TIMEOUT_S, AGY_REASON_MAX = 15.0, 200

class AgyProbeError(OSError):
    def __init__(self, reason: str): super().__init__(reason); self.reason = reason

def _cheapest_agy_model() -> str:
    from ..selection.catalogue import load_catalogue
    from ..config import ConfigError
    try: cat = load_catalogue()
    except ConfigError: raise AgyProbeError("model catalogue unreadable")
    priced = [(c, m.model_id) for m in cat.values() if m.executor == "agy" and m.enabled and m.offered and m.price and (c := m.price.get("output") or m.price.get("input") or 0) > 0]
    if not priced: raise AgyProbeError("no enabled agy model to ask")
    return min(priced)[1]

def _refusal(out: str, code: int) -> tuple[str, list[str]]:
    try: doc = json.loads(out)
    except ValueError: doc = None
    text = " ".join(v for k, v in doc.items() if isinstance(v, str) and k != "status") if isinstance(doc, dict) else out
    head, _, listed = " ".join(text.split()).partition("Available models:")
    return (re.sub(r"[^\x20-\x7e]", " ", head.strip().rstrip(".:")).strip() or f"agy /usage exited {code}")[:AGY_REASON_MAX], [n.strip() for n in listed.split(",") if n.strip()] if listed else []

def _run_probe(model: str, timeout: float, keep_env) -> tuple[int, str]:
    from ..executors import EXECUTORS, _binary, scrub_env
    env, _ = scrub_env(dict(os.environ), (*EXECUTORS["agy"].keep_env, *keep_env))
    return run_usage_program([_binary("agy"), "-p", "/usage", "--model", model, "--output-format", "json"], timeout=timeout, env=env)

def probe_agy_usage(timeout: float = AGY_PROBE_TIMEOUT_S, keep_env=(), *, explicit=False) -> dict | None:
    if not explicit and os.environ.get("AP_AGY_USAGE_PROBE", "").strip().lower() in ("off", "0", "false", "no"): return None
    code, out = _run_probe(_cheapest_agy_model(), timeout, keep_env)
    if code != 0:
        reason, names = _refusal(out, code)
        if not names: raise AgyProbeError(reason)
        code, out = _run_probe(([n for n in names if n.endswith("(Low)")] or names)[0], timeout, keep_env)
        if code != 0: raise AgyProbeError(_refusal(out, code)[0])
    return json.loads(out)

def _parse(raw):
    from ..quota import window_length
    try: groups = raw["command"]["data"]["groups"]
    except (KeyError, TypeError): return []
    if not isinstance(groups, list): return []
    result = {}
    for g in groups:
        if not isinstance(g, dict) or not isinstance(g.get("name"), str) or not (words := g["name"].lower().split()): continue
        pool = "3p" if words[:3] == ["claude", "and", "gpt"] else "-".join(words[:-1] if words[-1] == "models" and len(words) > 1 else words)
        for b in (g.get("buckets") if isinstance(g.get("buckets"), list) else []):
            if not isinstance(b, dict) or not isinstance(win := b.get("window"), str) or ":" in win: continue
            try: window_length(win)
            except ValueError: continue
            rem = b.get("remaining_fraction")
            if isinstance(rem, bool) or not isinstance(rem, (int, float)) or not 0 <= rem <= 1: continue
            try: reset = datetime.fromisoformat(b["reset_time"].replace("Z", "+00:00")).timestamp()
            except Exception: reset = None
            r = Reading(f"{win}:{pool}", round(1 - rem, 6), reset, "agy /usage", False)
            if r.window not in result or r.used > result[r.window].used: result[r.window] = r
    return list(result.values())

def read_agy_usage(account, *, context):
    ctx = context or {}
    cfg = ctx.get("config")
    keep_env = getattr(cfg, "keep_env", ()) if ctx.get("keep_env") is None and cfg is not None else ctx.get("keep_env")
    try:
        raw = probe_agy_usage(keep_env=keep_env or ())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if raw is None:
        return None
    return _parse(raw) or None

register("agy", read_agy_usage, windows=["5h", "weekly"])
