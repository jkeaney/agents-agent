"""Lightweight, host-aware orchestrator telemetry."""
from __future__ import annotations

import json, os, posixpath, re, shlex, time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .usage import is_number

_READ_TOOLS = frozenset({"read", "grep", "glob", "read_file", "grep_search", "find_by_name"})
_EDIT_TOOLS = frozenset({"edit", "write", "edit_file", "write_file", "replace_file_content"})
_BASH_TOOLS = frozenset({"bash", "shell", "exec_command"})
_PATH_EXT_RE = re.compile(r".+\.[A-Za-z0-9]{1,8}$")
_AP_REJECT_RE = re.compile(r"(?:^|[\s;&|(/`])(?:ap|aa)(?:\s+--repo(?:=\S+|\s+\S+))*\s+(?:reject\b|record\b[^\n;&|]*--outcome(?:=|\s+)rework\b)")
_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_CACHE_READ_KEYS = ("cache_read", "cache_read_input_tokens", "cache_read_tokens", "cached_input_tokens", "cachedTokens")
_int = lambda v: int(v) if is_number(v) and v >= 0 else 0
_opt_int = lambda v: int(v) if is_number(v) and v >= 0 else None
_opt_float = lambda v: float(v) if is_number(v) and v >= 0 else None


def _extract_cache_read(src: dict) -> int | None:
    for k in _CACHE_READ_KEYS:
        if (v := _opt_int(src.get(k))) is not None:
            return v
    return None


def _qwen_log_total(src: dict) -> int:
    """Qwen usage-log record total: inputTokens + outputTokens + cachedTokens, the same sum as
    scoring.tokens.qwen_log_usage and usage.qwen. (A result event's snake_case `usage` is a different shape.)"""
    return sum(_int(src.get(k)) for k in ("inputTokens", "outputTokens", "cachedTokens"))


def _extract_cost_usd(obj: dict) -> float | None:
    for k in ("cost_usd", "costUSD"):
        if (v := _opt_float(obj.get(k))) is not None:
            return v
    return None


def is_review_item(item) -> bool:
    """True when an item id ends in `-review` (case-insensitive): a review-only
    dispatch that can never land, is recorded `abandoned`, and never counts as
    a routing trial. The one copy of the rule; route and stats import it."""
    return isinstance(item, str) and item.strip().lower().endswith("-review")


_REL_SINCE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$", re.I)
_REL_UNIT_S = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0, "w": 604800.0}


def _parse_ts(val) -> float | None:
    if is_number(val): return float(val)
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if m := _REL_SINCE_RE.match(s):
            return time.time() - float(m.group(1)) * _REL_UNIT_S[m.group(2).lower()]
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
        except ValueError: return None
    return None


def _session_stem_filter(path: Path) -> str | None:
    stem = path.stem
    for _, d in _iter_jsonl(path):
        if d.get("sessionId") == stem:
            return stem
    return None


def _session_start_ts(path: Path) -> float | None:
    stem = _session_stem_filter(path)
    earliest: float | None = None
    for _, d in _iter_jsonl(path):
        if stem and isinstance(d.get("sessionId"), str) and d["sessionId"] != stem:
            continue
        ts = _parse_ts(d.get("timestamp") or d.get("localDate"))
        if ts is not None and (earliest is None or ts < earliest):
            earliest = ts
    return earliest


def _safe_expanduser(raw: str) -> Path:
    p = Path(raw)
    try:
        return p.expanduser()
    except RuntimeError:
        return p


def _norm_path(raw: str, aliases: tuple[Path, ...], worktrees: list[Path]) -> tuple[str | None, bool]:
    s = raw.strip().strip("'\"")
    if not s or s.startswith(("-", "http://", "https://")): return None, False
    p = _safe_expanduser(s)
    if p.is_absolute():
        cands = (p.resolve(), Path(os.path.abspath(p)))
        for in_wt, roots in ((True, worktrees), (False, aliases)):
            for root in roots:
                for cand in cands:
                    try: return cand.relative_to(root).as_posix(), in_wt
                    except ValueError: pass
        return p.as_posix(), False
    while s.startswith("./"): s = s[2:]
    return (s or None), False


def _iter_jsonl(path: Path):
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if line.strip():
                    try:
                        if isinstance(obj := json.loads(line), dict): yield idx, obj
                    except ValueError: continue
    except OSError: return


def run_usage_detail(ev: dict) -> tuple[int, int | None, int | None]:
    """(total, cache_read, remaining) for one run record. Total includes cache reads;
    cache_read and remaining are None when the breakdown is missing or inconsistent,
    and also when the record carries no token measurement at all (total 0)."""
    for src in (ev.get("usage_norm"), ev.get("tokens"), ev.get("usage")):
        if not isinstance(src, dict): continue
        cache = _extract_cache_read(src)
        tot = (_int(src.get("total")) or _int(src.get("total_tokens")) or _int(src.get("totalTokens"))
               or sum(_int(src.get(k)) for k in ("input", "output", "cache_read", "cache_write")))
        if not tot:
            if "cached_input_tokens" in src:
                tot = _int(src.get("input_tokens")) + _int(src.get("output_tokens"))
            else:
                tot = (sum(_int(src.get(k)) for k in (*_USAGE_KEYS, "cache_read_tokens", "thinking_tokens"))
                       or _qwen_log_total(src))
        if tot > 0:
            if cache is None or cache > tot:
                return tot, None, None
            return tot, cache, tot - cache
    return 0, None, None


def run_usage(ev: dict) -> tuple[int, int]:
    """(total, cache_read) for one run record. The one token rule: a total includes cache reads.
    Worker, per-run and review token figures all read tokens through here."""
    tot, cache, _ = run_usage_detail(ev)
    return tot, (cache or 0)


class _RoleAcc:
    def __init__(self) -> None:
        self.total = 0
        self.cache_read_sum = 0
        self.missing_breakdown = False
        self.unmeasured = 0
        self.measured_usd_sum = 0.0
        self.measured_usd_count = 0
        self.missing_usd = False
        self.active = False

    def add(self, total: int, cache_read: int | None, cost_usd: float | None = None, *, active: bool = False) -> None:
        if total > 0:
            self.active = True
            self.total += total
            if cache_read is None or cache_read > total:
                self.missing_breakdown = True
            else:
                self.cache_read_sum += cache_read
        elif active:
            self.active = True
            self.unmeasured += 1
        if cost_usd is not None:
            self.active = True
            self.measured_usd_sum += cost_usd
            self.measured_usd_count += 1
        elif total > 0 or active:
            self.missing_usd = True

    def cache_read(self) -> int | None:
        if self.unmeasured:
            return None
        if self.total == 0:
            return 0
        return None if self.missing_breakdown else self.cache_read_sum

    def remaining(self) -> int | None:
        cr = self.cache_read()
        return None if cr is None else self.total - cr

    def measured_cost_usd(self) -> float | None:
        if self.measured_usd_count == 0 or self.missing_usd:
            return None
        return round(self.measured_usd_sum, 6)

    def to_dict(self, landed_builders: int) -> dict:
        cr, rem, usd = self.cache_read(), self.remaining(), self.measured_cost_usd()
        tok_ratio = lambda v: round(v / landed_builders, 2) if landed_builders > 0 and v is not None and not self.unmeasured else None
        return {
            "total": self.total,
            "unmeasured_runs": self.unmeasured,
            "cache_read": cr,
            "remaining": rem,
            "measured_cost_usd": usd,
            "per_landed_builder": {
                "total": tok_ratio(self.total),
                "cache_read": tok_ratio(cr),
                "remaining": tok_ratio(rem),
                "measured_cost_usd": round(usd / landed_builders, 6) if landed_builders > 0 and usd is not None else None,
            },
        }


