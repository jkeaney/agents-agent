"""Quota windows, usage history, and window allowance."""
from __future__ import annotations

import contextlib, fcntl, hashlib, json, os, re, subprocess, tempfile, time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from .config import QuotaCfg
from .scoring.tokens import _count
from .state import state_dir
from .usage import is_finite_number as _is_num

NEAR_THRESHOLD, MEASURED_FULL, UNKNOWN_RESET_RETRY_S = 0.85, 1.0, 6 * 3600
USAGE_PROBE_INTERVAL_S = CLAUDE_PROBE_INTERVAL_S = 600.0
DEFAULT_WINDOWS = ["5h", "weekly"]
BUSY_BACKOFF_S = 600
_NAMED, _UNITS, _RANK = {"weekly": 604800, "daily": 86400, "monthly": 2592000}, {"s": 1, "m": 60, "h": 3600, "d": 86400}, {"open": 0, "near": 1, "backoff": 2, "paused": 3}
SCHEMA_VERSION, HISTORY_MAX_BYTES = 1, 4 * 1024 * 1024
TOKEN_KEYS = ("input", "output", "cache_read", "cache_write")

def window_length(name: str) -> int:
    if (base := name.split(":", 1)[0]) in _NAMED: return _NAMED[base]
    if not (m := re.fullmatch(r"(\d+)([smhd])", base)) or int(m.group(1)) <= 0: raise ValueError(f"unknown quota window: {base!r}")
    return int(m.group(1)) * _UNITS[m.group(2)]

ALL_GROUPS = "*"  # groups sentinel for the account-level view: every window matches
window_matches = lambda name, groups: groups == ALL_GROUPS or not (p := name.partition(":"))[1] or (groups is not None and p[2] in groups)
_SHORTEST_KNOWN_WINDOW_S = min([window_length(n) for n in DEFAULT_WINDOWS] + list(_NAMED.values()))
quota_path = lambda: (Path(h) if (h := os.environ.get("AP_STATE_HOME")) else Path.home() / ".local" / "state" / "agent-pipeline") / "quota.json"
history_path = lambda: quota_path().with_name("usage-history.jsonl")

def _read_quota(path: Path) -> dict:
    try: return raw if isinstance((raw := json.loads(path.read_text())), dict) else {}
    except (OSError, ValueError): return {}

@dataclass
class Window:
    name: str; length_s: int; limit: int | None = None; used: int = 0; anchor: float | None = None
    paused_until: float | None = None; needs_probe: bool = False; reopened_at: float | None = None
    limit_source: str | None = None; limit_learned_at: float | None = None
    limit_expires_at: float | None = None; refusal_named: bool = False

_expired = lambda w, now: w.anchor is not None and now >= w.anchor + w.length_s
_pause_over = lambda w, now: w.paused_until is not None and now >= w.paused_until
_eff_used = lambda w, now: 0 if _expired(w, now) or _pause_over(w, now) else w.used
_reading_state = lambda v: "paused" if v >= MEASURED_FULL else "near" if v >= NEAR_THRESHOLD else "open"
_share = lambda w, now, r=None: min(r, MEASURED_FULL) if r is not None else (_eff_used(w, now) / w.limit if w.limit else None)
_state = lambda w, now, r=None: "paused" if w.paused_until is not None and now < w.paused_until else ("near" if (sh := _share(w, now, r)) is not None and sh >= NEAR_THRESHOLD else "open")

def _drop_limit(w: Window) -> None: w.limit = w.limit_source = w.limit_learned_at = w.limit_expires_at = None
def _roll(w: Window, now: float) -> None:
    if w.limit_source == "learned" and w.limit_expires_at is not None and now >= w.limit_expires_at: _drop_limit(w)
    if _pause_over(w, now): w.used, w.anchor, w.paused_until = 0, None, None
    elif _expired(w, now): w.used, w.anchor = 0, None
