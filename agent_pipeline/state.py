"""In-flight run state and append-only event log under the git common directory."""
from __future__ import annotations

import ctypes, dataclasses, fcntl, json, os, socket, struct, subprocess, sys, tempfile, time, uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import load_lock_wait_s

TERMINAL_STATES = ("landed", "rework", "abandoned", "failed")
LIVENESS_STATES = ("starting", "queued", "running")
LOCK_GRACE_SECONDS, LOCK_WAIT_S, LOCK_POLL_S = 5.0, 2 * 5400.0, 1.0
FOREIGN_LOCK_STALE_S = 300.0
_COMMON_DIRS: dict[str, Path] = {}


def pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0: return False
    try: os.kill(pid, 0); return True
    except ProcessLookupError: return False
    except PermissionError: return True


def _darwin_pid_fingerprint(pid: int) -> dict | None:
    """Start time of `pid` read straight from libproc: no subprocess, so it cannot time out."""
    with suppress(OSError, ValueError, AttributeError):
        info = ctypes.create_string_buffer(136)
        inspect = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
        inspect.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        if inspect(pid, 3, 0, info, len(info)) != len(info): return None
        if struct.unpack_from("<I", info, 12)[0] != pid: return None  # pbi_pid: the pid is at 12, the pgid at 100
        sec, usec = struct.unpack_from("<QQ", info, 120)
        cmd = info.raw[48:64].split(b"\0", 1)[0].decode(errors="replace")
        return {"lstart": sec, "start_us": [sec, usec], "command": cmd}
    return None


def _linux_boot_id() -> str | None:
    """This boot's random id: it changes on every boot and never moves while one lasts."""
    with suppress(OSError):
        if boot_id := Path("/proc/sys/kernel/random/boot_id").read_text().strip(): return boot_id
    return None


def _linux_pid_fingerprint(pid: int) -> dict | None:
    """Start time of `pid` from /proc: no subprocess either. `start_us` is the raw clock-tick
    count since boot, exact and stable within a boot, and `boot_id` says which boot that was.
    Deliberately no wall-clock `lstart`: resolving ticks through `btime` would make the
    identity of a healthy process move whenever the system clock is stepped."""
    with suppress(OSError, ValueError, IndexError):
        ticks = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        if (boot_id := _linux_boot_id()) is None: return None
        cmd = ""
        with suppress(OSError): cmd = Path(f"/proc/{pid}/comm").read_text().strip()
        return {"boot_id": boot_id, "start_us": [ticks], "command": cmd}
    return None


def _ps_pid_fingerprint(pid: int) -> dict | None:
    """Short, bounded `ps` fallback where no direct read exists. None means "cannot tell"."""
    try:
        res = subprocess.run(["/bin/ps", "-p", str(pid), "-ww", "-o", "pid=,lstart=,args="],
                             env={"LC_ALL": "C", "TZ": "UTC"}, capture_output=True, text=True, timeout=2)
        if res.returncode != 0 or int((fields := res.stdout.split(None, 6))[0]) != pid: return None
        started = datetime.strptime(" ".join(fields[1:6]), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError): return None
    return {"lstart": int(started.timestamp()), "start_us": None,
            "command": fields[6].strip() if len(fields) > 6 else ""}


def pid_fingerprint(pid: int | None) -> dict | None:
    """A liveness fingerprint for `pid` itself (its start time), so that if the pid is later
    reused by an unrelated process, that process cannot be mistaken for the one recorded.
    None means the fingerprint could not be read - never that the process is gone.

    Linux never falls back to the wall-clock `ps` reading: resolving ticks through `btime`
    would make a failed `/proc` read look like a different process instead of unknown."""
    if not pid or pid <= 1: return None
    if sys.platform == "darwin": return _darwin_pid_fingerprint(pid) or _ps_pid_fingerprint(pid)
    if sys.platform.startswith("linux"): return _linux_pid_fingerprint(pid)
    return _ps_pid_fingerprint(pid)


MATCH, MISMATCH, UNKNOWN = "match", "mismatch", "unknown"
IDENTITY_KEYS = (("boot_id", "start_us"), ("lstart", "start_us"), ("lstart",))
_same = lambda a, b: (list(a) == list(b)) if isinstance(a, list) or isinstance(b, list) else a == b