def _combine_roles(accs: tuple[_RoleAcc, ...], landed_builders: int) -> dict:
    comb = _RoleAcc()
    for acc in accs:
        comb.total += acc.total
        comb.cache_read_sum += acc.cache_read_sum
        comb.missing_breakdown = comb.missing_breakdown or (acc.total > 0 and acc.missing_breakdown)
        comb.unmeasured += acc.unmeasured
        if acc.active:
            comb.active = True
            if acc.measured_usd_count > 0 and not acc.missing_usd:
                comb.measured_usd_sum += acc.measured_usd_sum
                comb.measured_usd_count += acc.measured_usd_count
            else:
                comb.missing_usd = True
    return comb.to_dict(landed_builders)


def _read_runs_log(aliases: tuple[Path, ...], since_ts: float | None) -> dict:
    log_path = next((r / s for r in aliases for s in (".agent-pipeline/runs.jsonl", ".git/agent-pipeline/runs.jsonl") if (r / s).is_file()), None)
    landings, worktrees, rejected, linked, rework = 0, [], set(), set(), set()
    green_files: dict[str, float | None] = {}
    runs: dict[str, dict] = {}
    review_costs: list[tuple[float | None, int, int | None, float | None]] = []
    for idx, ev in (_iter_jsonl(log_path) if log_path else ()):
        event, outcome, rid = ev.get("event"), ev.get("outcome"), ev.get("run_id")
        if event in ("demoted", "demotion_cleared"):
            continue
        ev_ts = _parse_ts(ev.get("ts"))
        role_tag = str(ev.get("role") or "").strip().lower()
        # Same rule as scoring/log.py ledger_runs: a cost event tagged reviewer, or carrying
        # tokens, is a reviewer cost; so are `reviewer_tokens` on an outcome event.
        if event == "cost" and (role_tag in ("review", "reviewer") or isinstance(ev.get("tokens"), dict)):
            tot, cr, _ = run_usage_detail(ev)
            review_costs.append((ev_ts, tot, cr, _extract_cost_usd(ev)))
            continue
        if event == "outcome" and isinstance(ev.get("reviewer_tokens"), dict):
            tot, cr, _ = run_usage_detail({"tokens": ev["reviewer_tokens"]})
            review_costs.append((ev_ts, tot, cr, None))
        rkey = rid if isinstance(rid, str) and rid else f"__idx_{idx}"
        rec = runs.setdefault(rkey, {
            "last_ts": None, "item": None, "is_review": False, "total": 0, "cache_read": None,
            "cost_usd": None, "landed": False, "settled": False, "events": [],
        })
        if ev_ts is not None and (rec["last_ts"] is None or ev_ts > rec["last_ts"]):
            rec["last_ts"] = ev_ts
        if isinstance(item := (ev.get("item_id") or ev.get("item")), str) and item.strip() and not rec["item"]:
            rec["item"] = item
        if role_tag in ("review", "reviewer") or is_review_item(rec["item"]):
            rec["is_review"] = True
        tot, cr, _ = run_usage_detail(ev)
        if tot > 0 and (tot, cr is not None, cr or 0) > (rec["total"], rec["cache_read"] is not None, rec["cache_read"] or 0):
            rec["total"], rec["cache_read"] = tot, cr
        if (usd := _extract_cost_usd(ev)) is not None:
            rec["cost_usd"] = usd
        if event != "start":
            rec["settled"] = True
        if event == "landed":
            rec["landed"] = True
        elif event == "outcome" and isinstance(outcome, str) and outcome:
            rec["landed"] = outcome in ("landed", "rework-landed")
        elif event in ("rejected", "rework", "abandoned", "escalated"):
            rec["landed"] = False
        elif outcome in ("landed", "rework-landed"):
            rec["landed"] = True
        rec["events"].append((ev_ts, ev))

    builder_acc, review_acc = _RoleAcc(), _RoleAcc()
    for rec in runs.values():
        if since_ts is not None and rec["last_ts"] is not None and rec["last_ts"] < since_ts:
            continue
        is_rev = rec["is_review"] or is_review_item(rec["item"])
        if is_rev:
            review_acc.add(rec["total"], rec["cache_read"], rec["cost_usd"], active=rec["settled"] or rec["total"] > 0)
        else:
            builder_acc.add(rec["total"], rec["cache_read"], rec["cost_usd"], active=rec["settled"] or rec["total"] > 0)
            if rec["landed"]:
                landings += 1
        for ev_ts, ev in rec["events"]:
            event, outcome, rid = ev.get("event"), ev.get("outcome"), ev.get("run_id")
            if event in ("rejected", "rework") or outcome in ("rejected", "rework"):
                if isinstance(rid, str) and rid: rejected.add(rid)
                if isinstance(ev.get("next_run"), str) and ev["next_run"]: linked.add(ev["next_run"])
            elif isinstance(rid, str) and rid and (_int(ev.get("round")) > 1 or _int(ev.get("attempt")) > 1):
                if isinstance(ev.get("prev_run"), str) and ev["prev_run"]: linked.add(rid)
                rework.add(rid)
            bad = outcome in ("error", "fail", "failed", "timeout", "quota", "auth", "rejected", "rework", "gate-fail") or event in ("rejected", "rework", "gate-fail", "escalated", "verify-failed") or bool(ev.get("failures"))
            if not bad and (outcome in ("ok", "landed", "rework-landed", "green", "passed") or event in ("verified", "landed") or ev.get("green") is True):
                if isinstance(ev.get("worktree"), str) and ev["worktree"].strip():
                    wt = _safe_expanduser(ev["worktree"])
                    worktrees.extend(x for x in (wt.resolve(), Path(os.path.abspath(wt))) if x not in worktrees)
                for val in (ev.get(k) for k in ("diff_stat", "files", "changed_files")):
                    items = (val if isinstance(val, list) else val["paths"] if isinstance(val, dict) and isinstance(val.get("paths"), list)
                             else val["files"] if isinstance(val, dict) and isinstance(val.get("files"), list)
                             else list(val.keys()) if isinstance(val, dict) else [ln.split("|", 1)[0].strip() for ln in val.splitlines() if "file" not in ln and "changed" not in ln] if isinstance(val, str) else [])
                    for it in items:
                        p = it if isinstance(it, str) else (it.get("path") or it.get("file") or it.get("file_path") if isinstance(it, dict) else None)
                        if isinstance(p, str) and p.strip() and (n := _norm_path(p, aliases, worktrees)[0]):
                            if n not in green_files or (ev_ts is not None and (green_files[n] is None or ev_ts < green_files[n])):
                                green_files[n] = ev_ts
    for ev_ts, tot, cr, usd in review_costs:
        if since_ts is not None and ev_ts is not None and ev_ts < since_ts:
            continue
        review_acc.add(tot, cr, usd, active=True)
    return {"landings": landings, "green_files": green_files, "worktrees": worktrees,
            "rework_loops": len(rejected | (rework - linked)),
            "worker_tokens": builder_acc.total, "worker_cache_read_tokens": builder_acc.cache_read(),
            "builder_acc": builder_acc, "review_acc": review_acc}


