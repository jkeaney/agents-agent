"""Claude usage command and stream readers."""
import json, os, re, time
from datetime import datetime, timedelta
from . import Reading, has_reader, is_number, register, run_usage_program

CLAUDE_PROBE_TIMEOUT_S = 25.0
claude_usage_probe_enabled = lambda: os.environ.get("AP_CLAUDE_USAGE_PROBE", "").strip().lower() not in ("off", "0", "false", "no")

_CLAUDE_USAGE_LINE = re.compile(
    r"Current (?P<kind>session|5-hour|day|week|month)(?: \((?P<label>all models|[A-Za-z0-9][A-Za-z0-9 ._-]*)\))?: "
    r"(?P<percent>\d{1,3}(?:\.\d+)?)% used · resets (?:(?P<month>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (?P<day>\d{1,2}) at )?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm) \((?P<zone>[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+)+)\)")
_CLAUDE_SESSION_ROW = re.compile(r"^\s*Current (?:session|5-hour)\b", re.MULTILINE)
_CLAUDE_MONTHS = {n: i for i, n in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
_CLAUDE_KINDS = {"session": "5h", "5-hour": "5h", "day": "daily", "week": "weekly", "month": "monthly"}
_CLAUDE_WINDOW_NAMES = {"seven_day": "weekly", "five_hour": "5h", "one_day": "daily", "thirty_day": "monthly"}

def _claude_reset(match: re.Match, now: float):
    from ..quota import window_length; from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        zone, hour, minute = ZoneInfo(match.group("zone")), int(match.group("hour")), int(match.group("minute") or 0)
        if not 1 <= hour <= 12 or minute > 59: return None
        hour = hour % 12 + (12 if match.group("ampm") == "pm" else 0)
        today, month, base = datetime.fromtimestamp(now, zone).date(), match.group("month"), _CLAUDE_KINDS[match.group("kind")]
        if base in ("weekly", "monthly") and month is None: return None
        latest = now + window_length(base)
        days = ([today.replace(year=today.year + ((_CLAUDE_MONTHS[month], int(match.group("day"))) < (today.month, today.day)), month=_CLAUDE_MONTHS[month], day=int(match.group("day")))]
                if month else [today, today + timedelta(days=1)])
        for day in days:
            wall = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone); reset = wall.timestamp()
            if now < reset <= latest and datetime.fromtimestamp(reset, zone) == wall and wall.replace(fold=1).timestamp() == reset: return reset
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError): pass
    return None

def parse_claude_usage(raw, now: float) -> list[dict] | None:
    if not isinstance(raw, dict) or raw.get("local_command") != "usage" or type(raw.get("num_turns")) is not int or raw["num_turns"] != 0 or not isinstance(raw.get("result"), str): return None
    text, windows, recognised = raw["result"], [], 0
    for line in text.splitlines():
        if not (m := _CLAUDE_USAGE_LINE.fullmatch(line.strip())): continue
        recognised += 1
        kind, label, percent, resets_at = m.group("kind"), m.group("label"), float(m.group("percent")), _claude_reset(m, now)
        if percent > 100 or resets_at is None: continue
        base = _CLAUDE_KINDS[kind]
        name = base if label is None or label.strip().lower() == "all models" else f"{base}:{label.strip().lower()}"
        windows.append({"name": name, "used_fraction": percent / 100.0, "resets_at": float(resets_at)})
    if recognised and not _CLAUDE_SESSION_ROW.search(text): windows.insert(0, {"name": "5h", "used_fraction": 0.0, "resets_at": None, "window_open": False})
    return windows

def probe_claude_usage(timeout: float = CLAUDE_PROBE_TIMEOUT_S, now: float | None = None) -> list[dict] | None:
    if not claude_usage_probe_enabled(): return None
    from ..executors import _binary
    code, out = run_usage_program([_binary("claude"), "-p", "/usage", "--output-format", "json"], timeout=timeout, env=dict(os.environ))
    if code != 0: raise OSError(f"claude /usage exited {code}")
    return parse_claude_usage(json.loads(out), time.time() if now is None else now)

def _snap_claude(lines, now: float) -> dict | None:
    from ..executors import parse_line
    seen = []
    for line in lines or ():
        if (ev := parse_line("claude", line)) is None or ev.data.get("type") != "rate_limit_event": continue
        info = ev.data.get("rate_limit_info"); uw = info.get("unifiedWindows") if isinstance(info, dict) else None
        wins, resets = {}, {}
        for name, w in (uw.items() if isinstance(uw, dict) else ()):
            if is_number(u := w.get("utilization") if isinstance(w, dict) else None):
                key = _CLAUDE_WINDOW_NAMES.get(name, name); wins[key] = float(u)
                if is_number(w.get("resetsAt")): resets[key] = float(w["resetsAt"])
        if "weekly" in wins and "five_hour" not in uw: wins["5h"] = 0.0
        if wins: seen.append((wins, resets))
    if not seen: return None
    snap = {"ts": now, "source": "rate_limit_event", "estimate": False, "windows": seen[-1][0], "first": seen[0][0], "events": len(seen)}
    if seen[-1][1]: snap["resets"] = seen[-1][1]
    return snap

def read_usage(account, *, context):
    if "config" not in context or not claude_usage_probe_enabled(): return None
    windows = probe_claude_usage(now=context["now"])
    return None if windows is None else [Reading(w["name"], w["used_fraction"], w.get("resets_at"), "claude /usage", False) for w in windows]

if not has_reader("claude"): register("claude", read_usage, windows=["5h", "weekly"], stream_snapshot=_snap_claude)
