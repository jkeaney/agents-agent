"""Run one provider CLI in an isolated process group under a watchdog."""
from __future__ import annotations

import ctypes, dataclasses, json, os, posixpath, re, shlex, signal, socket, stat, struct, subprocess, sys, threading, time, traceback
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

from . import procs, worktree
from .config import CLASS_DEADLINES, DEFAULT_TOKEN_CEILINGS, load_config
from .executors import (_Acc, _RAW_LIMIT, _profile_model, build_env, check_argv_prompt_size, classify,
                        default_effort_for, open_prompt_stdin, parse_line, parse_stream, profile_config_dir,
                        profile_env, profile_key_missing, profile_signals, run_subprocess, spec_for,
                        stream_error_signal)
from .quota import QuotaBook, append_own, parse_reset, window_from_text
from .scoring.tokens import CEILING_BASIS, UNMEASURED, ceiling_tokens, normalise_usage, qwen_log_requests, qwen_log_stream_usage
from .scoring.usage import overlap_count, window_share, window_snapshot
from .selection.catalogue import load_catalogue
from .state import (HEARTBEAT_FIELDS, LIVENESS_STATES, SUPERVISOR_FIELDS, ResourceSlots, RunRecord, append_log,
                    env_float as _env_float, is_foreign, list_runs,
                    load_run, patch_run, pid_alive,
                    pid_fingerprint, run_event, runs_dir as _runs_dir, save_run_preserving_outcome,
                    settle_attempt, state_dir, supervisor_alive)

RESULT_GRACE_S, POLL_S, HANDSHAKE_S, HEARTBEAT_S, STDERR_TAIL, STDOUT_BYTES = 5.0, 0.2, 10.0, 5.0, 64 * 1024, 8 * 1024 * 1024
MAX_LINE_BYTES, READ_CHUNK_BYTES = 1024 * 1024, 64 * 1024
RUN_MARKER_ENV = "AP_RUN_ID"  # exported to the worker, inherited by its children
RUN_EVENTS_ENV, RUN_EVENTS_FILE = "AP_RUN_EVENTS", "events.jsonl"
RUN_STATUS_ENV, RUN_STATUS_FILE = "AP_RUN_STATUS", "status.json"  # supervisor-owned limits view, rewritten atomically
EVENTS_MAX_COUNT, EVENTS_MAX_BYTES = 50, 64 * 1024
EVENT_SUMMARY_MAX_CHARS, EVENT_MAX_PATHS = 200, 20
EVENT_CATEGORIES = frozenset({"blocker", "scope", "note", "silence", "evidence"})
EVENT_COMMAND_MAX_CHARS = 500
EVENT_REQUIRED_KEYS = frozenset({"category", "summary", "blocking"})
EVENT_ALLOWED_KEYS = frozenset({"category", "summary", "blocking", "paths", "seconds", "command"})
SILENCE_MAX_SECONDS = 86400  # one `silence` event per run moves only the no-usage runaway horizon
_LINE_BREAKS = frozenset("\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
_has_control = lambda text: any(ord(ch) < 0x20 or 0x7f <= ord(ch) <= 0x9f for ch in text)
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_CHILDREN: dict[int, subprocess.Popen] = {}
_TERM_SIGNALS = (signal.SIGTERM, signal.SIGINT)
SYSTEM_CLOCK = SimpleNamespace(now=time.time, sleep=time.sleep)


# This group leader is the stop target from queue entry through provider exit.
# The private control socket carries duplicate flock descriptors and a final launch
# grant. EOF before the grant means the supervisor died during preparation.
def _resource_worker(control_fd, argv):
    with socket.socket(fileno=control_fd) as control:
        leases = []
        try:
            while True:
                command, fds, _, _ = socket.recv_fds(control, 1, 1)
                leases.extend(fds)
                if command == b"G":
                    break
                if command != b"L" or len(fds) != 1:
                    return 1
            control.sendall(b"P")  # launch is being attempted
            worker = subprocess.Popen(argv)
            # If the supervisor died during spawn, keep the leases until exit.
            with suppress(BrokenPipeError, ConnectionResetError):
                control.sendall(struct.pack("!I", worker.pid))
            code = worker.wait()
        finally:
            for fd in leases:
                os.close(fd)
    if code < 0:
        if -code not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return code


def spawn(repo, rec: RunRecord) -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(PLUGIN_ROOT), env.get("PYTHONPATH"))))
    with open(_runs_dir(repo) / f"{rec.run_id}.log", "ab") as fh:
        proc = subprocess.Popen([sys.executable, "-P", "-m", "agent_pipeline.supervisor", str(repo), rec.run_id],
                                stdin=subprocess.DEVNULL, stdout=fh, stderr=fh, env=env, start_new_session=True, cwd=str(repo))
    rec.supervisor_pid = proc.pid
    _CHILDREN[proc.pid] = proc
    # Fingerprint the child at once and persist both together: a supervisor that dies before
    # its handshake is identified only by what this write recorded, and a pid without a
    # fingerprint cannot be told apart from an unrelated process that later reuses it.
    # The host goes in the same write: a pid without its host reads as local on every machine.
    rec.supervisor_fingerprint, rec.host = pid_fingerprint(proc.pid), socket.gethostname()
    patch_run(repo, rec, ("supervisor_pid", "supervisor_fingerprint", "host"))


def _reap(pid: int | None) -> None:
    if (proc := _CHILDREN.get(pid)) is not None and proc.poll() is not None: _CHILDREN.pop(pid, None)


def _kill_group(proc: subprocess.Popen | None, pgid: int | None) -> None:
    procs.kill_group(pgid, proc)
    if proc is not None: proc.wait()


def _launch_fingerprint(proc: subprocess.Popen, argv) -> dict | None:
    """The new group leader's fingerprint, retried briefly while `ps` cannot see it yet."""
    fp = group_fingerprint(proc.pid, argv)
    for _ in range(19):
        if fp is not None or proc.poll() is not None: break
        time.sleep(0.05); fp = group_fingerprint(proc.pid, argv)
    return fp


def _group_has_members(pgid: int | None) -> bool:
    if not pgid or pgid <= 1 or pgid == os.getpgrp(): return False
    with suppress(ProcessLookupError, PermissionError): os.killpg(pgid, 0); return True
    return False