def _fs_test(path: Path, kind: str) -> bool:
    """Path.is_file()/is_dir() that treats OSError/ValueError (too long, NUL) as False."""
    try:
        return path.is_file() if kind == "file" else path.is_dir()
    except (OSError, ValueError):
        return False


class _Tracker:
    def __init__(self, aliases: tuple[Path, ...], log_info: dict):
        self.aliases, self.green_files, self.worktrees = aliases, log_info["green_files"], log_info["worktrees"]
        self.orchestrator_tokens = self.orchestrator_cache_read_tokens = self.subagent_tokens = self.bash_rejects = 0
        self.orchestrator = _RoleAcc()
        self.subagent = _RoleAcc()
        self.read_turns: dict[str, set[str]] = {}
        self.worker_overlap_files: set[str] = set()
        self.turn_calls: dict[str, list[str | None]] = {}  # turn -> bash command (or None for other tools)
        self.turn_tokens: dict[str, int] = {}
        self.turn_acc: dict[str, _RoleAcc] = {}
        self._synth_turns = 0
        self.unattributed = 0
        self.wrapped_unreadable = 0
        self.model = self.effort = self.context_used = self.context_window = None

    def add_orchestrator(self, tok: int, cr: int | None, cost_usd: float | None = None, turn_id: str | None = None) -> None:
        if turn_id is not None:
            self.turn_tokens[turn_id] = self.turn_tokens.get(turn_id, 0) + tok
            tid = turn_id
        else:
            self._synth_turns += 1
            tid = f"__synth_{self._synth_turns}"
        self.turn_acc.setdefault(tid, _RoleAcc()).add(tok, cr, cost_usd)
        self.orchestrator.add(tok, cr, cost_usd)
        self.orchestrator_tokens += tok
        if cr is not None:
            self.orchestrator_cache_read_tokens += cr

    def add_subagent(self, tok: int, cr: int | None, cost_usd: float | None = None) -> None:
        self.subagent.add(tok, cr, cost_usd)
        self.subagent_tokens += tok

    def _is_countable_read(self, norm: str | None, in_wt: bool) -> bool:
        if not norm or Path(norm).is_absolute() or norm.startswith("~") or norm.endswith("/"):
            return False
        clean = posixpath.normpath(norm)
        if not clean or clean in (".", "..", ".git") or clean.startswith((".git/", "../")):
            return False
        if _fs_test(self.aliases[0] / clean, "dir"):
            return False
        if in_wt and any(_fs_test(wt / clean, "dir") for wt in self.worktrees):
            return False
        return True

    def _hit(self, raw: str, turn_id: str, is_read: bool, ts: float | None = None) -> None:
        norm, in_wt = _norm_path(raw, self.aliases, self.worktrees)
        if is_read and self._is_countable_read(norm, in_wt):
            self.read_turns.setdefault(norm, set()).add(turn_id)
        if norm and (in_wt or (norm in self.green_files and (ts is None or self.green_files[norm] is None or ts >= self.green_files[norm]))):
            self.worker_overlap_files.add(norm)

    def record_tool(self, name: str, inp: dict, turn_id: str, ts: float | None = None) -> None:
        tool = name.lower()
        bash_cmd = inp.get("command") or inp.get("cmd") if tool in _BASH_TOOLS else None
        if isinstance(bash_cmd, list) and all(isinstance(x, str) for x in bash_cmd):
            bash_cmd = bash_cmd[2] if len(bash_cmd) == 3 and Path(bash_cmd[0]).name in ("bash", "sh") and bash_cmd[1] in ("-c", "-lc") else shlex.join(bash_cmd)
        if isinstance(bash_cmd, str):
            segments, bad = _shell_scan(bash_cmd)
            paths = []
            if not bad and segments:
                for seg in segments:
                    if len(seg) == 2 and seg[0] in ("bash", "sh", "source", "."):
                        paths.append(seg[1])
                    elif len(seg) == 1 and seg[0].startswith("./"):
                        paths.append(seg[0])
                    else:
                        paths = []
                        break
            if paths:
                contents = []
                for path in paths:
                    try:
                        target = self.aliases[0] / path
                        if not target.is_file() or target.stat().st_size > 65536: raise OSError()
                        contents.append(target.read_text(encoding="utf-8"))
                    except (OSError, ValueError, UnicodeError):
                        self.wrapped_unreadable += 1
                bash_cmd = "\n".join(contents)
        self.turn_calls.setdefault(turn_id, []).append(bash_cmd.strip() if isinstance(bash_cmd, str) and bash_cmd.strip() else None)
        if tool in _READ_TOOLS or tool in _EDIT_TOOLS:
            for key in ("file_path", "path", "pattern"):
                if isinstance(val := inp.get(key), str) and val.strip() and not (key == "pattern" and "/" not in val and not _PATH_EXT_RE.match(val) and val not in self.green_files):
                    self._hit(val, turn_id, tool in _READ_TOOLS, ts=ts)
        elif tool in _BASH_TOOLS and isinstance(cmd := (inp.get("command") or inp.get("cmd")), str) and cmd.strip():
            if _AP_REJECT_RE.search(cmd): self.bash_rejects += 1
            try: tokens = shlex.split(cmd)
            except ValueError: tokens = cmd.split()
            if not tokens or Path(tokens[0]).name in _CLI_NAMES:
                return
            for tok in tokens[1:]:
                if not tok.startswith("-") and ("/" in tok or _PATH_EXT_RE.match(tok)):
                    norm, in_wt = _norm_path(tok, self.aliases, self.worktrees)
                    if norm and (in_wt or norm in self.green_files or _fs_test(self.aliases[0] / norm, "file")): self._hit(tok, turn_id, True, ts=ts)

    def record_blocks(self, content, turn_id: str, ts: float | None = None) -> None:
        for blk in (content if isinstance(content, list) else ()):
            if isinstance(blk, dict) and blk.get("type") == "tool_use" and isinstance(blk.get("name"), str):
                self.record_tool(blk["name"], blk.get("input") if isinstance(blk.get("input"), dict) else {}, turn_id, ts=ts)


def _cwd_match(path: Path, aliases: tuple[Path, ...]) -> bool | None:
    for _, d in _iter_jsonl(path):
        cwd = d.get("cwd") or d.get("projectPath") or (d.get("payload", {}).get("cwd") if isinstance(d.get("payload"), dict) else None)
        if isinstance(cwd, str) and cwd.strip():
            c = _safe_expanduser(cwd)
            return any(x in aliases for x in (c.resolve(), Path(os.path.abspath(c))))
    return None


