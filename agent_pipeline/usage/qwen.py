"""Monthly and calibrated weekly consumption from Qwen's local per-request log."""
import contextlib, json, os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from . import Reading, register
from agent_pipeline.scoring.tokens import QWEN_USAGE_DIR_ENV, _count

_WEEK_S = 7 * 86400
_usage_dir = lambda: Path(os.environ.get(QWEN_USAGE_DIR_ENV) or Path.home() / ".qwen" / "usage")

def _record_ts(record: dict) -> float | None:
    for key in ("timestamp", "localDate"):
        if isinstance(val := record.get(key), (int, float)) and not isinstance(val, bool): return float(val)
        if isinstance(val, str) and val:
            with contextlib.suppress(ValueError):
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    return None

def _month_keys(start_s: float, end_s: float) -> list[str]:
    lo, hi, months = min(start_s, end_s), max(start_s, end_s), set()
    for tz in (timezone.utc, None):
        cur, end_dt = datetime.fromtimestamp(lo, tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0), datetime.fromtimestamp(hi, tz)
        while cur <= end_dt: months.add(cur.strftime("%Y-%m")); cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
    return sorted(months)

def _sum_month_file(path: Path, keep) -> tuple[int, int] | None:
    tokens = requests = 0
    try:
        with path.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                try: rec = json.loads(line)
                except (ValueError, TypeError): continue
                if not isinstance(rec, dict) or not keep(rec): continue
                counts = [_count(rec.get(k)) for k in ("inputTokens", "outputTokens", "cachedTokens")]
                if any(v is None for v in counts): continue
                tokens += sum(counts); requests += 1
    except OSError: return None
    return tokens, requests

def tokens_in_window(start_s: float, end_s: float | None = None, directory: Path | None = None) -> tuple[int, int] | None:
    d, hi, tokens, requests = directory or _usage_dir(), end_s if end_s is not None else start_s, 0, 0
    keep = lambda rec: (ts := _record_ts(rec)) is not None and ts >= start_s and (end_s is None or ts <= end_s)
    for month in _month_keys(start_s, hi):
        if (got := _sum_month_file(d / f"token-usage-{month}.jsonl", keep)) is None: return None
        tokens += got[0]; requests += got[1]
    return tokens, requests

def _valid_calibration(cal) -> dict | None:
    if not isinstance(cal, dict): return None
    lim, rst, cat = cal.get("limit"), cal.get("reset_at"), cal.get("calibrated_at")
    return {"limit": int(lim), "reset_at": float(rst), "calibrated_at": float(cat)} if not any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (lim, rst, cat)) and lim > 0 else None

def _calibration_for(account: str, context: dict) -> dict | None:
    if (book := context.get("book")) is not None and hasattr(book, "qwen_calibration"): return _valid_calibration(book.qwen_calibration(account))
    from agent_pipeline.quota import quota_path
    try: raw = json.loads(quota_path().read_text())
    except (OSError, ValueError): return None
    return _valid_calibration(raw.get(account, {}).get("qwen_calibration") if isinstance(raw, dict) and isinstance(raw.get(account), dict) else None)

def read_qwen_usage(account, *, context):
    now = context.get("now")
    now_dt = datetime.fromtimestamp(now) if now is not None else datetime.now()
    now_s, directory, month = float(now) if now is not None else now_dt.timestamp(), _usage_dir(), now_dt.strftime("%Y-%m")
    got = _sum_month_file(directory / f"token-usage-{month}.jsonl", lambda r: (d := r.get("localDate", r.get("timestamp"))) is None or (isinstance(d, str) and d.startswith(month)))
    monthly = Reading("monthly", None, None, "qwen usage log", True, tokens=got[0], requests=got[1]) if got else None
    if (cal := _calibration_for(account, context)) is not None:
        rst = cal["reset_at"]; next_reset = rst if now_s < rst else rst + (int((now_s - rst) // _WEEK_S) + 1) * _WEEK_S
        if (counts := tokens_in_window(next_reset - _WEEK_S, now_s, directory=directory)) is None: return [monthly] if monthly is not None else None
        cal_date = datetime.fromtimestamp(cal["calibrated_at"], timezone.utc).strftime("%Y-%m-%d")
        weekly = Reading("weekly", min(1.0, max(0.0, counts[0] / cal["limit"])), next_reset, f"qwen estimate (calibrated {cal_date})", True, tokens=counts[0], requests=counts[1])
        return [weekly, monthly] if monthly is not None else [weekly]
    return [monthly] if monthly is not None else None

register("qwen", read_qwen_usage, windows=["monthly"], shares=False)