def _darwin_fingerprint(pgid, argv):
    info = ctypes.create_string_buffer(136)
    inspect = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
    inspect.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    if inspect(pgid, 3, 0, info, len(info)) != len(info) or struct.unpack_from("<I", info, 100)[0] != pgid: return None
    sec, usec = struct.unpack_from("<QQ", info, 120)
    cmd = info.raw[48:64].split(b"\0", 1)[0].decode(errors="replace")
    return {"lstart": sec, "state": "Z" if struct.unpack_from("<I", info, 4)[0] == 5 else "",
            "start_us": [sec, usec], "command": cmd, "argv0": argv[0] if argv else None}


def _start_id(pgid, epoch):
    with suppress(OSError, ValueError, IndexError):
        if sys.platform == "darwin":
            live = _darwin_fingerprint(pgid, None)
            return live["start_us"] if live and abs(live["lstart"] - epoch) <= 2 else None
        if sys.platform.startswith("linux"):
            return [int(Path(f"/proc/{pgid}/stat").read_text().rsplit(")", 1)[1].split()[19])]


def group_fingerprint(pgid, argv=None):
    if not pgid or pgid <= 1 or pgid == os.getpgrp(): return None
    try:
        res = run_subprocess(["/bin/ps", "-p", str(pgid), "-ww", "-o", "pgid=,stat=,lstart=,args="],
                             env={"LC_ALL": "C", "TZ": "UTC"}, timeout=2)
        if res.returncode != 0 or int((fields := res.stdout.split(None, 7))[0]) != pgid: return None
        started = datetime.strptime(" ".join(fields[2:7]), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    except PermissionError:
        with suppress(OSError): return _darwin_fingerprint(pgid, argv) if sys.platform == "darwin" else None
        return None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError): return None
    epoch = int(started.timestamp())
    return {"lstart": epoch, "state": fields[1], "start_us": _start_id(pgid, epoch),
            "command": fields[7].strip() if len(fields) > 7 else "", "argv0": argv[0] if argv else None}


def verify_group_owner(pgid, fingerprint):
    if not isinstance(fingerprint, dict) or fingerprint.get("lstart") is None: return False, "no launch fingerprint recorded"
    if (live := group_fingerprint(pgid)) is None: return False, f"group leader pid {pgid} is gone or unverifiable"
    if live["lstart"] != fingerprint["lstart"]: return False, "leader start time mismatch"
    start_id = fingerprint.get("start_us")
    if live["state"].startswith("Z") and (start_id is None or live["start_us"] is None): return True, "matched"
    if start_id is not None: return (True, "matched") if live["start_us"] == start_id else (False, "leader sub-second start time mismatch")
    cmd, argv0 = live["command"], fingerprint.get("argv0")
    if cmd and (cmd == fingerprint.get("command") or (argv0 and argv0 in cmd)): return True, "matched"
    tokens = cmd.split()
    with suppress(ValueError): tokens = shlex.split(cmd)
    return (True, "matched") if argv0 and Path(argv0).name in (Path(t).name for t in tokens) else (False, "leader command mismatch")


def _settle(repo, rec, event, **extra):
    try:
        append_log(repo, run_event(rec, event, exit_code=rec.exit_code, session_id=rec.session_id, usage=rec.usage, **extra))
        settle_attempt(repo, rec)
    finally: patch_run(repo, rec, SUPERVISOR_FIELDS)


def _read_tail(path: Path) -> str:
    with suppress(OSError), path.open("rb") as fh:
        fh.seek(max(0, os.fstat(fh.fileno()).st_size - STDERR_TAIL))
        return fh.read().decode("utf-8", "replace")
    return ""


def capped_lines(binary, limit: int = MAX_LINE_BYTES):
    """Yield one `(text, dropped_bytes)` per physical line of a *byte* stream, ending a line on
    LF, CRLF or a bare CR exactly as a text reader does, and holding at most `limit` bytes of
    one line so a newline-less worker cannot grow the buffer without bound. A line whose data
    exceeds the cap yields `(None, total_bytes)`: it is counted, never decoded and never
    parsed, because a truncated prefix can parse as a whole event. The rest of it is drained,
    so line boundaries hold and the next line parses normally. An unterminated final line of
    exactly the cap is a whole line and is yielded as one. A terminated line's own LF, CRLF or
    bare CR is normalised to a single trailing LF, so a bare-CR-terminated line parses the same
    as any other."""
    read, chunk_size = getattr(binary, "read1", None) or binary.read, min(limit, READ_CHUNK_BYTES)
    cur, over, buf, eof = bytearray(), 0, bytearray(), False
    while not eof:
        if chunk := read(chunk_size): buf += chunk
        else: eof = True
        # a trailing CR may be the first half of a CRLF: hold it for one more read
        hold = 1 if not eof and buf.endswith(b"\r") else 0
        body, buf = bytes(buf[:len(buf) - hold]), buf[len(buf) - hold:]
        for part in body.splitlines(keepends=True):
            ends = part.endswith((b"\n", b"\r"))
            term = 2 if part.endswith(b"\r\n") else (1 if ends else 0)
            content, data = part[:len(part) - term], len(part) - term
            if over or len(cur) + data > limit:
                over = (over or len(cur)) + data; cur.clear()
                if ends: yield None, over; over = 0
            else:
                cur += content
                if ends: yield bytes(cur).decode("utf-8", "replace") + "\n", 0; cur.clear()
    if over or cur: yield (None, over + len(cur)) if over else (bytes(cur).decode("utf-8", "replace"), 0)


class _NoRecord(Exception): pass
def _on_signal(signum, frame): raise SystemExit(128 + signum)