def _find_session(host: str, aliases: tuple[Path, ...]) -> Path | None:
    sid = (os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("AP_SESSION_ID") or "").strip()
    if host == "claude":
        ov = os.environ.get("AP_TRANSCRIPT_DIR", "").strip()
        cfg = Path(cv).expanduser() if (cv := os.environ.get("CLAUDE_CONFIG_DIR", "").strip()) else Path.home() / ".claude"
        base = Path(ov).expanduser() if ov else next((c for r in aliases if (c := cfg / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(r))).is_dir()), None)
        if not base or not base.is_dir(): return None
        if sid and (exact := base / f"{sid}.jsonl").is_file(): return exact
        return max((p for p in base.iterdir() if p.is_file() and p.suffix == ".jsonl"), key=lambda p: p.stat().st_mtime, default=None)
    sdir = ((Path(os.environ["CODEX_HOME"]).expanduser() if os.environ.get("CODEX_HOME") else Path.home() / ".codex") / "sessions" if host == "codex" else Path.home() / ".qwen" / "sessions")
    fallback = None
    for p in sorted(sdir.rglob("*.jsonl") if sdir.is_dir() else (), key=lambda x: x.stat().st_mtime, reverse=True):
        if sid and sid not in p.name: continue
        if (m := _cwd_match(p, aliases)) is True: return p
        if m is None and fallback is None: fallback = p
    if fallback is not None or host != "qwen": return fallback
    udir = Path(os.environ.get("AP_QWEN_USAGE_DIR") or Path.home() / ".qwen" / "usage")
    return max(udir.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, default=None) if udir.is_dir() else None


def _read_claude(aliases: tuple[Path, ...], transcript: Path | None, since_ts: float | None, tracker: _Tracker) -> bool:
    if (session := transcript or _find_session("claude", aliases)) is None or not session.is_file(): return False
    main_stem = _session_stem_filter(session)
    msgs: dict[str, tuple[float | None, int, int | None, bool, float | None]] = {}
    seen_files: set[Path] = set()

    def scan(path: Path, is_sub: bool, stem: str | None = None) -> None:
        rp = path.resolve()
        if rp in seen_files:
            return
        seen_files.add(rp)
        for idx, d in _iter_jsonl(path):
            if (stem and isinstance(d.get("sessionId"), str) and d["sessionId"] != stem) or d.get("type") != "assistant" or not isinstance(msg := d.get("message"), dict): continue
            ts, side = _parse_ts(d.get("timestamp")), bool(d.get("isSidechain")) or is_sub
            mid = msg.get("id") if isinstance(msg.get("id"), str) and msg["id"] else f"{rp}-{idx}"
            if not side and (since_ts is None or ts is None or ts >= since_ts): tracker.record_blocks(msg.get("content"), mid, ts=ts)
            if isinstance(u := msg.get("usage"), dict):
                tok = sum(_int(u.get(k)) for k in _USAGE_KEYS) or _int(u.get("total_tokens"))
                cr, usd, old = _opt_int(u.get("cache_read_input_tokens")), _extract_cost_usd(d), msgs.get(mid)
                if old is None:
                    msgs[mid] = (ts, tok, cr, side, usd)
                else:
                    old_ts, old_tok, old_cr, old_side, old_usd = old
                    m_ts = ts if old_ts is None else (min(old_ts, ts) if ts is not None else old_ts)
                    m_cr = old_cr if cr is None else (cr if old_cr is None else max(old_cr, cr))
                    m_usd = old_usd if usd is None else (usd if old_usd is None else max(old_usd, usd))
                    msgs[mid] = (m_ts, max(old_tok, tok), m_cr, side or old_side, m_usd)

    scan(session, False, main_stem)
    for sdir in (session.parent / session.stem / "subagents", session.parent / "subagents"):
        for p in sorted(sdir.rglob("*.jsonl")) if sdir.is_dir() else ():
            scan(p, True, None if sdir.parent.name == session.stem else session.stem)
    for mid, (ts, tok, cr, side, usd) in msgs.items():
        if since_ts is None or ts is None or ts >= since_ts:
            if side: tracker.add_subagent(tok, cr, usd)
            else: tracker.add_orchestrator(tok, cr, usd, turn_id=mid)
    return True


def _read_codex(aliases: tuple[Path, ...], transcript: Path | None, since_ts: float | None, tracker: _Tracker) -> bool:
    if (session := transcript or _find_session("codex", aliases)) is None or not session.is_file(): return False
    max_total, max_cache, max_cost, seen_snap = 0, None, None, set()
    turns: list[tuple[int, int | None, float | None]] = []
    tid = "codex-initial"
    delta_total = 0
    _utok = lambda u: _int(u.get("total_tokens")) or (_int(u.get("input_tokens")) + _int(u.get("output_tokens")))
    _ucache = lambda u: next((v for k in ("cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens") if (v := _opt_int(u.get(k))) is not None), None)
    for idx, d in _iter_jsonl(session):
        ts = _parse_ts(d.get("timestamp"))
        if since_ts is not None and ts is not None and ts < since_ts: continue
        t, p = d.get("type"), d.get("payload")
        if t == "turn_context" and isinstance(p, dict):
            tid = f"codex-{idx}"
            tracker.model, tracker.effort = p.get("model"), p.get("effort")
            tracker.context_used = tracker.context_window = None
        side = bool(d.get("isSidechain")) or (isinstance(p, dict) and bool(p.get("isSidechain"))) or "subagent" in str(d.get("source") or "").lower()
        usd = _extract_cost_usd(d)
        if t == "event_msg" and isinstance(p, dict) and p.get("type") == "token_count" and isinstance(info := p.get("info"), dict):
            tot, last = info.get("total_token_usage"), info.get("last_token_usage")
            if not side and since_ts is None and isinstance(tot, dict):
                t_tot, t_cr = _utok(tot), _ucache(tot)
                if (t_tot, t_cr is not None, t_cr or 0) > (max_total, max_cache is not None, max_cache or 0):
                    max_total, max_cache = t_tot, t_cr
                if usd is not None:
                    max_cost = usd if max_cost is None else max(max_cost, usd)
            if not side:
                tracker.context_window = _opt_int(info.get("model_context_window"))
                if isinstance(last, dict):
                    tracker.context_used = _opt_int(last.get("input_tokens"))
            if isinstance(last, dict) and (snap := (side, json.dumps(tot, sort_keys=True)) if isinstance(tot, dict) else (side, idx)) not in seen_snap:
                seen_snap.add(snap)
                if side: tracker.add_subagent(_utok(last), _ucache(last), usd)
                else:
                    tracker.add_orchestrator(_utok(last), _ucache(last), usd, turn_id=tid)
                    delta_total += _utok(last)
        elif t == "turn.completed" and isinstance(u := d.get("usage"), dict):
            if side: tracker.add_subagent(_utok(u), _ucache(u), usd)
            else: turns.append((_utok(u), _ucache(u), usd))
        elif not side and t == "response_item" and isinstance(p, dict) and p.get("type") in ("function_call", "custom_tool_call") and isinstance(p.get("name"), str):
            raw = p.get("arguments") or p.get("input")
            try: args = json.loads(raw) if isinstance(raw, str) and p.get("type") != "custom_tool_call" else ({"command": raw} if isinstance(raw, str) and p.get("name") == "exec" else (raw if isinstance(raw, dict) else {}))
            except ValueError: args = {}
            tracker.record_tool("shell" if p["name"] == "exec" else p["name"], args, tid, ts=ts)
        elif not side and t == "item.completed" and isinstance(it := d.get("item"), dict) and it.get("type") == "command_execution" and isinstance(it.get("command"), str):
            tracker.record_tool("Bash", {"command": it["command"]}, f"codex-{idx}", ts=ts)
        elif not side and t == "assistant" and isinstance(msg := d.get("message"), dict): tracker.record_blocks(msg.get("content"), f"codex-{idx}", ts=ts)
    if max_total > 0:
        remainder = max(0, max_total - delta_total)
        if remainder:
            remainder_cache = max_cache - tracker.orchestrator_cache_read_tokens if max_cache is not None and max_cache >= tracker.orchestrator_cache_read_tokens else None
            tracker.orchestrator.add(remainder, remainder_cache, max_cost)
            if remainder_cache is not None: tracker.orchestrator_cache_read_tokens += remainder_cache
            tracker.orchestrator_tokens += remainder
            tracker.unattributed += remainder
    else:
        for tok, cr, usd in turns:
            tracker.add_orchestrator(tok, cr, usd)
    return True