def fingerprint_status(fingerprint: dict | None, pid: int | None) -> str:
    """Three-valued: MATCH (`pid` is the fingerprinted process, or nothing was fingerprinted,
    as for runs recorded before fingerprinting), MISMATCH (definitely another process) or
    UNKNOWN (the fingerprint could not be read). Only MISMATCH is evidence of death; UNKNOWN
    must never authorise cleanup or an orphan settle.

    The first key set in IDENTITY_KEYS that both sides carry decides, strongest first: a boot
    id with a start id (Linux) beats a wall-clock start time, which a clock step can move.
    Nothing comparable on both sides is UNKNOWN, never MATCH."""
    if not isinstance(fingerprint, dict): return MATCH
    if all(fingerprint.get(k) is None for keys in IDENTITY_KEYS for k in keys): return MATCH
    if (live := pid_fingerprint(pid)) is None: return UNKNOWN
    for keys in IDENTITY_KEYS:
        pairs = [(fingerprint.get(k), live.get(k)) for k in keys]
        if any(a is None or b is None for a, b in pairs): continue
        return MATCH if all(_same(a, b) for a, b in pairs) else MISMATCH
    return UNKNOWN


def fingerprint_matches(fingerprint: dict | None, pid: int | None) -> bool:
    """True unless `pid` is definitely not the process that was fingerprinted."""
    return fingerprint_status(fingerprint, pid) != MISMATCH


def is_foreign(rec) -> bool:
    """True only when the run was claimed by a supervisor on another machine: its `host` is
    set and is not this machine's host name. A record without `host` is local. This is the
    one copy of the rule: a foreign run's pids name processes on that other machine."""
    return bool(getattr(rec, "host", None)) and rec.host != socket.gethostname()


def supervisor_alive(rec) -> bool:
    """A recorded supervisor pid counts as live only while it is still the process that
    claimed the run. A pid we cannot fingerprint stays live: unreadable is not dead. A
    foreign supervisor cannot be checked from here at all, so it is never presumed dead
    and its pid is never probed."""
    if is_foreign(rec): return True
    return pid_alive(rec.supervisor_pid) and fingerprint_matches(rec.supervisor_fingerprint, rec.supervisor_pid)


cache_common_dirs = lambda: _COMMON_DIRS.clear()


def git_common_dir(repo: Path) -> Path:
    key = str(repo)
    if (common := _COMMON_DIRS.get(key)) is not None and common.is_dir(): return common
    out = subprocess.run(["git", "-C", str(repo), "rev-parse", "--git-common-dir"], check=True, capture_output=True, text=True).stdout.strip()
    common = Path(out) if Path(out).is_absolute() else Path(repo) / out
    return _COMMON_DIRS.setdefault(key, common.resolve())


def state_dir(repo: Path, create: bool = True) -> Path:
    d = git_common_dir(Path(repo)) / "agent-pipeline"
    if create: d.mkdir(parents=True, exist_ok=True)
    return d


env_float = lambda name, default: float(val) if (val := os.environ.get(name, "")).strip() else default


def _is_foreign_lock_host(host: str | None) -> bool:
    return bool(host) and host != os.uname().nodename


class LockHeld(Exception):
    def __init__(self, pid: int | None, waited_s: float | None = None, host: str | None = None):
        self.pid, self.host = pid, host
        where = f" on host {host}" if _is_foreign_lock_host(host) else ""
        waited = f" (waited {waited_s:.2f} s)" if waited_s is not None else ""
        super().__init__(f"orchestrator lock held by live pid {pid}{where}{waited}")


def _read_lock(path: Path) -> tuple[int | None, str | None]:
    try:
        lines = path.read_text().splitlines()
        if not lines: return None, None
        pid = int(lines[0].strip())
    except (OSError, ValueError):
        return None, None
    host = lines[1].strip() if len(lines) > 1 else ""
    return pid, (host or None)


def _read_lock_pid(path: Path) -> int | None:
    return _read_lock(path)[0]


def _held_by_self(path: Path) -> bool:
    pid, host = _read_lock(path)
    return pid == os.getpid() and not _is_foreign_lock_host(host)