class _LineBuffer:
    def __init__(self, executor, signals=None):
        self.acc, self.document, self.document_at, self.rate, self.lock = _Acc(executor), bytearray(), 0, [], threading.Lock()
        self.last_event_ts, self.events_seen, self.tool_calls, self.signals, self.abort_reason = 0.0, 0, 0, signals, None
        self.truncated = 0

    def note_truncated(self, dropped: int) -> None:
        """Record an oversized line that was dropped instead of parsed."""
        with self.lock:
            self.truncated += 1
            self.last_event_ts = time.time()
            if self.truncated == 1:
                self.acc.raw.append(f"[ap] dropped an output line of {dropped} bytes (cap {MAX_LINE_BYTES})")
                self.acc.raw[:] = ["\n".join(self.acc.raw)[-_RAW_LIMIT:]]

    def append(self, line):
        with self.lock:
            self.events_seen += 1
            self.last_event_ts = time.time()
            if '"tool_use"' in line or '"tool_call"' in line or '"function_call"' in line or '"command_execution"' in line:
                self.tool_calls += 1
            had = (self.acc.cx_done and not self.acc.cx_open) if self.acc.executor == "codex" else self.acc.result is not None
            self.acc.feed(line)
            if self.acc.raw: self.acc.raw[:] = ["\n".join(self.acc.raw)[-_RAW_LIMIT:]]
            if self.acc.executor == "agy":
                chunk = line.encode("utf-8")[-STDOUT_BYTES:]; before = min(len(chunk), STDOUT_BYTES - self.document_at)
                self.document[self.document_at:self.document_at + before] = chunk[:before]
                self.document[:len(chunk) - before] = chunk[before:]
                self.document_at = (self.document_at + len(chunk)) % STDOUT_BYTES
            ev = parse_line(self.acc.executor, line) if '"rate_limit_event"' in line and len(line) <= STDERR_TAIL else None
            if ev and ev.data.get("type") == "rate_limit_event": self.rate = [*self.rate[:1], line]
            if self.abort_reason is None and ('"api_error"' in line or '"api_retry"' in line or '"error"' in line) and len(line) <= STDERR_TAIL:
                self.abort_reason = stream_error_signal(self.acc.executor, line, self.signals)
            has = (self.acc.cx_done and not self.acc.cx_open) if self.acc.executor == "codex" else self.acc.result is not None
            return not had and has

    def finish(self):
        with self.lock:
            parsed = self.acc.parsed()
            if self.acc.executor == "agy" and not parsed.result_seen:
                tail = (self.document[self.document_at:] + self.document[:self.document_at]).decode("utf-8", "replace")
                joined = parse_stream("agy", tail.splitlines(keepends=True))
                _, bnd, last = tail.rpartition("\n{")
                if not joined.result_seen and bnd: joined = parse_stream("agy", ("{" + last).splitlines(keepends=True))
                parsed = joined if joined.result_seen else parsed
            return parsed, self.rate

    def current_usage(self):
        with self.lock: return self.acc.parsed().usage
    def showing_progress(self):
        with self.lock: return self.acc.assistants > 0
    def progress(self):
        with self.lock: return self.last_event_ts, self.events_seen, self.tool_calls, self.acc.parsed().usage


def executor_env(spec, cfg, run_id, config_root, model=None, *, worktree_path: Path | str | None = None):
    env, removed = build_env(spec, dict(os.environ), cfg)
    if path := os.pathsep.join(p for p in env.pop("PYTHONPATH", "").split(os.pathsep) if p and p != str(PLUGIN_ROOT)):
        env["PYTHONPATH"] = path
    env.pop(RUN_EVENTS_ENV, None); env.pop(RUN_STATUS_ENV, None)
    extra = {RUN_MARKER_ENV: run_id}
    if worktree_path:
        extra[RUN_EVENTS_ENV] = os.path.abspath(Path(worktree_path) / worktree.RUN_META_DIR / RUN_EVENTS_FILE)
        extra[RUN_STATUS_ENV] = os.path.abspath(Path(worktree_path) / worktree.RUN_META_DIR / RUN_STATUS_FILE)
    env = {k: v for k, v in ({**env, **extra} | spec.env(cfg)).items() if v is not None}
    if spec.profile is None: return env, removed
    if profile_key_missing(spec.profile, env): return None, removed
    cfg_dir = profile_config_dir(config_root, spec.profile); cfg_dir.mkdir(parents=True, exist_ok=True)
    env.update(profile_env(spec.profile, env, cfg_dir, model=model))
    return {k: v for k, v in env.items() if v is not None}, removed


def collapse_events(events: list[dict]) -> list[dict]:
    out: list[dict] = []
    for ev in events:
        if not out or out[-1] != ev:
            out.append(ev)
    return out


def _parse_event_line(raw_line: bytes) -> tuple[dict, list[tuple[str, str]]] | str:
    try:
        obj = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "bad_json"
    if not isinstance(obj, dict):
        return "not_object"
    keys = set(obj)
    if not EVENT_REQUIRED_KEYS.issubset(keys):
        return "missing_key"
    if not keys.issubset(EVENT_ALLOWED_KEYS):
        return "unknown_key"
    cat, summary, blocking = obj["category"], obj["summary"], obj["blocking"]
    if not isinstance(cat, str) or cat not in EVENT_CATEGORIES:
        return "bad_category"
    if not isinstance(summary, str) or not summary.strip():
        return "summary_empty"
    if len(summary) > EVENT_SUMMARY_MAX_CHARS:
        return "summary_too_long"
    if _has_control(summary) or any(ch in _LINE_BREAKS for ch in summary):
        return "summary_multiline"
    if not isinstance(blocking, bool):
        return "blocking_not_bool"
    ev: dict = {"category": cat, "summary": summary, "blocking": blocking}
    if cat == "silence" or "seconds" in obj:
        seconds = obj.get("seconds")
        if cat != "silence" or blocking or type(seconds) is not int or not 1 <= seconds <= SILENCE_MAX_SECONDS:
            return "seconds_invalid"
        ev["seconds"] = seconds
    if cat == "evidence" or "command" in obj:
        command = obj.get("command")
        if cat != "evidence" or blocking:
            return "command_not_evidence"
        if not isinstance(command, str) or not command.strip():
            return "command_missing"
        if len(command) > EVENT_COMMAND_MAX_CHARS:
            return "command_too_long"
        if _has_control(command) or any(ch in _LINE_BREAKS for ch in command):
            return "command_multiline"
        ev["command"] = command
    checks: list[tuple[str, str]] = []
    if "paths" in obj:
        paths = obj["paths"]
        if not isinstance(paths, list) or len(paths) > EVENT_MAX_PATHS:
            return "paths_invalid"
        clean: list[str] = []
        for p in paths:
            if not isinstance(p, str) or not p or not p.strip():
                return "paths_invalid"
            if _has_control(p) or any(ch in _LINE_BREAKS for ch in p):
                return "paths_invalid"
            if (p.startswith(("/", "\\")) or os.path.isabs(p)
                    or PurePosixPath(p).is_absolute() or PureWindowsPath(p).is_absolute() or PureWindowsPath(p).drive):
                return "path_absolute"
            if ".." in re.split(r"[/\\]", p):
                return "path_parent"
            posix_p = p.replace("\\", "/")
            norm = posixpath.normpath(posix_p)
            if norm in ("", ".", "..") or norm.startswith("../"):
                return "paths_invalid"
            clean.append(p)
            checks.append((norm, posix_p))
        ev["paths"] = clean
    return ev, checks