def _read_qwen(aliases: tuple[Path, ...], transcript: Path | None, since_ts: float | None, tracker: _Tracker) -> bool:
    if (session := transcript or _find_session("qwen", aliases)) is None or not session.is_file(): return False
    records = list(_iter_jsonl(session))
    target_sid = (os.environ.get("AP_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID") or "").strip() or next((d["sessionId"] for _, d in reversed(records) if isinstance(d.get("sessionId"), str) and d["sessionId"]), None)
    for idx, d in records:
        if target_sid and isinstance(d.get("sessionId"), str) and d["sessionId"] != target_sid: continue
        ts = _parse_ts(d.get("timestamp") or d.get("localDate"))
        if since_ts is not None and ts is not None and ts < since_ts: continue
        side = bool(d.get("isSidechain")) or "subagent" in str(d.get("source") or "").lower()
        tok = _int(d.get("totalTokens")) or _qwen_log_total(d)
        cr = _opt_int(d.get("cachedTokens"))
        if isinstance(msg := d.get("message"), dict):
            if not side: tracker.record_blocks(msg.get("content"), f"qwen-{idx}", ts=ts)
            if isinstance(u := msg.get("usage"), dict):
                if not tok: tok = sum(_int(u.get(k)) for k in _USAGE_KEYS) or _int(u.get("total_tokens"))
                if cr is None: cr = _opt_int(u.get("cache_read_input_tokens"))
                if cr is None: cr = _opt_int(u.get("cachedTokens"))
        usd = _extract_cost_usd(d)
        if side: tracker.add_subagent(tok, cr, usd)
        else: tracker.add_orchestrator(tok, cr, usd, turn_id=f"qwen-{idx}")
    return True


READERS: dict[str, Callable[[tuple[Path, ...], Path | None, float | None, _Tracker], bool]] = {"claude": _read_claude, "codex": _read_codex, "qwen": _read_qwen}


def _detect_host(path: Path) -> str:
    low = str(path).lower()
    if ".codex" in low or ".qwen" in low: return "codex" if ".codex" in low else "qwen"
    for _, d in _iter_jsonl(path):
        if d.get("type") in ("session_meta", "turn_context", "turn.completed", "response_item", "item.completed"): return "codex"
        if "inputTokens" in d or "cachedTokens" in d or "localDate" in d: return "qwen"
        if d.get("type") in ("assistant", "user", "system"): return "claude"
    return "claude"


def _host_path(aliases: tuple[Path, ...]) -> tuple[str, Path] | None:
    """The orchestrator transcript: $AP_TRANSCRIPT, else the most recent host session."""
    if (env_tr := os.environ.get("AP_TRANSCRIPT", "").strip()) and (tr_path := Path(env_tr).expanduser()).is_file():
        return (_detect_host(tr_path), tr_path)
    if cands := [(0.0 if (h == "qwen" and "usage" in p.parts and not os.environ.get("AP_QWEN_USAGE_DIR") and _cwd_match(p, aliases) is None) else p.stat().st_mtime, h, p)
                 for h in READERS if (p := _find_session(h, aliases)) is not None and p.is_file()]:
        _, host, path = max(cands, key=lambda item: item[0])
        return (host, path)
    return None


def driver_session(repo: Path | str) -> tuple[str | None, dict]:
    """The driving session's account and its own token figures (this session only). Reads the
    transcript; called only for `ap status --driver`."""
    a, r = Path(os.path.abspath(repo)), Path(repo).resolve()
    aliases = (r,) if a == r else (r, a)
    none = {"tokens": None, "cache_read": None, "source": "unavailable", "model": None, "effort": None, "context_used": None, "context_window": None}
    if (hp := _host_path(aliases)) is None: return None, none
    tracker = _Tracker(aliases, {"green_files": {}, "worktrees": []})
    if not READERS[hp[0]](aliases, hp[1], None, tracker): return hp[0], none
    return hp[0], {"tokens": tracker.orchestrator_tokens, "cache_read": tracker.orchestrator.cache_read(), "source": "transcript", "model": tracker.model, "effort": tracker.effort, "context_used": tracker.context_used, "context_window": tracker.context_window}


_POLL_PREFIXES = ("ap wait", "ap status", "sleep")
_CLI_NAMES = ("ap", "aa")
_AA_POLL_PREFIXES = ("aa wait", "aa status")  # reported only when seen, so historical output keys are unchanged
_ACTIVITY_BUCKETS = ("shaping_repair", "dispatch", "wait_poll", "gate_verify", "other")
_CLI_REPO_FLAG = r"(?:\s+--repo(?:=(?:\"[^\"]*\"|'[^']*'|\S+)|\s+(?:\"[^\"]*\"|'[^']*'|\S+)))*"
_DISPATCH_CMD_RE = re.compile(rf"(?:^|[\s;&|(/`])(?:ap|aa){_CLI_REPO_FLAG}\s+(?:run|build)\b")
_RECORD_CMD_RE = re.compile(rf"(?:^|[\s;&|(/`])(?:ap|aa){_CLI_REPO_FLAG}\s+record\b")
_GIT_VERIFY_RE = re.compile(r"(?:^|[\s;&|(/`])git(?:\s+-C\s+\S+)*\s+(?:merge|diff)\b")
_TEST_RUNNER_RE = re.compile(r"(?:^|[\s;&|(/`])(?:pytest|unittest|ctest|cargo\s+test|go\s+test|npm\s+test)\b")


_SHELL_KEYWORDS = frozenset(("{", "}", "!", "if", "then", "else", "elif", "do", "while", "until", "time"))
_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _shell_segments_legacy(cmd: str) -> list[list[str]]:
    return _shell_scan_legacy(cmd)[0]


