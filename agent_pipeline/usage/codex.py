"""Codex usage reader via `codex app-server` with session-file fallback."""
from __future__ import annotations
import contextlib, json, os, re, selectors, subprocess, time
from pathlib import Path
from typing import Iterable
from . import Reading, is_finite_number, register

CODEX_PROBE_TIMEOUT_S, CODEX_WINDOWS, _RPC_INIT_ID, _RPC_READ_ID = 10.0, ("5h", "weekly"), 1, 2
_probe_enabled = lambda: os.environ.get("AP_CODEX_USAGE_PROBE", "").strip().lower() not in ("off", "0", "false", "no")
_codex_home = lambda: Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME") else Path.home() / ".codex"
_window_name = lambda m: None if not is_finite_number(m) or m <= 0 else ("5h" if m == 300 else "weekly" if m == 10080 else "monthly" if m >= 43200 else f"{int(m)}m")

def _parse_window(win, *, source: str, estimate: bool, now: float | None = None, zero_on_passed_reset: bool = False) -> Reading | None:
    if not isinstance(win, dict): return None
    name = _window_name(win.get("windowDurationMins") if "windowDurationMins" in win else win.get("window_minutes"))
    pct = win.get("usedPercent") if "usedPercent" in win else win.get("used_percent")
    if name is None or not is_finite_number(pct) or not (0 <= pct <= 100): return None
    used, raw_reset = float(pct) / 100.0, (win.get("resetsAt") if "resetsAt" in win else win.get("resets_at"))
    resets_at = float(raw_reset) if is_finite_number(raw_reset) else None
    if zero_on_passed_reset and resets_at is not None and now is not None and resets_at <= now: used, resets_at = 0.0, None
    return Reading(name, used, resets_at, source, estimate)

_POOL_RE = re.compile(r"[a-z0-9-]+")

def _parse_windows(container: dict, *, source: str, estimate: bool, now: float | None = None, zero_on_passed_reset: bool = False) -> list[Reading]:
    keys = [k for k in ("primary", "secondary") if k in container] + sorted(k for k in container if isinstance(k, str) and k not in ("primary", "secondary"))
    out = []
    for slot in keys:
        win = container.get(slot)
        if not isinstance(win, dict) or ("windowDurationMins" not in win and "window_minutes" not in win): continue
        if (r := _parse_window(win, source=source, estimate=estimate, now=now, zero_on_passed_reset=zero_on_passed_reset)) is not None:
            out.append(r)
    return out

def _readings_from_server(result: dict) -> list[Reading]:
    by_id = result.get("rateLimitsByLimitId") if isinstance(result, dict) else None
    if not isinstance(by_id, dict): return []
    out = _parse_windows(codex_limits, source="codex app-server", estimate=False) if isinstance(codex_limits := by_id.get("codex"), dict) else []
    for limit_id in sorted(k for k in by_id if isinstance(k, str) and k != "codex"):
        if not isinstance(val := by_id[limit_id], dict) or not _POOL_RE.fullmatch(pool := limit_id.lower()): continue
        out.extend(Reading(f"{r.window}:{pool}", r.used, r.resets_at, r.source, r.estimate)
                   for r in _parse_windows(val, source="codex app-server", estimate=False))
    return out

def _parse_rpc_line(line: str, read_id: int = _RPC_READ_ID) -> tuple[bool, dict | None]:
    if not (stripped := line.strip()): return False, None
    try: msg = json.loads(stripped)
    except ValueError: return True, None
    if not isinstance(msg, dict) or msg.get("error") is not None: return True, None
    return (True, (msg.get("result") if isinstance(msg.get("result"), dict) else None)) if msg.get("id") == read_id else (False, None)

def _parse_rpc_lines(lines: Iterable[str], read_id: int = _RPC_READ_ID) -> dict | None:
    for line in lines:
        done, result = _parse_rpc_line(line, read_id=read_id)
        if done: return result
    return None

def _rpc(*, keep_env=(), timeout: float = CODEX_PROBE_TIMEOUT_S) -> dict | None:
    if not _probe_enabled(): return None
    from .. import procs; from ..executors import EXECUTORS, _binary, scrub_env
    env, _ = scrub_env(dict(os.environ), (*EXECUTORS["codex"].keep_env, *keep_env))
    try: proc = subprocess.Popen([_binary("codex"), "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True, env=env)
    except OSError: return None
    sel = selectors.DefaultSelector()
    try:
        assert proc.stdin is not None and proc.stdout is not None
        msgs = ({"jsonrpc": "2.0", "id": _RPC_INIT_ID, "method": "initialize", "params": {"clientInfo": {"name": "agent-pipeline", "version": "1.0"}}},
                {"jsonrpc": "2.0", "method": "initialized"}, {"jsonrpc": "2.0", "id": _RPC_READ_ID, "method": "account/rateLimits/read"})
        try:
            for msg in msgs: proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
            proc.stdin.flush()
        except OSError: return None
        fd = proc.stdout.fileno(); sel.register(fd, selectors.EVENT_READ); deadline, buf = time.monotonic() + timeout, b""
        while True:
            while b"\n" in buf:
                raw_line, buf = buf.split(b"\n", 1)
                done, result = _parse_rpc_line(raw_line.decode("utf-8", errors="replace"))
                if done: return result
            if (rem := deadline - time.monotonic()) <= 0 or not sel.select(timeout=rem): return None
            if not (chunk := os.read(fd, 4096)): break
            buf += chunk
        if buf.strip():
            done, result = _parse_rpc_line(buf.decode("utf-8", errors="replace"))
            if done and proc.poll() in (0, None): return result
        return None
    finally:
        sel.close(); procs.kill_group(proc.pid, proc)
        for s in (proc.stdin, proc.stdout):
            if s is not None:
                with contextlib.suppress(OSError): s.close()
        with contextlib.suppress(OSError): proc.wait()

def _extract_rate_limits(obj: dict) -> dict | None:
    if (k := obj.get("type")) == "event_msg" and isinstance(p := obj.get("payload"), dict) and p.get("type") == "token_count": rl = p.get("rate_limits")
    elif k == "token_count": rl = obj.get("rate_limits")
    else: return None
    return rl if isinstance(rl, dict) else None

def _read_session_fallback(now: float) -> list[Reading]:
    if not (sdir := _codex_home() / "sessions").is_dir(): return []
    try: cands = list(sdir.rglob("rollout-*.jsonl"))
    except OSError: return []
    best = None
    for p in cands:
        with contextlib.suppress(OSError):
            k = (p.stat().st_mtime, p.name, p)
            if best is None or k[:2] > best[:2]: best = k
    if best is None: return []
    last_rl = None
    with contextlib.suppress(OSError), best[2].open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if (s := line.strip()):
                with contextlib.suppress(ValueError):
                    if isinstance(obj := json.loads(s), dict) and (rl := _extract_rate_limits(obj)) is not None: last_rl = rl
    return [] if last_rl is None else _parse_windows(last_rl, source="codex session file", estimate=True, now=now, zero_on_passed_reset=True)

def read_codex_usage(account: str, *, context: dict | None = None, _rpc=_rpc) -> list[Reading]:
    ctx = context or {}
    now = time.time() if ctx.get("now") is None else float(ctx["now"])
    keep_env = ctx["config"].keep_env if ctx.get("keep_env") is None and ctx.get("config") is not None else ctx.get("keep_env")
    return _readings_from_server(res) if (res := _rpc(keep_env=keep_env or ())) is not None else _read_session_fallback(now)

register("codex", read_codex_usage, windows=list(CODEX_WINDOWS))