def _paths_matching_never_send(patterns: list[str] | None, paths: set[str]) -> set[str]:
    """Paths matching never_send. Fails closed if config is missing (`None`) or matching fails."""
    if not paths:
        return set()
    if patterns is None:
        return set(paths)
    active = [p for p in patterns if p.strip()]
    if not active:
        return set()
    has_negation = any(p.lstrip().startswith("!") for p in active)
    probes: dict[str, list[str]] = {}
    probe_list: list[str] = []
    for p in sorted(paths):
        probes[p] = [p]
        probe_list.append(p)
        if not has_negation and not p.endswith("/"):
            dir_probe = p + "/"
            probes[p].append(dir_probe)
            probe_list.append(dir_probe)
    try:
        raw = worktree._never_send_matches(active, b"".join(os.fsencode(x) + b"\0" for x in probe_list))
    except Exception:
        return set(paths)
    matched = {os.fsdecode(x) for x in raw.split(b"\0") if x}
    return {p for p, ps in probes.items() if any(x in matched for x in ps)}


def read_run_events(wt: Path | str | None, *, never_send: list[str] | None = (), counts: dict | None = None) -> tuple[list[dict], int, list[dict]]:
    """Safely read, validate, bound, and deduplicate `<wt>/.ap-run/events.jsonl`."""
    if counts is not None:
        counts.clear()
    def unreadable():
        if counts is not None:
            counts["unreadable"] = 1
        return [], 1, [{"line": 1, "reason": "unreadable"}]
    if not wt:
        return [], 0, []
    meta_path = Path(wt) / worktree.RUN_META_DIR
    try:
        dir_fd = os.open(meta_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return [], 0, []
    except OSError:
        return unreadable()
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(RUN_EVENTS_FILE, flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return [], 0, []
        except OSError:
            return unreadable()
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return unreadable()
            chunks, total, limit = [], 0, EVENTS_MAX_BYTES + 1
            while total < limit:
                chunk = os.read(fd, limit - total)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
        except OSError:
            return unreadable()
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)

    truncated = len(raw) > EVENTS_MAX_BYTES
    if truncated:
        head = raw[:EVENTS_MAX_BYTES]
        if head.endswith(b"\n"):
            data = head
        else:
            nl = head.rfind(b"\n")
            data = head[:nl + 1] if nl >= 0 else b""
    else:
        data = raw

    rejected = 0
    reasons = []
    def reject(line, reason):
        nonlocal rejected
        rejected += 1
        if counts is not None:
            counts[reason] = counts.get(reason, 0) + 1
        reasons.append({"line": line, "reason": reason})
    candidates: list[tuple[dict, list[tuple[str, str]]]] = []
    for line, raw_line in enumerate(data.split(b"\n"), 1):
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line.strip():
            continue
        parsed = _parse_event_line(raw_line)
        if isinstance(parsed, str):
            reject(line, parsed)
        else:
            candidates.append((line, *parsed))

    all_probes: set[str] = set()
    for _line, _ev, checks in candidates:
        for norm, posix_p in checks:
            all_probes.add(norm)
            if posix_p.endswith("/"):
                all_probes.add(posix_p)
    withheld = _paths_matching_never_send(never_send, all_probes)

    accepted: list[dict] = []
    accepted_count, silence_seen = 0, False
    for line, ev, checks in candidates:
        if any(norm in withheld or (posix_p.endswith("/") and posix_p in withheld) for norm, posix_p in checks):
            reject(line, "path_never_send")
            continue
        if accepted_count >= EVENTS_MAX_COUNT or (ev["category"] == "silence" and silence_seen):
            reject(line, "over_count" if accepted_count >= EVENTS_MAX_COUNT else "duplicate_silence")
            continue
        silence_seen = silence_seen or ev["category"] == "silence"
        accepted_count += 1
        if not accepted or accepted[-1] != ev:
            accepted.append(ev)
    if truncated:
        reject(data.count(b"\n") + 1, "file_truncated")
    reasons.sort(key=lambda r: r["line"])
    return accepted, rejected, reasons[:20]


def run_ceiling(repo, rec: RunRecord, cfg=None) -> tuple[float | None, str]:
    fixed = (cfg.token_ceilings if cfg is not None else DEFAULT_TOKEN_CEILINGS).get(rec.cls)
    return (float(fixed), "fixed") if fixed else (None, "fixed")


def run_status(*, now, started, deadline, ceiling, source, used, no_signal_s, silence_at) -> dict:
    """The worker-readable limits view: supervisor clock, run record and `run_ceiling` only."""
    used = float(used) if used else None
    return {"schema": 1, "updated_at": now, "elapsed_s": max(0.0, now - started), "deadline_s": max(0.0, deadline - now),
            "ceiling": {"limit": ceiling, "used": used, "fraction": used / ceiling if used and ceiling else None, "source": source,
                        "ceiling_used": None if used is None else round(used), "ceiling_basis": CEILING_BASIS},
            "warning": bool(ceiling is not None and used and used >= 0.8 * ceiling),
            "no_signal_s": no_signal_s or None, "silence": silence_at}


def write_run_status(wt: Path | str, status: dict) -> None:
    """Replace `<wt>/.ap-run/status.json` atomically; never follow a worker-planted symlink."""
    dir_fd = os.open(Path(wt) / worktree.RUN_META_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        tmp = f".{RUN_STATUS_FILE}.{os.urandom(6).hex()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "w") as fh: json.dump(status, fh, sort_keys=True); fh.write("\n")
            os.replace(tmp, RUN_STATUS_FILE, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            with suppress(OSError): os.unlink(tmp, dir_fd=dir_fd)
            raise
    finally: os.close(dir_fd)


def format_ceiling(ceiling: float | None) -> str:
    if ceiling is None: return "none"
    for scale, suffix in ((1_000_000, "M"), (1_000, "K")):
        if ceiling >= scale: return f"{ceiling / scale:.1f}{suffix}"
    return f"{ceiling:.0f}"


def _snapshot_and_report(repo: Path, rec: RunRecord, cfg=None, *, cause=None) -> None:
    if rec.worktree and Path(rec.worktree).is_dir():
        tag = " (interrupted)" if cause is not None else ("" if rec.outcome == "ok" else f" ({rec.outcome})")
        if cfg is None:
            with suppress(Exception): cfg = load_config(repo, allow_missing=True)
        exclude = cfg.gate_written if cfg is not None else []
        never_send = cfg.never_send if cfg is not None else None
        wt, excluded = Path(rec.worktree), []
        with suppress(Exception):
            rec.events_rejected_counts = {}
            rec.events, rec.events_rejected, rec.events_rejected_reasons = read_run_events(wt, never_send=never_send, counts=rec.events_rejected_counts)
        try:
            if snap := worktree.snapshot(wt, f"ap: snapshot {rec.run_id}{tag}", exclude=exclude, repo=repo, excluded=excluded):
                rec.snapshot = snap
        except Exception as exc:
            note = f"snapshot_failed: {exc}"
            if note not in (rec.notes or ()):
                rec.notes = [*(rec.notes or []), note]
        rec.excluded = {"paths": excluded[:20], "count": len(excluded)}
        with suppress(Exception):
            rec.diff_stat = worktree.diff_stat(wt, rec.base_sha, repo=repo)
    if not rec.report and rec.outcome != "ok":
        files = (rec.diff_stat or {}).get("paths") or []
        if cause is None:
            detail = f"stop_reason={rec.stop_reason or rec.outcome}"
            notes = "; ".join(rec.notes or ()) or "run terminated before writing a report"
        else:
            detail = f"cause={cause}"
            notes = "; ".join(["supervisor interrupted before worker report", *(rec.notes or ())])
        rec.report = (f"STATUS: {rec.outcome} ({detail})\n"
                      f"FILES: {', '.join(files[:20]) if files else 'none'}\n"
                      f"NOTES: {notes}")


class _Run:
    def __init__(self, repo: Path, run_id: str, clock=SYSTEM_CLOCK):
        self.repo, self.run_id, self.clock = repo, run_id, clock
        self.proc: subprocess.Popen | None = None; self.reader: threading.Thread | None = None
        self.result_seen, self.wake = threading.Event(), threading.Event()
        self.slots: ResourceSlots | None = None
        self.control: socket.socket | None = None

    def _handshake(self) -> RunRecord:
        me, end = os.getpid(), time.time() + _env_float("AP_HANDSHAKE_S", HANDSHAKE_S)
        while True:
            with suppress(FileNotFoundError):
                rec = load_run(self.repo, self.run_id)
                if rec.supervisor_pid == me or time.time() >= end:
                    rec.supervisor_pid, rec.supervisor_fingerprint, rec.host = me, pid_fingerprint(me), socket.gethostname()
                    return patch_run(self.repo, rec, ("supervisor_pid", "supervisor_fingerprint", "host"))
            if time.time() >= end: raise _NoRecord(self.run_id)
            time.sleep(0.02)
    def _reader(self) -> None:
        stdout = self.proc.stdout
        for line, dropped in capped_lines(getattr(stdout, "buffer", stdout)):
            if line is None:
                self.lines.note_truncated(dropped); continue
            if self.lines.append(line):
                self.result_seen.set(); self.wake.set()
            elif self.lines.abort_reason is not None:
                self.wake.set()
    def _close_stdout(self) -> None:
        if self.reader is not None: self.reader.join(5)
        if self.proc and self.proc.stdout and (self.reader is None or not self.reader.is_alive()): self.proc.stdout.close()

    def _release(self) -> None:
        if self.control is not None: self.control.close()
        if self.slots is not None: self.slots.release()

    def _queue(self, rec, cfg, poll, argv, kwargs):
        queued_at = self.clock.now()
        if missing := [n for n in rec.resources if n not in cfg.limits.resources]:
            rec.notes = [*(rec.notes or []), f"resource_undeclared: {', '.join(missing)} no longer in [limits.resources]; cap 1 used"]
        self.slots = ResourceSlots(self.repo, cfg.limits.resources, rec.resources, holder=rec.run_id)
        self.control, peer = socket.socketpair()
        with peer:
            entry = ("import sys; sys.path.insert(0, sys.argv[1]); "
                     "from agent_pipeline.supervisor import _resource_worker; "
                     "sys.exit(_resource_worker(int(sys.argv[2]), sys.argv[3:]))")
            leader = [sys.executable, "-I", "-S", "-c", entry, str(PLUGIN_ROOT), str(peer.fileno()), *argv]
            self.proc = subprocess.Popen(leader, pass_fds=(peer.fileno(),), **kwargs)
        rec.pid = rec.pgid = self.proc.pid
        rec.state = "queued"
        rec.pgid_fingerprint = _launch_fingerprint(self.proc, leader)
        save_run_preserving_outcome(self.repo, rec)
        while self.proc.poll() is None and not self.slots.try_acquire():
            self.clock.sleep(poll)
        return max(0.0, self.clock.now() - queued_at)

    def _grant(self, rec) -> str | None:
        """Return a cancellation reason, or publish the confirmed provider PID."""
        reason = "cancelled_queued"
        try:
            for fd in self.slots.descriptors:
                socket.send_fds(self.control, [b"L"], [fd])
            self.control.sendall(b"G")
            with self.control.makefile("rb") as reply:
                if reply.read(1) == b"P":
                    reason = "cancelled_launch"
                    pid_bytes = reply.read(4)
                    if len(pid_bytes) == 4:
                        rec.pid, = struct.unpack("!I", pid_bytes)
                        return None
        except (BrokenPipeError, ConnectionResetError):
            pass
        if self.proc.wait() != -signal.SIGKILL:
            raise RuntimeError("resource worker failed before provider launch")
        return reason

    def _cancel_queue(self, rec, cfg, waited, reason):
        self.proc.wait()
        self._close_stdout()
        self.proc = None
        self._release()
        rec.pid = rec.pgid = rec.pgid_fingerprint = None
        rec.state, rec.outcome, rec.stop_reason, rec.ended = "exited", "cancelled", reason, self.clock.now()
        detail = "no provider started" if reason == "cancelled_queued" else "provider launch interrupted"
        rec.notes = [*(rec.notes or []), f"cancelled after queueing {waited:.0f}s for {', '.join(rec.resources)}; {detail}"]
        self._snapshot_and_report(rec, cfg)
        _settle(self.repo, rec, "end", ended=rec.ended, stop_reason=rec.stop_reason, queue_wait_s=round(waited, 3))

    def run(self) -> None:
        self._run()

    def _run(self) -> None:
        repo, rec = self.repo, self._handshake()
        grace, poll, cfg = _env_float("AP_RESULT_GRACE_S", RESULT_GRACE_S), _env_float("AP_POLL_S", POLL_S), load_config(repo, allow_missing=True)
        spec, brief_path = spec_for(rec.executor, cfg), Path(rec.brief_path)
        check_argv_prompt_size(spec, brief_path)
        effort = default_effort_for(rec.executor) if not rec.effort or rec.effort == "default" else rec.effort
        argv = spec.argv(rec.model, brief_path, cfg, None if effort == "none" else effort, cwd=Path(rec.worktree))
        if rec.executor == "agy" and "--output-format" in argv: argv[argv.index("--output-format", 3) + 1] = "stream-json"
        rec.model_passed = next((argv[argv.index(f) + 1] for f in ("--model", "-m") if f in argv[:-1]),
                                _profile_model(spec.profile, rec.model) if spec.profile is not None else rec.model)
        env, env_removed = executor_env(spec, cfg, rec.run_id, state_dir(repo), model=rec.model, worktree_path=rec.worktree)
        rec.account = rec.account or spec.account
        if env is None:
            rec.state, rec.outcome, rec.ended = "exited", "auth", self.clock.now()
            rec.report = f"Set {spec.profile.key_env} in the environment that launches aa, then retry."
            _settle(repo, rec, "end", ended=rec.ended, missing_env=spec.profile.key_env)
            return
        if rec.executor == "claude" or spec.profile: env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)
        queue_wait = None
        stderr_path = _runs_dir(repo) / f"{rec.run_id}.stderr"
        kwargs = dict(cwd=rec.worktree, env=env, stdout=subprocess.PIPE, start_new_session=True,
                      text=True, encoding="utf-8", errors="replace")
        if rec.resources:
            with open(stderr_path, "wb") as errf, open_prompt_stdin(spec, brief_path) as inf:
                queue_wait = self._queue(rec, cfg, poll, argv, dict(kwargs, stdin=inf, stderr=errf))
            if self.proc.poll() == -signal.SIGKILL:
                self._cancel_queue(rec, cfg, queue_wait, "cancelled_queued")
                return
        deadline = rec.deadline if rec.deadline > 0 else self.clock.now() + CLASS_DEADLINES.get(rec.cls, max(CLASS_DEADLINES.values()))
        rec.windows_start = self._snapshot(rec, spec, cfg, now=self.clock.now())
        if not rec.worktree or not Path(rec.worktree).is_dir(): raise RuntimeError(f"run {rec.run_id} has no worktree")
        meta_dir = Path(rec.worktree) / worktree.RUN_META_DIR
        if not meta_dir.exists() and not meta_dir.is_symlink():
            with suppress(OSError): meta_dir.mkdir()
        with suppress(OSError, RuntimeError): worktree.ignore_run_meta(Path(rec.worktree))
        ceiling, source = run_ceiling(repo, rec, cfg)
        no_signal_s, spawn_at, silence_at = cfg.minute_ceilings.get(rec.cls, 0) * 60, self.clock.now(), [None]
        started = rec.started if rec.started > 0 else spawn_at

        def status(now, used, *silenced):  # never raises: a missing limits view must not stop the run
            if silenced: silence_at[0] = silenced[0]
            with suppress(Exception):
                write_run_status(rec.worktree, run_status(now=now, started=started, deadline=deadline, ceiling=ceiling, source=source,
                                                          used=used, no_signal_s=no_signal_s, silence_at=silence_at[0]))
        self._status = status
        if rec.resources:
            budget = (rec.deadline - rec.started if rec.deadline > 0 and rec.started > 0
                      else CLASS_DEADLINES.get(rec.cls, max(CLASS_DEADLINES.values())))
            started, deadline = spawn_at, spawn_at + budget
        status(spawn_at, None)
        if rec.resources:
            if reason := self._grant(rec):
                self._cancel_queue(rec, cfg, queue_wait, reason)
                return
            spawned_at = self.clock.now()
            rec.started = started = spawned_at
            rec.deadline = deadline = started + budget
            proc = self.proc
        else:
            with open(stderr_path, "wb") as errf, open_prompt_stdin(spec, brief_path) as inf:
                self.proc = proc = subprocess.Popen(argv, stdin=inf, stderr=errf, **kwargs)
            spawned_at = self.clock.now()
            rec.pid = proc.pid
            rec.pgid_fingerprint = _launch_fingerprint(proc, argv)
        rec.pgid, rec.state = proc.pid, "running"
        if rec.resources:
            patch_run(repo, rec, (*SUPERVISOR_FIELDS, "started", "deadline"))
        else:
            save_run_preserving_outcome(repo, rec)
        append_log(repo, run_event(rec, "start", exit_code=rec.exit_code, session_id=rec.session_id,
                                   usage=rec.usage, env_removed=env_removed, prompt_sha=rec.prompt_sha,
                                   **({"queue_wait_s": round(queue_wait, 3)} if queue_wait is not None else {})))
        signals = profile_signals(spec.profile) if spec.profile else None
        self.lines = _LineBuffer(rec.executor, signals=signals)
        self.reader = threading.Thread(target=self._reader, daemon=True); self.reader.start()
        result_at, stop, warned_ceiling = None, None, False
        runaway_at, silence = spawned_at + no_signal_s, None
        heartbeat_s, last_hb = _env_float("AP_HEARTBEAT_S", HEARTBEAT_S), spawned_at
        while stop is None and proc.poll() is None:
            now = self.clock.now()
            if (abort := self.lines.abort_reason) is not None: stop = abort; break
            if result_at is None and self.result_seen.is_set(): result_at = now
            cur_last_ts, cur_events, cur_tools, cur_usage = self.lines.progress()
            if beat := now - last_hb >= heartbeat_s:
                rec.last_event_ts, rec.events_seen, rec.tool_calls = cur_last_ts, cur_events, cur_tools
                if cur_usage:
                    rec.usage = cur_usage
                    with suppress(Exception): rec.usage_norm = normalise_usage(rec.executor, cur_usage)
                patch_run(repo, rec, HEARTBEAT_FIELDS); last_hb = now
                if no_signal_s and silence is None:
                    with suppress(Exception):
                        events, _, _ = read_run_events(rec.worktree, never_send=cfg.never_send)
                        if silence := next((e for e in events if e["category"] == "silence"), None):
                            runaway_at = min(now + silence["seconds"], deadline)
            total = ceiling_tokens(normalise_usage(rec.executor, cur_usage))
            if beat: status(now, total, runaway_at if silence else None)
            if ceiling is not None and total is not None:
                if not warned_ceiling and total >= 0.8 * ceiling:
                    warned_ceiling = True
                    rec.notes = [*(rec.notes or []), f"ceiling_warning: {total:.0f} tokens reached 80% of {source} ceiling {ceiling:.0f}"]
                if total > ceiling: stop = "ceiling_exceeded"; break
            if now >= deadline or (result_at is not None and now >= result_at + grace):
                stop = "result" if self.result_seen.is_set() else "timeout"; break
            if no_signal_s and now >= runaway_at and not cur_usage and not self.lines.showing_progress():
                note = f"runaway: no usage after {(runaway_at - spawned_at) / 60:.0f}m"
                if silence: note += f" (declared silence {silence['seconds']}s: {silence['summary']})"
                stop = "runaway"; rec.notes = [*(rec.notes or []), note]; break
            self.wake.wait(poll) if result_at is None else self.clock.sleep(poll)
        live_child = stop is None and _group_has_members(proc.pid)
        _kill_group(proc, proc.pid)
        self._release()
        self._close_stdout()
        parsed, lines = self.lines.finish()
        if self.lines.truncated:
            rec.notes = [*(rec.notes or []), f"output_truncated: dropped {self.lines.truncated} line(s) over {MAX_LINE_BYTES} bytes"]
        rec.last_event_ts, rec.events_seen, rec.tool_calls, _ = self.lines.progress()
        rec.stop_reason = "result_grace" if stop == "result" else (stop or "completed")
        rec.exit_code = 0 if stop == "result" else (-9 if stop else proc.returncode)
        self._finish(rec, spec, cfg, parsed, lines, _read_tail(stderr_path), stop, live_child, ceiling, source)

    def _finish(self, rec, spec, cfg, parsed, lines, stderr, stop, live_child, ceiling, source):
        repo, now = self.repo, self.clock.now()
        signals = profile_signals(spec.profile) if spec.profile else None
        code = None if stop == "result" else rec.exit_code
        sig = classify(rec.executor, code, stderr, parsed, signals=signals)
        book = QuotaBook(repo, cfg.quota)
        model = next((m for m in load_catalogue().values() if m.executor == rec.executor and rec.model in (m.model_id, m.key)), None)
        group, pause_fields = model.usage_groups[0] if model and model.usage_groups else None, {}
        if sig.kind == "quota":
            reset = parse_reset(sig.reset_at_text, now, tz_name=sig.tz) if sig.reset_at_text else None
            refusal = [stderr or "", parsed.raw or ""]
            if not (code in (0, None) and parsed.result_seen and not parsed.is_error) or classify(
                rec.executor, code, stderr, dataclasses.replace(parsed, report=""), signals=signals).kind != "quota":
                refusal.append(parsed.report or "")
            if pause := book.mark_hit(spec.account, now, reset, window=window_from_text("\n".join(refusal)), group=group):
                pause_fields = dict(zip(("quota_window", "paused_until", "reset_known"), pause))
        elif sig.kind == "busy": book.back_off(spec.account, now); pause_fields["cause"] = "busy"
        logged = qwen_log_requests(parsed.session_id) if rec.executor == "qwen" else None
        requests = logged if logged is not None else parsed.requests
        usage = parsed.usage or (qwen_log_stream_usage(parsed.session_id) if rec.executor == "qwen" else None)  # AP-929: killed Qwen runs
        rec.session_id, rec.usage, rec.report, rec.ended = parsed.session_id, usage or None, parsed.report or None, now
        with suppress(Exception):
            count = parsed.requests if logged is None and parsed.requests_known else logged
            rec.usage_norm = normalise_usage(rec.executor, usage, requests=count)
            rec.windows_end = end = self._snapshot(rec, spec, cfg, now, lines, book)
            with suppress(Exception):
                if end and end.get("source") == "rate_limit_event": book.record_utilization(spec.account, end["windows"], now, resets=end.get("resets"))
            ov = UNMEASURED
            with suppress(Exception): ov = overlap_count(self.repo, rec, rec.started, now)
            rec.window_share = window_share(rec.windows_start, end, ov)
        total = ceiling_tokens(rec.usage_norm)
        if ceiling is not None and total is not None and total > ceiling:
            stop = "ceiling_exceeded"; rec.stop_reason = "ceiling_exceeded"
            rec.notes = [*(rec.notes or []), f"ceiling_exceeded: {total:.0f} tokens passed {source} ceiling {ceiling:.0f}"]
        if rec.usage_norm is not None:
            rec.usage_norm.update(ceiling=ceiling, ceiling_source=source, ceiling_basis=CEILING_BASIS,
                                  ceiling_used=None if total is None else round(total))
        if (status := getattr(self, "_status", None)) is not None: status(now, total)
        rec.outcome = "error" if sig.kind == "busy" else sig.kind
        if sig.kind not in ("quota", "auth") and stop in ("timeout", "runaway", "ceiling_exceeded", "cancelled"): rec.outcome = stop
        elif live_child and sig.kind == "ok" and parsed.work_in_flight is not False:
            rec.outcome = "incomplete"; rec.notes = [*(rec.notes or []), "incomplete: live child at exit"]
        book.record_run(spec.account, requests=requests, now=now, ok=rec.outcome == "ok"); rec.state = "exited"
        self._snapshot_and_report(rec, cfg)
        with suppress(Exception):
            append_own(spec.account, group=group, project=repo, run_id=rec.run_id, model=rec.model,
                       effort=rec.effort, tokens=rec.usage_norm, requests=requests, ts=now)
        _settle(repo, rec, "end", ended=now, usage_norm=rec.usage_norm, window_share=rec.window_share, **pause_fields)

    def _snapshot_and_report(self, rec, cfg=None, *, cause=None):
        _snapshot_and_report(self.repo, rec, cfg, cause=cause)

    def _snapshot(self, rec, spec, cfg, now, lines=None, book=None):
        with suppress(Exception):
            if spec.account == "qwen" and book is None: book = QuotaBook(self.repo, cfg.quota, readonly=True)
            return window_snapshot(spec.account, rec.executor, model=rec.model, lines=lines, book=book, now=now, keep_env=cfg.keep_env)

    def fail(self) -> None:
        for sig in (*_TERM_SIGNALS, signal.SIGHUP): signal.signal(sig, signal.SIG_IGN)
        traceback.print_exc()
        exc = sys.exc_info()[1]
        cause = "ap" if isinstance(exc, Exception) else "environment"
        interrupted = isinstance(exc, SystemExit) and exc.code in tuple(128 + s for s in _TERM_SIGNALS)
        # A queue leader already reaped during handoff can no longer identify
        # our process group. Its PID may have been reused during preparation.
        if self.proc is not None and (self.control is None or self.proc.returncode is None):
            _kill_group(self.proc, self.proc.pid)
        self._release()  # only once nothing of this run is left running in the slot
        self._close_stdout()
        with suppress(Exception):
            rec = load_run(self.repo, self.run_id)
            if rec.state in LIVENESS_STATES:
                rec.state, rec.outcome, rec.ended = "failed", "supervisor_error", self.clock.now()
                if interrupted: rec.stop_reason = "interrupted"
                if self.proc is not None:
                    rec.pgid = self.proc.pid
                    rec.pid = rec.pid or self.proc.pid
                if hasattr(self, "lines") and self.lines is not None:
                    with suppress(Exception):
                        parsed, _ = self.lines.finish()
                        rec.last_event_ts, rec.events_seen, rec.tool_calls, _ = self.lines.progress()
                        if parsed.session_id: rec.session_id = parsed.session_id
                        if parsed.usage:
                            rec.usage = parsed.usage
                            with suppress(Exception): rec.usage_norm = normalise_usage(rec.executor, parsed.usage)
                        if parsed.report: rec.report = parsed.report
                if (status := getattr(self, "_status", None)) is not None:
                    with suppress(Exception): status(rec.ended, ceiling_tokens(rec.usage_norm))
                self._snapshot_and_report(rec, cause=cause)
                _settle(self.repo, rec, "end", cause=cause, ended=rec.ended, usage_norm=rec.usage_norm)


def main(repo, run_id: str) -> int:
    for sig in _TERM_SIGNALS: signal.signal(sig, _on_signal)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    run = _Run(Path(repo), run_id)
    try: run.run()
    except _NoRecord: print(f"supervisor: no run record {run_id!r}", file=sys.stderr); return 2
    except BaseException: run.fail(); return 1
    return 0


def _group_members(pgid):
    """`[(pid, start_epoch | None)]` for every live process in `pgid`, or None if the process
    table could not be read. `start_epoch` is None for a row whose start time will not parse."""
    try:
        res = run_subprocess(["/bin/ps", "-axww", "-o", "pid=,pgid=,lstart="],
                             env={"LC_ALL": "C", "TZ": "UTC"}, timeout=5)
    except (OSError, subprocess.SubprocessError): return None
    if res.returncode != 0: return None
    members = []
    for row in res.stdout.splitlines():
        if len(fields := row.split()) < 7: continue
        try:
            pid, row_pgid = int(fields[0]), int(fields[1])
        except ValueError: continue
        if row_pgid != pgid: continue
        start = None
        with suppress(ValueError):
            start = datetime.strptime(" ".join(fields[2:7]), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc).timestamp()
        members.append((pid, start))
    return members


def _group_member_pids(pgid: int | None) -> list[int]:
    """Live pids in `pgid` other than the leader itself, or `[]` if the process table cannot
    be read or the leader's pid has already been reused as a member's. For reporting only:
    never used to decide whether to signal anything."""
    if not pgid or pgid <= 1 or pgid == os.getpgrp(): return []
    members = _group_members(pgid)
    return sorted(pid for pid, _ in members if pid != pgid) if members is not None else []


def settle_orphan(repo, run_id: str) -> RunRecord:
    rec = load_run(repo, run_id)
    if rec.state not in LIVENESS_STATES or is_foreign(rec) or supervisor_alive(rec): return rec
    extra = {}
    if rec.pgid and rec.pgid > 1 and rec.pgid != os.getpgrp():
        ok, why = verify_group_owner(rec.pgid, rec.pgid_fingerprint)
        if ok: _kill_group(None, rec.pgid)  # leader verified: the whole group is this run's own
        elif pid_alive(rec.pgid) or _group_has_members(rec.pgid):
            survivors = _group_member_pids(rec.pgid)
            detail = f"; surviving pid(s) {', '.join(map(str, survivors))} left running" if survivors else ""
            rec.notes = [*(rec.notes or []), f"orphan kill skipped for pgid {rec.pgid}: {why}{detail}"]
            extra = {"kill_skipped": why, "notes": rec.notes}
            if survivors: extra["surviving_pids"] = survivors
    rec.outcome, rec.state = "orphaned", "failed"
    _snapshot_and_report(Path(repo), rec)
    if "notes" in extra: extra["notes"] = rec.notes
    _settle(repo, rec, "orphaned", **extra)
    return rec


def find_orphans(repo, now: float | None = None) -> list[str]:
    now, found = time.time() if now is None else now, []
    for rec in list_runs(repo):
        if rec.state not in LIVENESS_STATES or is_foreign(rec): continue
        _reap(rec.supervisor_pid)
        if not (rec.supervisor_pid is None and now - rec.started < HANDSHAKE_S + 5) and not supervisor_alive(rec):
            found.append(rec.run_id)
    return found


sweep_orphans = lambda repo, now=None: [rid for rid in find_orphans(repo, now) if settle_orphan(repo, rid).outcome == "orphaned"]


def wait(repo, run_id: str, poll_s: float = 2.0, clock=SYSTEM_CLOCK) -> RunRecord:
    while True:
        rec = load_run(repo, run_id); _reap(rec.supervisor_pid)
        if rec.state not in LIVENESS_STATES: return rec
        if not supervisor_alive(rec): return settle_orphan(repo, run_id)
        clock.sleep(poll_s)


if __name__ == "__main__":
    if len(sys.argv) != 3: print("usage: python -m agent_pipeline.supervisor <repo> <run_id>", file=sys.stderr); sys.exit(2)
    sys.exit(main(sys.argv[1], sys.argv[2]))