def _shell_scan_legacy(cmd: str) -> tuple[list[list[str]], list[str]]:
    """Simple commands of a shell line as unquoted word lists. Single pass; never executes or expands anything.

    Splits on unquoted `; & | ( ) \\n` and backtick; drops comments, redirects with their targets, heredoc bodies,
    leading `NAME=value` assignments and leading reserved words. Fails closed (returns []) on unterminated quotes
    or a trailing backslash. Wrappers (`sudo`, `env`, `bash -c`) and quoted substitutions are deliberately opaque.
    Also returns, per command, the raw unquoted separator text (operators and blanks) that preceded it."""
    n, i = len(cmd), 0
    out: list[list[str]] = []
    ops: list[str] = []
    sep: list[str] = []  # separator text since the last emitted command
    words: list[tuple[str, bool, bool]] = []  # (text, bare, is_assignment)
    buf: list[str] = []
    lit: list[str] = []  # literal prefix before the first quote/escape, to recognise NAME= assignments
    in_word = bare = redir = False
    had_redir = False
    ticks = 0  # unquoted backticks seen; an odd count is an unterminated substitution
    heredoc = None  # None, or strip-tabs flag of a `<<` whose delimiter word is next
    pending: list[tuple[str, bool]] = []  # heredoc (delimiter, strip_tabs) awaiting the next newline

    def end_word():
        nonlocal in_word, bare, redir, heredoc
        if not in_word:
            return
        text, was_bare, assign = "".join(buf), bare, bool(_ASSIGN_RE.match("".join(lit)))
        buf.clear(); lit.clear(); in_word = False; bare = True
        if redir:
            redir = False
            if heredoc is not None:
                pending.append((text, heredoc)); heredoc = None
        else:
            words.append((text, was_bare, assign))

    def end_seg():
        nonlocal redir, heredoc, had_redir
        end_word()
        redir, heredoc = False, None
        k = 0
        while k < len(words) and ((words[k][1] and words[k][0] in _SHELL_KEYWORDS) or words[k][2]):
            k += 1
        if k < len(words) or had_redir:
            out.append([w[0] for w in words[k:]] if k < len(words) else ["<redirect>"])
            ops.append("".join(sep)); sep.clear()
        elif words:
            sep.append("<dropped>")  # assignment/keyword-only command between operators
        had_redir = False
        words.clear()

    def add(text: str, quoted: bool):
        nonlocal in_word, bare
        in_word = True
        buf.append(text)
        if quoted: bare = False
        elif bare: lit.append(text)

    bare = True
    while i < n:
        c = cmd[i]
        if c == "\\":
            if i + 1 >= n: return [], []
            if cmd[i + 1] != "\n": add(cmd[i + 1], True)
            i += 2
        elif c == "'":
            j = cmd.find("'", i + 1)
            if j < 0: return [], []
            add(cmd[i + 1:j], True); i = j + 1
        elif c == '"':
            add("", True); i += 1
            while True:
                if i >= n: return [], []
                d = cmd[i]
                if d == '"':
                    i += 1; break
                if d == "\\" and i + 1 < n and cmd[i + 1] in '"\\$`\n':
                    if cmd[i + 1] != "\n": buf.append(cmd[i + 1])
                    i += 2
                else:
                    buf.append(d); i += 1
        elif c in " \t\r":
            end_word(); i += 1
            if sep and not words: sep.append(" ")
        elif c == "\n":
            end_seg(); sep.append(c); i += 1
            while pending:  # skip heredoc bodies up to their delimiter line
                delim, strip = pending.pop(0)
                while i < n:
                    j = cmd.find("\n", i)
                    j = n if j < 0 else j
                    line, i = cmd[i:j], j + 1
                    if (line.lstrip("\t") if strip else line) == delim: break
        elif c == "#" and not in_word:
            while i < n and cmd[i] != "\n": i += 1
        elif c in ";()`|" or (c == "&" and cmd[i + 1:i + 2] != ">"):
            ticks += c == "`"
            end_seg(); sep.append(c); i += 1
        elif c in "<>&":
            if in_word and bare and "".join(buf).isdigit():
                buf.clear(); lit.clear(); in_word = False  # fd number of `2>file`
            else:
                end_word()
            j = i
            while j < n and cmd[j] in "<>&" and (cmd[j] != "&" or j == i or cmd[j - 1] in "<>"):
                j += 1
            op = cmd[i:j]
            if j < n and cmd[j] in "&|" and op[-1] in "<>" and op != "&>": j += 1  # `>&`, `<&`, `>|`
            if op == "<<": heredoc = cmd[j:j + 1] == "-"
            if heredoc is not None and cmd[j:j + 1] == "-": j += 1
            had_redir = True
            redir, i = True, j
        else:
            add(c, False); i += 1
    end_seg()
    return ([], []) if ticks % 2 else (out, ops)


def _shell_scan(cmd: str, depth: int = 0) -> tuple[list[list[str]], bool]:
    segments, _, bad = _shell_scan_ops(cmd, depth)
    return segments, bad


_SUBST_BOUNDARY = "<subst>"  # separator before the first command of a substitution/heredoc: never an operator


def _shell_scan_ops(cmd: str, depth: int = 0) -> tuple[list[list[str]], list[str], bool]:
    """Extract bounded command substitutions before scanning the surrounding shell. Returns commands, the separator
    text preceding each command, and whether the line was unresolved (fail closed)."""
    if depth > 3 or len(cmd) > 4096:
        return [], [], True
    extra, extra_ops = [], []
    result = []
    i = 0
    quote = None
    parens = 0
    pending = []
    while i < len(cmd):
        c = cmd[i]
        if c == "\\" and quote != "'":
            if i + 1 == len(cmd): return [], [], True
            if cmd.startswith("\\$(", i) and quote is None: return [], [], True
            result.append(cmd[i:i + 2]); i += 2; continue
        if quote == "'":
            result.append(c)
            if c == "'": quote = None
            i += 1; continue
        if c == "'" and quote is None:
            quote = c; result.append(c); i += 1; continue
        if c == '"':
            quote = None if quote == '"' else '"'
            result.append(c); i += 1; continue
        if c == '#' and quote is None and (i == 0 or cmd[i-1].isspace()):
            j = cmd.find("\n", i)
            if j < 0: result.append(cmd[i:]); break
            result.append(cmd[i:j]); i = j; continue
        if quote is None and cmd.startswith('<<', i) and not cmd.startswith('<<<', i):
            m = re.match(r"<<(-?)(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*))", cmd[i:])
            if m:
                pending.append((m.group(2) or m.group(3) or m.group(4), bool(m.group(1)), bool(m.group(2) or m.group(3))))
                result.append(m.group(0)); i += len(m.group(0)); continue
        if c == "\n" and quote is None and pending:
            result.append(c); i += 1
            for delimiter, strip, quoted in pending:
                body = []
                found = False
                while i < len(cmd):
                    j = cmd.find("\n", i)
                    if j < 0: j = len(cmd)
                    line = cmd[i:j]; i = min(j + 1, len(cmd))
                    if (line.lstrip("\t") if strip else line) == delimiter:
                        found = True; break
                    body.append(line)
                if not found: return [], [], True
                if not quoted:
                    # Heredoc text is expansion context, not a shell command.
                    nested, nested_ops, bad = _extract_heredoc_subs("\n".join(body), depth)
                    if bad: return [], [], True
                    extra.extend(nested); extra_ops.extend(nested_ops)
                result.append(delimiter + "\n")
            pending.clear(); continue
        if cmd.startswith('$((', i): return [], [], True
        if cmd.startswith('$(', i) or c == '`':
            is_tick = c == '`'; start = i + (1 if is_tick else 2)
            j = start; level = 1; inner_quote = None; quote_stack = []
            while j < len(cmd):
                d = cmd[j]
                if d == "\\" and inner_quote != "'": j += 2; continue
                if d == "'" and inner_quote != '"': inner_quote = None if inner_quote else "'"; j += 1; continue
                if d == '"' and inner_quote != "'": inner_quote = None if inner_quote else '"'; j += 1; continue
                if is_tick:
                    if d == '`' and inner_quote is None: break
                elif inner_quote != "'":
                    if cmd.startswith('$(', j):
                        quote_stack.append(inner_quote); inner_quote = None; level += 1; j += 2; continue
                    if d == ')' and inner_quote is None:
                        level -= 1
                        if not level: break
                        inner_quote = quote_stack.pop()
                j += 1
            if j >= len(cmd): return [], [], True
            nested, nested_ops, bad = _shell_scan_ops(cmd[start:j], depth + 1)
            if bad: return [], [], True
            extra.extend(nested); extra_ops.extend([_SUBST_BOUNDARY, *nested_ops[1:]][:len(nested)]); result.append('x'); i = j + 1; continue
        if quote is None and c in '()':
            parens += 1 if c == '(' else -1
            if parens < 0: return [], [], True
        result.append(c); i += 1
    if quote or parens or pending: return [], [], True
    base, base_ops = _shell_scan_legacy(''.join(result))
    if any(seg and seg[0].startswith('$') for seg in base): return [], [], True
    # A redirection without a command still performs shell activity.
    if not base and not extra and re.search(r'(^|[;&|])\s*\d*[<>]', ''.join(result)):
        base, base_ops = [['<redirect>']], [""]
    return base + extra, base_ops + extra_ops, False