def _lock_state(path: Path) -> tuple[bool, int | None, str | None]:
    pid, host = _read_lock(path)
    if _is_foreign_lock_host(host):
        try:
            return time.time() - path.stat().st_mtime < env_float("AP_FOREIGN_LOCK_STALE_S", FOREIGN_LOCK_STALE_S), pid, host
        except FileNotFoundError:
            return False, None, None
    if pid is not None:
        return pid_alive(pid), pid, host
    try:
        return time.time() - path.stat().st_mtime < LOCK_GRACE_SECONDS, None, None
    except FileNotFoundError:
        return False, None, None


def _lock_is_live(path: Path) -> tuple[bool, int | None]:
    held, pid, _ = _lock_state(path)
    return held, pid


class OrchestratorLock:
    NAME = "orchestrator.lock"

    def __init__(self, repo: Path, *, wait_s: float | None = None, poll_s: float = 0.25):
        self.repo, self.path = Path(repo), state_dir(Path(repo)) / self.NAME
        self._wait_s, self._poll_s, self._held = wait_s, poll_s, False

    @classmethod
    def holder(cls, repo: Path) -> int | None:
        held, pid = _lock_is_live(state_dir(repo, create=False) / cls.NAME)
        return pid if held else None

    def _try_create(self) -> bool:
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".lock.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f: f.write(f"{os.getpid()}\n{os.uname().nodename}\nap\n")
            try: os.link(tmp, self.path); return True
            except FileExistsError: return False
        finally:
            with suppress(FileNotFoundError): os.unlink(tmp)

    def _reclaim_stale(self) -> None:
        held, pid, host = _lock_state(self.path)
        if held: raise LockHeld(pid, host=host)
        grave = self.path.with_name(f"{self.NAME}.reclaim.{os.getpid()}.{uuid.uuid4().hex}")
        try: os.rename(self.path, grave)
        except FileNotFoundError: return
        held, pid, host = _lock_state(grave)
        if not held: os.unlink(grave); return
        with suppress(FileExistsError): os.link(grave, self.path)
        os.unlink(grave); raise LockHeld(pid, host=host)

    def _acquire(self) -> None:
        for _ in range(5):
            if self._try_create(): return
            self._reclaim_stale()
        pid, host = _read_lock(self.path)
        raise LockHeld(pid, host=host)

    def __enter__(self) -> "OrchestratorLock":
        started, wait_s = time.monotonic(), self._wait_s
        while True:
            try: self._acquire(); self._held = True; return self
            except LockHeld as exc:
                if exc.pid == os.getpid() and not _is_foreign_lock_host(exc.host): raise
                if wait_s is None: wait_s = load_lock_wait_s(self.repo)
                elapsed = time.monotonic() - started
                if (rem := wait_s - elapsed) <= 0:
                    raise (LockHeld(exc.pid, elapsed, host=exc.host) if wait_s > 0 else exc) from None
                time.sleep(min(self._poll_s, rem))

    def __exit__(self, *exc) -> None:
        if self._held and _held_by_self(self.path):
            with suppress(FileNotFoundError): self.path.unlink()
        self._held = False


@contextmanager
def serialised(repo: Path, wait_s: float | None = None, poll_s: float | None = None):
    if _held_by_self(state_dir(repo) / "orchestrator.lock"):
        yield; return
    with OrchestratorLock(repo, wait_s=env_float("AP_LOCK_WAIT_S", LOCK_WAIT_S) if wait_s is None else wait_s,
                          poll_s=env_float("AP_LOCK_POLL_S", LOCK_POLL_S) if poll_s is None else poll_s):
        yield


