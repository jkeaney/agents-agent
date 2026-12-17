"""Executor token normalization: fold each provider's `usage` block into one shape."""
from __future__ import annotations

import json, math, os
from pathlib import Path

from ..executors import PROVIDERS

UNMEASURED, QWEN_USAGE_DIR_ENV, QWEN_LOG_MONTHS = "unmeasured", "AP_QWEN_USAGE_DIR", 2


def _count(val) -> int | None:
    if isinstance(val, bool): return None
    if isinstance(val, int): return val if val >= 0 else None
    if isinstance(val, float) and math.isfinite(val) and val >= 0 and val == int(val): return int(val)
    return None


QWEN_LOG_TOKEN_KEYS = ("inputTokens", "outputTokens", "cachedTokens")


def _qwen_log_session(session_id, usage_dir=None) -> list | None:
    """Every usage-log record for `session_id`, or None when the log is missing or unreadable."""
    if not isinstance(session_id, str) or not session_id: return None
    try:
        d = Path(usage_dir or os.environ.get(QWEN_USAGE_DIR_ENV) or Path.home() / ".qwen" / "usage")
        recs = []
        for f in sorted(d.glob("token-usage-*.jsonl"))[-QWEN_LOG_MONTHS:]:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try: rec = json.loads(line)
                    except ValueError: continue
                    if isinstance(rec, dict) and rec.get("sessionId") == session_id: recs.append(rec)
        return recs
    except Exception:
        return None


def qwen_log_requests(session_id, usage_dir=None) -> int | None:
    recs = _qwen_log_session(session_id, usage_dir)
    return (len(recs) or None) if recs is not None else None


def qwen_log_usage(session_id, usage_dir=None) -> dict | None:
    """Normalised `{input, output, cache_read, total}` summed from the usage log for the session.
    Qwen reports usage only in its result event, so this is the only token total of a run killed
    before one. None when the log is missing or unreadable or holds no countable record for the
    session: tokens stay unmeasured, never 0."""
    inp = out = cache_read = counted = 0
    for rec in _qwen_log_session(session_id, usage_dir) or []:
        counts = [_count(rec.get(k)) for k in QWEN_LOG_TOKEN_KEYS]
        if any(v is None for v in counts): continue
        inp += counts[0]; out += counts[1]; cache_read += counts[2]; counted += 1
    if not counted: return None
    return {"input": inp, "output": out, "cache_read": cache_read, "total": inp + out + cache_read}


def qwen_log_stream_usage(session_id, usage_dir=None) -> dict | None:
    """The log total shaped as a result-event `usage` block, so `normalise_usage` reads it as it would a result."""
    u = qwen_log_usage(session_id, usage_dir)
    if u is None: return None
    return {"input_tokens": u["input"] + u["cache_read"], "output_tokens": u["output"], "cache_read_input_tokens": u["cache_read"]}


def normalise_usage(executor: str, raw, requests: int | None = None) -> dict:
    """Return `{input, output, cache_read, cache_write, requests, total}` with None where unmeasured."""
    raw = raw if isinstance(raw, dict) else {}
    inp = _count(raw.get("input_tokens"))
    cache_read = _count(raw.get("cache_read_input_tokens"))
    if cache_read is None: cache_read = _count(raw.get("cache_read_tokens"))
    provider = PROVIDERS.get(executor)
    if provider and provider.token_shape == "qwen" and inp is not None and cache_read is not None:
        inp = max(0, inp - cache_read)
    out = {"input": inp, "output": _count(raw.get("output_tokens")), "cache_read": cache_read,
           "cache_write": _count(raw.get("cache_creation_input_tokens")),
           "requests": _count(requests) if requests is not None else _count(raw.get("requests"))}
    parts = [out[k] for k in ("input", "output", "cache_read", "cache_write") if out[k] is not None]
    out["total"] = sum(parts) if parts else _count(raw.get("total_tokens"))
    return out


def fresh_tokens(usage_norm) -> int | None:
    if not isinstance(usage_norm, dict): return None
    inp, outp = _count(usage_norm.get("input")), _count(usage_norm.get("output"))
    return None if inp is None or outp is None else inp + outp + (_count(usage_norm.get("cache_write")) or 0)


CEILING_BASIS = "fresh+0.1*cache_read"


def ceiling_tokens(usage_norm) -> float | None:
    if (fresh := fresh_tokens(usage_norm)) is None: return None
    cr = _count(usage_norm.get("cache_read")) if isinstance(usage_norm, dict) else None
    return fresh + (cr or 0) / 10