def _extract_heredoc_subs(body: str, depth: int):
    # Double-quote the body so only expansions, not its text, become commands.
    escaped = body.replace('"', '\\"')
    segments, ops, bad = _shell_scan_ops('echo "' + escaped + '"', depth)
    return segments[1:], [_SUBST_BOUNDARY, *ops[2:]][:len(segments) - 1], bad


def _shell_segments(cmd: str) -> list[list[str]]:
    segments, unresolved = _shell_scan(cmd)
    return [] if unresolved else segments


def _command_matches(cmd: str, pattern: re.Pattern) -> bool:
    segments, unresolved = _shell_scan(cmd)
    if unresolved: return False
    for seg in segments:
        if seg:
            normalized = [Path(seg[0]).name, *seg[1:]]
            if pattern is _TEST_RUNNER_RE and re.fullmatch(r'python(?:[0-9]+(?:\.[0-9]+)*)?', normalized[0]) and len(normalized) > 2 and normalized[1] == '-m':
                normalized = normalized[2:]
            if pattern.match(' '.join(normalized)): return True
    return False


_CONTROL_OPS = (("seq", re.compile(r";[ \n]*|\n[ \n]*")), ("and", re.compile(r"&&[ \n]*")), ("or", re.compile(r"\|\|[ \n]*")),
                ("pipe_all", re.compile(r"\|&[ \n]*")), ("pipe", re.compile(r"\|[ \n]*")), ("bg", re.compile(r"&[ \n]*")))


def _control_op(sep: str) -> str | None:
    """Kind of a single control operator (optionally followed by blank lines); None for anything else, e.g. a
    syntax error (`&& &&`, `;;`), grouping/substitution boundaries or dropped assignment-only commands."""
    return next((kind for kind, rx in _CONTROL_OPS if rx.fullmatch(sep)), None)


def _ops_compatible(gate_op: str | None, line_op: str | None) -> bool:
    # A `;`/newline gate step also runs under the stricter `&&`; every other operator must match exactly.
    return gate_op is not None and (line_op == gate_op or (gate_op == "seq" and line_op == "and"))


def _runs_gate(cmd: str, gate_norm: str) -> bool:
    """True when the shell line runs the configured gate: the gate's own simple commands (scanned the same way, so
    assignments and redirects in the gate are handled) appear contiguously among the line's resolved commands,
    joined by the same control operators as in the gate (`&&` never matches `||`, `;`, `|` or `&`). Quoted text and
    echo arguments never match; unresolved input on either side fails closed."""
    gate_segs, gate_ops, bad = _shell_scan_ops(gate_norm)
    if bad or not gate_segs or any(not g or g[0].startswith("<redirect") for g in gate_segs):
        return False
    segs, ops, bad = _shell_scan_ops(cmd)
    if bad:
        return False
    n = len(gate_segs)
    joins = [_control_op(op) for op in gate_ops[1:]]
    return any(segs[i:i + n] == gate_segs
               and all(_ops_compatible(g, _control_op(op)) for g, op in zip(joins, ops[i + 1:i + n]))
               for i in range(len(segs) - n + 1))


def _is_gate_verify_cmd(cmd: str | None, gate_norm: str | None) -> bool:
    if not cmd:
        return False
    if gate_norm is not None and _runs_gate(cmd, gate_norm):
        return True
    return any(_command_matches(cmd, pattern) for pattern in (_RECORD_CMD_RE, _GIT_VERIFY_RE, _TEST_RUNNER_RE))


def _classify_turn(calls: list[str | None], gate_norm: str | None) -> str:
    if not calls:
        return "other"
    if all(_poll_kind(c) for c in calls):
        return "wait_poll"
    if any(c is not None and _command_matches(c, _DISPATCH_CMD_RE) for c in calls):
        return "dispatch"
    if any(_is_gate_verify_cmd(c, gate_norm) for c in calls):
        return "gate_verify"
    return "shaping_repair"


def _orchestrator_activities(tracker: _Tracker, gate: str | None, landings: int) -> dict[str, dict]:
    gate_norm = gate.strip() if gate and gate.strip() else None  # keep inner whitespace/newlines: the gate is scanned as shell
    accs = {k: _RoleAcc() for k in _ACTIVITY_BUCKETS}
    turns = {k: 0 for k in _ACTIVITY_BUCKETS}
    for tid in set(tracker.turn_calls) | set(tracker.turn_acc):
        bucket = _classify_turn(tracker.turn_calls.get(tid, []), gate_norm)
        turns[bucket] += 1
        if (tacc := tracker.turn_acc.get(tid)) is not None and tacc.total > 0:
            accs[bucket].add(tacc.total, tacc.cache_read())
    accs["unattributed"] = _RoleAcc()
    if tracker.unattributed: accs["unattributed"].add(tracker.unattributed, None)
    turns["unattributed"] = 0
    return {
        k: {
            "turns": turns[k],
            "total": accs[k].total,
            "cache_read": accs[k].cache_read(),
            "remaining": accs[k].remaining(),
            "per_landed_builder": round(accs[k].total / landings, 2) if landings > 0 else None,
        }
        for k in (*_ACTIVITY_BUCKETS, "unattributed")
    }


def _poll_head(toks: list[str]) -> str | None:
    if toks and Path(toks[0]).name in _CLI_NAMES: toks = [Path(toks[0]).name, *toks[1:]]
    head = " ".join(toks[:2]) if toks[:1] in (["ap"], ["aa"]) else (toks[0] if toks else "")
    return head if head in _POLL_PREFIXES + _AA_POLL_PREFIXES else None


def _poll_kind(cmd: str | None) -> str | None:
    """Poll kind of the first simple command, only when every command in the shell line is a poll/wait."""
    if not cmd: return None
    segs = _shell_segments(cmd)
    if not segs: return None  # empty or unparseable: fail closed
    kinds = [_poll_head(s) for s in segs]
    return kinds[0] if all(kinds) else None