@dataclass
class RunRecord:
    run_id: str; item_id: str = ""; executor: str = ""; model: str = ""; account: str = ""
    cls: str = "medium"; worktree: str = ""; branch: str = ""; base_sha: str = ""; brief_path: str = ""
    started: float = 0.0; deadline: float = 0.0; pid: int | None = None; pgid: int | None = None
    supervisor_pid: int | None = None; state: str = "starting"; exit_code: int | None = None
    outcome: str | None = None; snapshot: str | None = None; session_id: str | None = None
    usage: dict | None = None; report: str | None = None; attempt: int = 1
    notes: list[str] = field(default_factory=list); ended: float = 0.0
    windows_start: dict | None = None; windows_end: dict | None = None
    window_share: dict | None = None; usage_norm: dict | None = None
    effort: str = "medium"; model_passed: str = ""; explore: bool = False; basis: str | None = None
    prompt_tokens_est: int = 0; cost_est: float | None = None; diff_stat: dict | None = None
    excluded: dict | None = None
    pgid_fingerprint: dict | None = None
    supervisor_fingerprint: dict | None = None
    last_event_ts: float = 0.0; events_seen: int = 0; tool_calls: int = 0; stop_reason: str | None = None
    prev_run: str | None = None
    prompt_sha: str | None = None
    events: list[dict] = field(default_factory=list)
    events_rejected: int = 0
    events_rejected_reasons: list = field(default_factory=list)
    # Counts cover all rejections; reasons stores only the first 20 lines.
    events_rejected_counts: dict = field(default_factory=dict)
    role: str = "worker"; reviews: str | None = None; independent: bool | None = None
    lane: str | None = None; reason: str | None = None
    host: str | None = None
    scope_files: list[str] = field(default_factory=list); new_files: list[str] = field(default_factory=list)
    resources: list[str] = field(default_factory=list)
    cause: str | None = None; subtag: str | None = None; hold_reason: str | None = None
    gate_status: str | None = None; gate_note: str | None = None


