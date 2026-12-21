"""Read Kimi Code usage from the profile's meter."""
from __future__ import annotations
from datetime import datetime
import json, logging, math, os, re, socket
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from . import Reading, register

KIMI_PROBE_TIMEOUT_S, KIMI_WINDOWS = 10.0, ("5h", "monthly", "monthly:code")
_PERIOD_MAP = {"5h": "5h", "day": "daily", "week": "weekly", "month": "monthly"}
_DUR_RE, _SUFFIX_RE = re.compile(r"(\d+)([smhd])"), re.compile(r"[a-z0-9-]+")
_KNOWN_FIELDS = ("limit_5h", "limit_month_total", "limit_month_code")
logger = logging.getLogger(__name__)

def _kimi_window(field: str) -> str | None:
    if not isinstance(field, str) or not field.startswith("limit_"): return None
    period, sep, suffix = field[6:].partition("_")
    if sep and not suffix: return None
    p = period.lower()
    if p in _PERIOD_MAP: base = _PERIOD_MAP[p]
    elif (m := _DUR_RE.fullmatch(p)) and int(m.group(1)) > 0: base = p
    else: return None
    s = suffix.lower()
    if not s or s == "total": return base
    return f"{base}:{s}" if _SUFFIX_RE.fullmatch(s) else None

def _get(url, *, headers, timeout):
    with urlopen(Request(url, headers=headers, method="GET"), timeout=timeout) as r: return r.status, r.read()

def read_kimi_usage(account, *, context=None, _get=_get):
    if os.environ.get("AP_KIMI_USAGE_PROBE", "").strip().lower() in ("off", "0", "false", "no"): return []
    cfg = (context or {}).get("config")
    p = next((p for p in getattr(cfg, "profiles", {}).values() if p.account == account and p.reader == "kimi"), None)
    if not (key := os.environ.get(p.key_env) if p else None): return []
    try:
        status, body = _get(p.base_url.rstrip("/") + "/v1/usages",
                            headers={"User-Agent": "agent-pipeline", "Authorization": "Bearer " + key},
                            timeout=KIMI_PROBE_TIMEOUT_S)
    except HTTPError as exc: logger.warning("Kimi usage probe: HTTP %s", exc.code if type(exc.code) is int and 100 <= exc.code <= 599 else "error"); return []
    except (TimeoutError, socket.timeout): logger.warning("Kimi usage probe: timeout"); return []
    except URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)): logger.warning("Kimi usage probe: timeout")
        return []
    except Exception: return []
    if status != 200: logger.warning("Kimi usage probe: HTTP %s", status if isinstance(status, int) and 100 <= status <= 599 else "error"); return []
    try: usages = json.loads(body).get("usages")
    except Exception: return []
    if not isinstance(usages, dict): return []
    readings, seen = [], set()
    fields = [f for f in _KNOWN_FIELDS if f in usages] + sorted(f for f in usages if isinstance(f, str) and f not in _KNOWN_FIELDS)
    for field in fields:
        if (window := _kimi_window(field)) is None or window in seen: continue
        if not isinstance(e := usages.get(field), dict): continue
        ratio, reset = e.get("used_ratio"), e.get("reset_time")
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not math.isfinite(ratio) or not 0 <= ratio <= 1 or not isinstance(reset, str): continue
        try:
            if (dt := datetime.fromisoformat(reset.replace("Z", "+00:00"))).tzinfo is not None:
                seen.add(window)
                readings.append(Reading(window, float(ratio), dt.timestamp(), "kimi /v1/usages", False))
        except (ValueError, OverflowError, OSError): continue
    return readings

register("kimi", read_kimi_usage, windows=list(KIMI_WINDOWS))