def _withheld_paths(repo: Path, patterns: list[str], paths: set[str]) -> set[str]:
    """Paths matching never_send. Fails closed: if matching cannot run, every path is withheld."""
    if not patterns or not paths: return set()
    from .worktree import _never_send_matches
    try:
        out = _never_send_matches(patterns, b"".join(os.fsencode(p) + b"\0" for p in sorted(paths)))
    except Exception:
        return set(paths)
    return {os.fsdecode(x) for x in out.split(b"\0") if x}


def _overhead(tracker: _Tracker, repo: Path, gate: str | None, patterns: list[str]) -> dict:
    """Separate repeated reads, worker-overlap reads, polling turns and gate-watch turns. Counts only."""
    repeats = {p: len(t) for p, t in tracker.read_turns.items() if len(t) > 1}
    hidden = _withheld_paths(repo, patterns, set(repeats) | tracker.worker_overlap_files)
    shown = sorted(((p, n) for p, n in repeats.items() if p not in hidden), key=lambda x: (-x[1], x[0]))
    ov = sorted(p for p in tracker.worker_overlap_files if p not in hidden)
    gate_norm = " ".join(gate.split()) if gate and gate.strip() else None
    poll_cmds = {k: 0 for k in _POLL_PREFIXES}
    poll_turns = gate_turns = mixed = 0
    gate_tokens: int | None = 0
    for tid, calls in tracker.turn_calls.items():
        is_gate = [gate_norm is not None and c is not None and " ".join(c.split()) == gate_norm for c in calls]
        if gate_norm is not None and all(is_gate):
            gate_turns += 1
            if gate_tokens is not None and tid in tracker.turn_tokens: gate_tokens += tracker.turn_tokens[tid]
            else: gate_tokens = None
        elif any(is_gate): mixed += 1
        elif calls and all(k := [_poll_kind(c) for c in calls]):
            poll_turns += 1
            for kind in k: poll_cmds[kind] = poll_cmds.get(kind, 0) + 1
    return {
        "repeat_reads": [{"path": p, "reads": n} for p, n in shown[:20]],
        "repeat_reads_withheld": sum(1 for p in repeats if p in hidden),
        "repeat_read_count": sum(n - 1 for n in repeats.values()),
        "worker_overlap": {"files": len(tracker.worker_overlap_files), "paths": ov[:20],
                           "withheld": sum(1 for p in tracker.worker_overlap_files if p in hidden)},
        "polling": {"turns": poll_turns, "commands": poll_cmds},
        "gate_watch": {"turns": gate_turns, "tokens": gate_tokens if gate_turns else None, "mixed_turns": mixed},
    }


def summarize(repo: Path | str, since: str | float | int | None = None) -> dict:
    """Summarize orchestrator + sidechain token spend, landings, and double-spend warnings."""
    return summarize_detail(repo, since)[0]


def summarize_detail(repo: Path | str, since: str | float | int | None = None, cfg=None) -> tuple[dict, dict]:
    """`summarize`, plus disjoint per-role token/cache/remaining/measured-USD breakdowns,
    per-landed-builder ratios, legacy ratio metadata, and window labeling for `ap stats`."""
    a, r = Path(os.path.abspath(repo)), Path(repo).resolve()
    aliases, since_ts = ((r,) if a == r else (r, a)), (_parse_ts(since) if since is not None else None)
    host_path = _host_path(aliases)
    log_since = since_ts if since_ts is not None else (_session_start_ts(host_path[1]) if host_path else None)
    log_info = _read_runs_log(aliases, log_since)
    tracker = _Tracker(aliases, log_info)
    if host_path is not None:
        READERS[host_path[0]](aliases, host_path[1], since_ts, tracker)
    def _sample(items: list[str]) -> str:
        return ", ".join(items) if len(items) <= 5 else f"{', '.join(items[:5])}, +{len(items) - 5} more"
    repeated_files = sorted(
        (p for p, t in tracker.read_turns.items() if len(t) > 1),
        key=lambda p: (-len(tracker.read_turns[p]), p),
    )
    repeated = sum(len(tracker.read_turns[p]) - 1 for p in repeated_files)
    double_read_count, rework_loops, landings = len(tracker.worker_overlap_files) + repeated, max(log_info["rework_loops"], tracker.bash_rejects), log_info["landings"]
    warnings: list[str] = []
    if n_w := len(tracker.worker_overlap_files):
        warnings.append(f"Orchestrator re-read {n_w} file{'s' if n_w != 1 else ''} already covered by green worker diff ({_sample(sorted(tracker.worker_overlap_files))})")
    if repeated > 0:
        rep_items = [f"{p} ({len(tracker.read_turns[p])}x)" for p in repeated_files]
        warnings.append(f"Orchestrator re-read files across turns ({repeated} repeated reads: {_sample(rep_items)})")
    if rework_loops >= 2: warnings.append(f"High rework loop count: {rework_loops}")
    legacy_tpl = round((tracker.orchestrator_tokens + tracker.subagent_tokens) / landings, 2) if landings > 0 else None
    summary = {"orchestrator_tokens": tracker.orchestrator_tokens,
               "orchestrator_cache_read_tokens": tracker.orchestrator_cache_read_tokens,
               "worker_tokens": log_info["worker_tokens"],
               "subagent_tokens": tracker.subagent_tokens,
               "tokens_per_landing": legacy_tpl,
               "double_read_count": double_read_count, "rework_loops": rework_loops, "warnings": warnings}
    role_accs = (tracker.orchestrator, tracker.subagent, log_info["builder_acc"], log_info["review_acc"])
    roles = {
        "orchestrator": tracker.orchestrator.to_dict(landings),
        "subagent": tracker.subagent.to_dict(landings),
        "builder": log_info["builder_acc"].to_dict(landings),
        "review": log_info["review_acc"].to_dict(landings),
    }
    totals = _combine_roles(role_accs, landings)
    scope = "since" if since_ts is not None else ("session" if host_path else "all")
    if cfg is None:
        try:
            from .config import load_config
            cfg = load_config(r, allow_missing=True)
        except Exception:
            cfg = None
    gate_cmd = getattr(cfg, "gate_land", None)
    over = _overhead(tracker, r, gate_cmd, list(getattr(cfg, "never_send", None) or []))
    detail = {
        **over,
        "orchestrator_activities": _orchestrator_activities(tracker, gate_cmd, landings),
        "wrapped_unreadable": tracker.wrapped_unreadable,
        "double_read_count_label": "repeat_read_count + worker_overlap.files",
        "scope": scope,
        "start_ts": log_since,
        "worker_cache_read_tokens": log_info["worker_cache_read_tokens"],
        "landed_builders": landings,
        "roles": roles,
        "totals": totals,
        "legacy_tokens_per_landing": {
            "value": legacy_tpl,
            "label": "legacy (orchestrator + subagent) / landed_builders",
            "roles": ["orchestrator", "subagent"],
            "includes_cache_read": True,
            "unit": "tokens",
        },
        "units": {
            "token_volume": "tokens (includes cache_read; not dollars)",
            "measured_cost": "USD (explicitly recorded cost_usd only; null when unmeasured)",
        },
    }
    return summary, detail