@contextmanager
def admission_lock(repo: Path):
    """Serialize local dispatch through publication, including first use of the state dir."""
    fd = os.open(git_common_dir(repo), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


class ResourceSlots:
    """Slot leases for `[limits.resources]`: an exclusive `flock` on one of
    `<state_dir>/resources/<name>.slot.<k>.lock` (`0 <= k < cap`) per named resource.

    `try_acquire` never waits: it walks the names in sorted order and either takes one slot
    of every resource or releases what it took, so no lease ever holds one resource while
    waiting for another and two crossed multi-resource runs cannot deadlock. The kernel drops
    a lease after the supervisor and the provider group leader close their copies."""

    def __init__(self, repo: Path, caps: dict[str, int], names, holder: str = ""):
        self.dir, self.caps, self.holder = state_dir(Path(repo)) / "resources", dict(caps), holder
        self.names, self.held, self._fds = sorted(set(names)), {}, []

    def _take(self, name: str) -> int | None:
        for k in range(max(1, int(self.caps.get(name, 1)))):
            fd = os.open(self.dir / f"{name}.slot.{k}.lock", os.O_RDWR | os.O_CREAT, 0o644)
            try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: os.close(fd); continue
            except BaseException: os.close(fd); raise
            with suppress(OSError): os.ftruncate(fd, 0); os.write(fd, f"{os.getpid()}\n{self.holder}\n".encode())
            self._fds.append(fd); return k
        return None

    def try_acquire(self) -> bool:
        if self.held: return True
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            for name in self.names:
                if (k := self._take(name)) is None: self.release(); return False
                self.held[name] = k
        except BaseException: self.release(); raise
        return True

    @property
    def descriptors(self) -> tuple[int, ...]:
        return tuple(self._fds)

    def release(self) -> None:
        while self._fds:
            with suppress(OSError): os.close(self._fds.pop())
        self.held = {}


def resource_occupancy(repo: Path, caps: dict[str, int]) -> dict:
    directory = state_dir(repo, create=False) / "resources"
    occupancy = {}
    for name, cap in sorted(caps.items()):
        used = 0
        for path in directory.glob(f"{name}.slot.*.lock"):
            try:
                with path.open("rb") as slot:
                    fcntl.flock(slot, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except FileNotFoundError:
                continue
            except BlockingIOError:
                used += 1
        occupancy[name] = {"used": used, "limit": cap}
    return occupancy


def role_fields(rec: RunRecord) -> dict:
    """`role`, `reviews` and `independent` for a reviewer run; empty for a worker run."""
    if rec.role != "reviewer": return {}
    return {"role": rec.role, "reviews": rec.reviews, "independent": rec.independent}


_FIELD_NAMES = {f.name for f in dataclasses.fields(RunRecord)}


def runs_dir(repo: Path) -> Path:
    d = state_dir(repo) / "runs"; d.mkdir(exist_ok=True); return d


def _run_path(repo: Path, run_id: str) -> Path:
    if not run_id or run_id.startswith(".") or "/" in run_id or os.sep in run_id:
        raise ValueError(f"invalid run id: {run_id!r}")
    return runs_dir(repo) / f"{run_id}.json"


def _fsync_dir(path: Path) -> None:
    try: fd = os.open(path, os.O_RDONLY)
    except OSError: return
    try:
        with suppress(OSError): os.fsync(fd)
    finally: os.close(fd)


def save_run(repo: Path, rec: RunRecord) -> None:
    path = _run_path(repo, rec.run_id)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{rec.run_id}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(dataclasses.asdict(rec), f, indent=2, sort_keys=True); f.write("\n"); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with suppress(FileNotFoundError): os.unlink(tmp)
        raise
    _fsync_dir(path.parent)


def load_run(repo: Path, run_id: str) -> RunRecord:
    data = json.loads(_run_path(repo, run_id).read_text())
    if not isinstance(data, dict): raise ValueError(f"run record must be a JSON object, got {type(data).__name__}")
    return RunRecord(**{k: v for k, v in data.items() if k in _FIELD_NAMES})


RECORDED_OUTCOMES = ("landed", "rework", "abandoned")
RECORD_OWNED = ("state", "outcome", "notes", "cause", "subtag", "hold_reason", "gate_status", "gate_note")
RECORD_FIELDS = RECORD_OWNED
HEARTBEAT_FIELDS = ("last_event_ts", "events_seen", "tool_calls", "usage", "usage_norm", "notes")
SUPERVISOR_FIELDS = (
    "state", "outcome", "ended", "exit_code", "stop_reason", "session_id", "usage", "usage_norm",
    "report", "snapshot", "diff_stat", "excluded", "notes", "windows_start", "windows_end", "window_share",
    "pid", "pgid", "pgid_fingerprint", "supervisor_pid", "supervisor_fingerprint",
    "model_passed", "account", "events", "events_rejected", "events_rejected_reasons", "events_rejected_counts",
    *HEARTBEAT_FIELDS,
)
WAIT_FIELDS = ("snapshot", "diff_stat", "excluded", "cost_est")
RUN_LOCK_STALE_S, RUN_LOCK_WAIT_S, RUN_LOCK_POLL_S = 5.0, 5.0, 0.01


@contextmanager
def run_lock(repo: Path, run_id: str, wait_s: float = RUN_LOCK_WAIT_S):
    """Short per-run advisory lock so one read-patch-replace cannot interleave with another.
    Best effort: a lock older than RUN_LOCK_STALE_S is reclaimed, and once `wait_s` is spent
    the caller proceeds anyway rather than lose the write."""
    path = _run_path(repo, run_id).with_suffix(".lock")
    deadline, held = time.monotonic() + wait_s, False
    while True:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)); held = True; break
        except FileExistsError:
            try: stale = time.time() - path.stat().st_mtime > RUN_LOCK_STALE_S
            except FileNotFoundError: continue
            if stale:
                with suppress(FileNotFoundError): path.unlink()
                continue
            if time.monotonic() >= deadline: break
            time.sleep(RUN_LOCK_POLL_S)
        except OSError: break
    try: yield
    finally:
        if held:
            with suppress(FileNotFoundError): path.unlink()


def patch_run(repo: Path, rec: RunRecord, fields=SUPERVISOR_FIELDS, *, recorded: bool = False) -> RunRecord:
    """Re-read the record under a per-run lock, copy only `fields` off `rec`, replace atomically.

    Every writer owns only the fields it names, so a stale in-memory copy can never undo
    another writer's work. `notes` are merged (appended, never replaced). Writers other than
    `ap record` (`recorded=False`) leave a recorded terminal state/outcome alone."""
    with run_lock(repo, rec.run_id):
        try:
            cur = load_run(repo, rec.run_id)
        except (OSError, ValueError, TypeError):
            save_run(repo, rec)
            return rec
        frozen = not recorded and (cur.state in RECORDED_OUTCOMES or cur.outcome in RECORDED_OUTCOMES)
        for name in fields:
            if name == "notes":
                on_disk = list(cur.notes or [])
                cur.notes = [*on_disk, *(n for n in (rec.notes or []) if n not in on_disk)]
            elif not (frozen and name in RECORD_OWNED):
                setattr(cur, name, getattr(rec, name))
        save_run(repo, cur)
    return cur