def _atomic_write(path: Path, data: str | bytes, prefix: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb" if isinstance(data, bytes) else "w") as f: f.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError): os.unlink(tmp)
        raise

class QuotaBook:
    def __init__(self, repo: Path, cfgs: dict[str, QuotaCfg] | None = None, readonly: bool = False,
                 *, legacy_fallback: bool = False):
        self.repo, self.cfgs, self.readonly = Path(repo), dict(cfgs or {}), readonly
        self.legacy_fallback = readonly or legacy_fallback
        self.path = quota_path(); self.lock_path = self.path.parent / "quota.lock"
        if not readonly: self.path.parent.mkdir(parents=True, exist_ok=True)
    def _read_raw(self) -> dict:
        path = self.path
        if self.legacy_fallback and not path.exists():
            try: path = state_dir(self.repo, create=False) / "quota.json"
            except (subprocess.CalledProcessError, OSError): return {}
        return _read_quota(path)

    def persisted_windows(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for acct, entry in self._read_raw().items():
            names = []
            for d in (entry.get("windows", []) if isinstance(entry, dict) else []):
                with contextlib.suppress(ValueError):
                    if isinstance(d, dict) and isinstance(n := d.get("name"), str) and window_length(n): names.append(n)
            out[str(acct)] = names
        return out

    def _configured_windows(self, account: str) -> list[str] | None:
        if (cfg := self.cfgs.get(account)) is None: return None
        if cfg.windows == DEFAULT_WINDOWS:
            with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
                import tomllib; from .config import CONFIG_NAME, user_accounts_path
                has_q = has_w = False
                for p in (self.repo / CONFIG_NAME, user_accounts_path()):
                    if p.is_file() and isinstance(q := tomllib.loads(p.read_text()).get("quota", {}), dict) and isinstance(q.get(account), dict):
                        has_q, has_w = True, has_w or ("windows" in q[account])
                if has_q and not has_w: return None
        return list(cfg.windows)

    def _reader_kind(self, account: str) -> str | None:
        from .config import CONFIG_NAME, EXECUTOR_NAMES, ConfigError, load_config
        if (self.repo / CONFIG_NAME).is_file():
            with contextlib.suppress(ConfigError, OSError):
                for p in load_config(self.repo).profiles.values():
                    if p.account == account and p.reader: return p.reader
        return account if account in EXECUTOR_NAMES else None

    def _names(self, account: str) -> list[str]:
        if (cfg_w := self._configured_windows(account)) is not None: return list(cfg_w)
        if (kind := self._reader_kind(account)):
            from . import usage
            if usage.reports_shares(kind) and (dec := usage.windows_for(kind)) is not None: return list(dec)
        return list(DEFAULT_WINDOWS)

    def _build(self, account: str, raw: dict, now: float | None = None) -> list[Window]:
        cfg, entry = self.cfgs.get(account), raw.get(account) if isinstance(raw.get(account), dict) else {}
        persisted = {d["name"]: d for d in entry.get("windows", []) if isinstance(d, dict) and isinstance(d.get("name"), str)}
        resets = {n: d["resets_at"] for n, d in self._live(entry.get("utilization"), now).items() if "resets_at" in d} if now is not None else {}
        is_cfg, base, wins = self._configured_windows(account) is not None, self._names(account), []
        for name in base + [n for n, d in persisted.items() if n not in base and d.get("refusal_named")]:
            try: length = window_length(name)
            except ValueError:
                if is_cfg: raise
                continue
            d, cfg_lim = persisted.get(name, {}), (cfg.limits.get(name) if cfg else None)
            limit = cfg_lim if cfg_lim is not None else d.get("limit")
            source = None if limit is None else ("declared" if cfg_lim is not None else "learned")
            w = Window(name=name, length_s=length, limit=limit, used=int(d.get("used", 0) or 0),
                       anchor=d.get("anchor"), paused_until=d.get("paused_until"),
                       needs_probe=bool(d.get("needs_probe", False)), reopened_at=d.get("reopened_at"),
                       limit_source=source, refusal_named=bool(d.get("refusal_named", False)))
            if source == "learned":
                la, ex = d.get("limit_learned_at"), d.get("limit_expires_at")
                w.limit_learned_at = la if _is_num(la) else None
                w.limit_expires_at = ex if _is_num(ex) else (w.anchor + length if _is_num(w.anchor) else None)
            if now is not None:
                if w.limit_source == "learned" and w.limit_expires_at is not None and now >= w.limit_expires_at: _drop_limit(w)
                if _expired(w, now) or _pause_over(w, now): w.used, w.anchor = 0, None
                if (ra := resets.get(name)) is not None and ((w.anchor is None and now < ra) or (w.anchor is not None and w.anchor < ra)):
                    w.anchor = ra - w.length_s
            wins.append(w)
        return wins

    def _write(self, raw: dict) -> None: _atomic_write(self.path, json.dumps(raw, indent=2, sort_keys=True) + "\n", ".quota.")
    @contextlib.contextmanager
    def _locked(self):
        if self.readonly: raise RuntimeError("quota book opened read-only")
        with open(self.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX); raw = self._read_raw(); yield raw; self._write(raw)

    @contextlib.contextmanager
    def _txn(self, account: str, now: float | None = None):
        with self._locked() as raw:
            wins = self._build(account, raw, now); yield wins
            entry = raw.get(account) if isinstance(raw.get(account), dict) else {}
            mine = {w.name for w in wins}
            raw[account] = {**entry, "windows": [asdict(w) for w in wins] + [d for d in entry.get("windows", []) if isinstance(d, dict) and d.get("name") not in mine]}

    windows = lambda self, account, now=None: self._build(account, self._read_raw(), now)
    measured_full = lambda self, account, now, groups=ALL_GROUPS: sorted(n for n, v in self.utilization(account, now).items() if v >= MEASURED_FULL and window_matches(n, groups))

    def window_status(self, account: str, now: float, groups: tuple[str, ...] | str | None = ALL_GROUPS) -> list[dict]:
        full, live = self.measured_full(account, now, groups), self.utilization(account, now)
        out = [{"name": w.name, "state": "paused" if w.name in full else _state(w, now, live.get(w.name)),
                "used": _eff_used(w, now), "limit": w.limit, "anchor": w.anchor,
                "paused_until": w.paused_until if w.paused_until is not None and now < w.paused_until else None,
                "needs_probe": w.needs_probe, "reopened_at": w.reopened_at, "share": _share(w, now, live.get(w.name))}
               for w in self.windows(account, now) if window_matches(w.name, groups)]
        named = {w["name"] for w in out}
        return out + [{"name": n, "state": _reading_state(live[n]), "used": 0, "limit": None, "anchor": None,
                       "paused_until": None, "needs_probe": False, "reopened_at": None, "share": min(live[n], MEASURED_FULL)}
                      for n in sorted(live) if n not in named and window_matches(n, groups)]

    def status(self, account: str, now: float, groups: tuple[str, ...] | str | None = ALL_GROUPS) -> str:
        live = self.utilization(account, now)
        states = ([_state(w, now, live.get(w.name)) for w in self.windows(account, now) if window_matches(w.name, groups)]
                  + [_reading_state(v) for n, v in live.items() if window_matches(n, groups)]
                  + (["backoff"] if self.backoff_until(account, now, groups=groups) is not None else []))
        return max(states, key=_RANK.__getitem__, default="open")
    def backoff_until(self, account: str, now: float, groups: tuple[str, ...] | str | None = ALL_GROUPS) -> float | None:
        e = self._read_raw().get(account, {})
        if not isinstance(e, dict): return None
        vals = [float(u) for u in (e.get("backoff_until"),) if _is_num(u) and u > now]
        if isinstance(gb := e.get("group_backoff"), dict):
            vals.extend(float(u) for g, u in gb.items() if _is_num(u) and u > now and (groups == ALL_GROUPS or (groups is not None and g in groups)))
        return max(vals) if vals else None
    def back_off(self, account: str, now: float, seconds: float = BUSY_BACKOFF_S, group: str | None = None) -> float:
        target = now + max(1.0, float(seconds))
        with self._locked() as raw:
            entry = raw.get(account) if isinstance(raw.get(account), dict) else {}
            if group:
                gb = dict(entry.get("group_backoff")) if isinstance(entry.get("group_backoff"), dict) else {}
                until = max(float(gb[group]) if _is_num(gb.get(group)) else 0.0, target)
                gb[group] = until; raw[account] = {**entry, "group_backoff": gb}
            else:
                until = max(float(entry["backoff_until"]) if _is_num(entry.get("backoff_until")) else 0.0, target)
                raw[account] = {**entry, "backoff_until": until}
        return until
    def headroom(self, account: str, now: float, groups: tuple[str, ...] | str | None = ALL_GROUPS) -> float:
        if self.measured_full(account, now, groups): return 0.0
        live = self.utilization(account, now)
        vals = ([1.0 if (sh := _share(w, now, live.get(w.name))) is None else 1.0 - sh for w in self.windows(account, now) if window_matches(w.name, groups)]
                + [1.0 - v for n, v in live.items() if window_matches(n, groups)])
        return max(0.0, min(vals, default=1.0))
    def paused_until(self, account: str, now: float, groups: tuple[str, ...] | str | None = ALL_GROUPS) -> float | None:
        return max((w.paused_until for w in self.windows(account) if w.paused_until is not None and now < w.paused_until and window_matches(w.name, groups)), default=None)
    def reopen_due(self, now: float) -> list[dict]:
        if self.readonly: raise RuntimeError("quota book opened read-only")
        self.refresh_usage(now)
        due = lambda raw: ((a, d) for a, e in raw.items() for d in (e.get("windows", []) if isinstance(e, dict) else [])
                           if isinstance(d, dict) and _is_num(d.get("paused_until")) and now >= d["paused_until"])
        if next(due(self._read_raw()), None) is None: return []
        out = []
        with self._locked() as raw:
            for acct, d in due(raw):
                out.append({"account": str(acct), "window": d.get("name"), "paused_until": d["paused_until"]})
                d.update(used=0, anchor=None, paused_until=None, reopened_at=now)
                if d.get("limit_source") != "declared" and (not _is_num(exp := d.get("limit_expires_at")) or exp <= now):
                    d.update(limit=None, limit_source=None, limit_learned_at=None, limit_expires_at=None)
        return out
    def record_run(self, account: str, requests: int, now: float, ok: bool = False) -> None:
        with self._txn(account, now) as wins:
            for w in wins:
                _roll(w, now); w.anchor = now if w.anchor is None else w.anchor; w.used += requests; w.reopened_at = None
                if ok: w.needs_probe = False

    def record_utilization(self, account: str, windows: dict, now: float, resets: dict | None = None,
                           sources: dict | None = None, estimates: dict | None = None) -> list[dict]:
        if not (vals := {str(k): float(v) for k, v in (windows or {}).items() if _is_num(v)}): return []
        rs = {str(k): float(v) for k, v in (resets or {}).items() if _is_num(v)}
        with self._locked() as raw:
            entry = raw.get(account) if isinstance(raw.get(account), dict) else {}
            util = dict(entry.get("utilization")) if isinstance(entry.get("utilization"), dict) else {}
            for name, v in vals.items():
                if isinstance(old := util.get(name), dict) and _is_num(old.get("ts")) and old["ts"] > now: continue
                d = {"value": v, "ts": now}
                if name in rs: d["resets_at"] = rs[name]
                if isinstance((sources or {}).get(name), str): d["source"] = sources[name]
                if (estimates or {}).get(name): d["estimate"] = True
                util[name] = d
            entry = raw[account] = {**entry, "utilization": util}
            live, wins, stored, cleared, changed = self._live(util, now), self._build(account, raw, now), {d.get("name"): d for d in entry.get("windows", []) if isinstance(d, dict)}, [], False
            for w in wins:
                old = stored.get(w.name, {})
                if (old.get("anchor") is not None and w.anchor != old["anchor"]) or (old.get("limit") is not None and w.limit is None): changed = True
                if (v := live.get(w.name, {}).get("value")) is None or v >= MEASURED_FULL: continue
                if w.paused_until is not None:
                    cleared.append({"account": account, "window": w.name, "paused_until": w.paused_until}); w.paused_until, w.needs_probe, changed = None, False, True
                if w.limit and w.limit_source == "learned" and v < NEAR_THRESHOLD and _eff_used(w, now) / w.limit >= NEAR_THRESHOLD: _drop_limit(w); changed = True
            if changed:
                mine = {w.name for w in wins}
                raw[account] = {**entry, "windows": [asdict(w) for w in wins] + [d for d in entry.get("windows", []) if isinstance(d, dict) and d.get("name") not in mine]}
            return cleared

    utilization = lambda self, account, now: {n: d["value"] for n, d in self.utilization_status(account, now).items()}
    def utilization_status(self, account: str, now: float) -> dict[str, dict]:
        e = self._read_raw().get(account)
        return self._live(e.get("utilization") if isinstance(e, dict) else None, now)
    @classmethod
    def cached_utilization(cls, account: str, now: float) -> dict[str, dict]:
        """Recent readings from the shared quota file, available without a repo."""
        entry = _read_quota(quota_path()).get(account)
        util = entry.get("utilization") if isinstance(entry, dict) else None
        return {n: {**d, "source": util[n].get("source")}
                for n, d in cls._live(util, now).items() if now < d["ts"] + USAGE_PROBE_INTERVAL_S}

    def qwen_calibration(self, account: str) -> dict | None:
        e = self._read_raw().get(account)
        cal = e.get("qwen_calibration") if isinstance(e, dict) else None
        if not isinstance(cal, dict): return None
        lim, rst, cat = cal.get("limit"), cal.get("reset_at"), cal.get("calibrated_at")
        return {"limit": int(lim), "reset_at": float(rst), "calibrated_at": float(cat)} if _is_num(lim) and lim > 0 and _is_num(rst) and _is_num(cat) else None
    @staticmethod
    def _live(util, now: float) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for name, d in (util.items() if isinstance(util, dict) else ()):
            if not isinstance(d, dict) or not _is_num(d.get("value")) or not _is_num(d.get("ts")): continue
            ra = d.get("resets_at")
            if _is_num(ra):
                if now >= ra: continue
            else:
                try: length = window_length(name)
                except ValueError: length = _SHORTEST_KNOWN_WINDOW_S
                if now - d["ts"] > length: continue
            out[name] = {"value": float(d["value"]), "ts": float(d["ts"])}
            if _is_num(ra): out[name]["resets_at"] = float(ra)
            if d.get("estimate") is True: out[name]["estimate"] = True
        return out

    def refresh_usage(self, now: float, accounts=None, *, cfg=None, respect_probe_switches: bool = False) -> None:
        if self.readonly: raise RuntimeError("quota book opened read-only")
        from . import state, usage; from .config import CONFIG_NAME, EXECUTOR_NAMES, load_config
        usage.load_builtin()
        if cfg is None and (self.repo / CONFIG_NAME).is_file(): cfg = load_config(self.repo)
        readers = {n: n for n in EXECUTOR_NAMES if usage.has_reader(n)}
        profiles = getattr(cfg, "profiles", None) or {}
        readers.update({p.account: p.reader for p in profiles.values() if p.reader and usage.has_reader(p.reader)})
        cache_path = self.path.with_name("usage-probes.json")
        def attempts():
            try: return data if isinstance((data := json.loads(cache_path.read_text())), dict) else {}
            except (OSError, ValueError): return {}
        fresh = lambda c, a: _is_num(c.get(a)) and now < c[a] + USAGE_PROBE_INTERVAL_S
        for account, kind in readers.items():
            if accounts is not None and account not in accounts: continue
            if respect_probe_switches:
                probe = os.environ.get(f"AP_{kind.upper()}_USAGE_PROBE", "").strip().lower()
                if probe in ("off", "0", "false", "no"): continue
            if fresh(attempts(), account): continue
            with open(self.lock_path, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if fresh(cache := attempts(), account): continue
                cache[account] = now; _atomic_write(cache_path, json.dumps(cache), "usage-probes.")
            readings, failed = usage.read_with_status(account, kind, context={"now": now, "repo": self.repo, "config": cfg, "book": self})
            for r in (readings or ([None] if failed else [])):
                with contextlib.suppress(OSError, subprocess.CalledProcessError):
                    state.append_log(self.repo, {"ts": now, "event": "usage", "run_id": f"ask-usage-{account}-{now}", "account": account, "window": r.window if r else None, "used": r.used if r else None, "resets_at": r.resets_at if r else None, "source": r.source if r else kind, "estimate": r.estimate if r else None, "tokens": r.tokens if r else None, "requests": r.requests if r else None})
            if (shared := [r for r in readings or [] if r.used is not None]):
                self.record_utilization(account, {r.window: r.used for r in shared}, now, {r.window: r.resets_at for r in shared if r.resets_at is not None}, {r.window: r.source for r in shared}, {r.window: r.estimate for r in shared if r.estimate})

    def mark_hit(self, account: str, now: float, reset_at: float | None, window: str | None = None,
                 group: str | None = None, *, busy: bool = False) -> tuple[str, float, bool] | None:
        if reset_at is not None and reset_at <= now: reset_at = None
        if busy:
            secs = (reset_at - now) if reset_at is not None else BUSY_BACKOFF_S
            until = self.back_off(account, now, seconds=secs, group=group)
            return (f"backoff:{group}" if group else "backoff"), until, False
        cal_tokens = None
        if reset_at is not None and window in (None, "weekly") and self._reader_kind(account) == "qwen":
            from .usage.qwen import tokens_in_window
            if (counts := tokens_in_window(reset_at - _NAMED["weekly"], now)) is not None and counts[0] > 0: cal_tokens = counts[0]
        live = self.utilization_status(account, now)
        with self._txn(account, now) as wins:
            if not wins and window is None: return None
            for w in wins: _roll(w, now)
            by_len = sorted(wins, key=lambda w: w.length_s)
            if window is not None:
                name = window if ":" in window else (f"{window}:{group}" if group else window)
            else:
                base_w = (next((w for w in by_len if w.length_s >= reset_at - now), by_len[-1])
                          if reset_at is not None else next((w for w in by_len if w.anchor is not None), by_len[0]))
                base_name = base_w.name.split(":", 1)[0]
                name = f"{base_name}:{group}" if group else base_name
            if (target := next((w for w in wins if w.name == name), None)) is None:
                target = Window(name=name, length_s=window_length(name), refusal_named=True); wins.append(target)
            new_until = reset_at if reset_at is not None else (live[target.name]["resets_at"] if live.get(target.name, {}).get("resets_at", 0) > now else (target.anchor + target.length_s if target.anchor is not None else now + UNKNOWN_RESET_RETRY_S))
            if reset_at is None and not (live.get(target.name, {}).get("resets_at", 0) > now) and target.anchor is None: target.needs_probe = True
            target.reopened_at = None; target.paused_until = new_until if target.paused_until is None else max(target.paused_until, new_until)
            if target.limit is None and target.used > 0:
                target.limit, target.limit_source, target.limit_learned_at, target.limit_expires_at = target.used, "learned", now, new_until
            result = target.name, target.paused_until, reset_at is not None
        if cal_tokens is not None:
            with self._locked() as raw:
                entry = raw.get(account) if isinstance(raw.get(account), dict) else {}
                raw[account] = {**entry, "qwen_calibration": {"limit": cal_tokens, "reset_at": float(reset_at), "calibrated_at": float(now)}}
        return result

# --- reset parsing -------------------------------------------------------------
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|z|[+-]\d{2}:?\d{2})?")
_UNIT = r"(?:d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)"
_TOKEN, _SEP = re.compile(rf"(\d+)\s*({_UNIT})(?![a-z])", re.I), re.compile(r"\s*(?:,\s*(?:and\s+)?|and\s+)?\s*", re.I)
_DUR_START = re.compile(rf"(?:^\s*|\b(?:in|after|within|for)\s+)(?=\d+\s*{_UNIT}(?![a-z]))", re.I)
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_CLOCK = re.compile(r"(?:\b(mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)\b\.?,?\s+)?\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?(?![a-z])", re.I)
_ZONE = re.compile(r"\(([A-Za-z_]+(?:/[A-Za-z0-9_+\-]+)+)\)")

def _zone(name: str | None):
    if not name: return None
    try: from zoneinfo import ZoneInfo; return ZoneInfo(name)
    except Exception: return None

def parse_reset(text: str, now: float, tz_name: str | None = None) -> float | None:
    try:
        if not isinstance(text, str) or not text.strip(): return None
        zone = _zone(tz_name) or ((zm := _ZONE.search(text)) and _zone(zm.group(1))) or None
        if (m := _ISO.search(text)):
            with contextlib.suppress(ValueError):
                dt = datetime.fromisoformat(m.group(0))
                return float((dt if dt.tzinfo else dt.replace(tzinfo=zone or timezone.utc)).timestamp())
        if (m := _DUR_START.search(text)):
            pos, total, seen = m.end(), 0, False
            while (t := _TOKEN.match(text, pos)): total += int(t.group(1)) * _UNITS[t.group(2).lower()[0]]; seen, pos = True, _SEP.match(text, t.end()).end()
            if seen: return float(now + total)
        if (m := _CLOCK.search(text)):
            dow, hh, mm, ap = m.group(1), int(m.group(2)), int(m.group(3) or 0), m.group(4).lower()
            if 1 <= hh <= 12 and mm <= 59:
                hour, want = hh % 12 + (12 if ap == "p" else 0), (_DAYS.index(dow.lower()[:3]) if dow else None)
                today = datetime.fromtimestamp(now, zone).date() if zone else datetime.fromtimestamp(now).date()
                for add in range(9):
                    day = today + timedelta(days=add)
                    if want is not None and day.weekday() != want: continue
                    if (ts := (datetime(day.year, day.month, day.day, hour, mm, tzinfo=zone)).timestamp()) > now: return float(ts)
    except Exception: pass
    return None

def window_from_text(text: str) -> str | None:
    cleaned = re.sub(r"\bresets?\s+in\s+\d+\s*(?:h(?:ours?)?|days?)\b", "", text or "", flags=re.I)
    for pat, name in ((r"\b(?:5[ -]?hour|5h|session)\b", "5h"), (r"\b(?:weekly|7[ -]?day|week)\b", "weekly"), (r"\b(?:monthly|month)\b", "monthly")):
        if re.search(pat, cleaned, re.I): return name
    return None

# --- usage history & allowance -------------------------------------------------
_group = lambda g: None if g in (None, "") else str(g)

def _append_hist(record: dict) -> dict:
    path = history_path(); path.parent.mkdir(parents=True, exist_ok=True)
    enc = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    with open(path.with_name("quota.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with open(path, "ab+") as fh:
            end = fh.seek(0, os.SEEK_END)
            if end:
                fh.seek(end - 1)
                if fh.read(1) != b"\n": fh.write(b"\n")
            fh.write(enc)
        if path.stat().st_size > HISTORY_MAX_BYTES:
            lines = path.read_bytes().splitlines(keepends=True); _atomic_write(path, b"".join(lines[-(len(lines) // 2):]), ".usage-history.")
    return record
def append_own(account: str, group: str | None = None, project: str | os.PathLike | None = None, run_id: str | None = None, model: str = "", effort: str | None = None, tokens: dict | None = None, requests: int | None = None, ts: float | None = None) -> dict:
    src = tokens if isinstance(tokens, dict) else {}
    proj = hashlib.sha256(str(Path(os.fspath(project)).resolve()).encode("utf-8", "replace")).hexdigest() if project else None
    return _append_hist({"schema": SCHEMA_VERSION, "kind": "own", "ts": float(ts) if _is_num(ts) else time.time(), "account": account, "group": _group(group), "project": proj, "run_id": str(run_id) if run_id is not None else None, "model": model, "effort": str(effort) if effort is not None else None, "tokens": {k: _count(src.get(k)) for k in TOKEN_KEYS}, "requests": _count(requests)})