def save_run_preserving_outcome(repo: Path, rec: RunRecord) -> RunRecord:
    """Supervisor-side save: write only the fields the supervisor owns, never a recorded outcome."""
    return patch_run(repo, rec, SUPERVISOR_FIELDS)


def list_runs(repo: Path) -> list[RunRecord]:
    out = []
    for p in sorted((state_dir(repo, create=False) / "runs").glob("*.json")):
        try: out.append(load_run(repo, p.stem))
        except (OSError, ValueError, TypeError) as exc: print(f"ap: skipping unreadable run record {p}: {exc}", file=sys.stderr)
    return out


class AmbiguousRun(LookupError):
    def __init__(self, ident: str, candidates: list[str]):
        self.ident, self.candidates = ident, list(candidates)
        super().__init__(f"{ident}: multiple live runs ({', '.join(self.candidates)})")


def resolve_run(repo: Path, ident: str) -> RunRecord:
    with suppress(OSError, ValueError, TypeError): return load_run(repo, ident)
    matches = [r for r in list_runs(repo) if r.item_id == ident]
    live = [r for r in matches if r.state not in TERMINAL_STATES]
    if len(live) == 1: return live[0]
    if len(live) > 1: raise AmbiguousRun(ident, [r.run_id for r in live])
    if matches: return max(matches, key=lambda r: (r.started, r.run_id))
    raise FileNotFoundError(f"{ident}: no such run")


def in_flight(repo: Path) -> list[RunRecord]:
    return [r for r in list_runs(repo) if r.state in LIVENESS_STATES and not is_foreign(r) and supervisor_alive(r)]


def foreign_live(repo: Path) -> list[RunRecord]:
    return [r for r in list_runs(repo) if r.state in LIVENESS_STATES and is_foreign(r)]


def pending_record(repo: Path) -> list[RunRecord]:
    return [r for r in list_runs(repo) if r.state not in TERMINAL_STATES and r.state not in LIVENESS_STATES and r.state != "held"]


def held_runs(repo: Path) -> list[RunRecord]:
    return [r for r in list_runs(repo) if r.state == "held"]


def run_event(rec: RunRecord, event: str, **extra) -> dict:
    return {
        "ts": time.time(), "event": event, "run_id": rec.run_id, "item_id": rec.item_id,
        "executor": rec.executor, "model": rec.model, "effort": rec.effort, "cls": rec.cls,
        "account": rec.account, "attempt": rec.attempt, "state": rec.state, "outcome": rec.outcome,
        **({"model_passed": rec.model_passed} if rec.model_passed else {}),
        **({"explore": True} if rec.explore else {}), **({"basis": rec.basis} if rec.basis else {}),
        **({"prompt_tokens_est": rec.prompt_tokens_est} if rec.prompt_tokens_est else {}),
        **({"prev_run": rec.prev_run} if rec.prev_run else {}),
        **({"lane": rec.lane} if rec.lane else {}), **({"reason": rec.reason} if rec.reason else {}),
        **({"resources": list(rec.resources)} if rec.resources else {}),
        "role": rec.role or "worker", **role_fields(rec), **extra,
    }


def attempt_event(rec: RunRecord) -> dict:
    wall_s = round(rec.ended - rec.started, 3) if rec.ended and rec.started else None
    return run_event(rec, "attempt", wall_s=wall_s, tokens=rec.usage_norm, cost_est=rec.cost_est, diff_stat=rec.diff_stat, window_share=rec.window_share)


def settle_attempt(repo: Path, rec: RunRecord) -> dict:
    entry = attempt_event(rec); append_log(repo, entry); return entry


def append_log(repo: Path, entry: dict) -> None:
    line = json.dumps({**entry, "v": entry.get("v", 2)}, ensure_ascii=False) + "\n"
    path = state_dir(repo) / "runs.jsonl"; created = not path.exists()
    with open(path, "a", encoding="utf-8") as f: f.write(line); f.flush(); os.fsync(f.fileno())
    if created: _fsync_dir(path.parent)
