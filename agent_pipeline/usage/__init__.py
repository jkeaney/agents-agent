"""Provider-independent usage reader registry."""
from dataclasses import dataclass
import importlib, logging, math, subprocess

from ..executors import PROVIDERS

logger = logging.getLogger(__name__)
BUILTIN_READERS = tuple(dict.fromkeys(
    provider.usage_reader for provider in PROVIDERS.values() if provider.usage_reader
)) + ("kimi",)

@dataclass(frozen=True)
class Reading:
    window: str; used: float | None; resets_at: float | None; source: str; estimate: bool
    tokens: int | None = None; requests: int | None = None

_readers, _windows, _shares, _stream_snapshots = {}, {}, {}, {}

def register(kind, reader, windows=None, *, shares=True, stream_snapshot=None):
    _readers[kind], _shares[kind] = reader, shares
    if stream_snapshot is not None: _stream_snapshots[kind] = stream_snapshot
    else: _stream_snapshots.pop(kind, None)
    if windows is not None: _windows[kind] = list(windows)
    else: _windows.pop(kind, None)

def _reader_name(kind):
    provider = PROVIDERS.get(kind)
    return provider.usage_reader if provider else kind


stream_snapshot = lambda kind, lines, now: fn(lines, now) if (fn := _stream_snapshots.get(_reader_name(kind))) else None
reports_shares = lambda kind: _shares.get(_reader_name(kind), True)
windows_for = lambda kind: list(windows) if (windows := _windows.get(_reader_name(kind))) is not None else None
has_reader = lambda kind: _reader_name(kind) in _readers
read = lambda account, kind, *, context: read_with_status(account, kind, context=context)[0]

def load_builtin():
    for kind in BUILTIN_READERS:
        mod_name = f"agent_pipeline.usage.{kind}"
        try: importlib.import_module(mod_name)
        except ModuleNotFoundError as e:
            if e.name != mod_name: logger.error("Failed to load usage reader %s: %s", mod_name, e); raise
        except Exception as e: logger.error("Failed to load usage reader %s: %s", mod_name, e); raise

def is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_finite_number(value) -> bool:
    return is_number(value) and math.isfinite(value)


def is_integer(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def run_usage_program(argv: list[str], *, timeout: float, env: dict) -> tuple[int, str]:
    """Run a provider's usage command to completion; kill its process group on timeout."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, start_new_session=True, env=env)
    try: out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        from .. import procs; procs.kill_group(proc.pid, proc); proc.communicate(); raise
    return proc.returncode, out


def _valid(r):
    return (isinstance(r, Reading) and isinstance(r.window, str)
            and (r.used is None or (is_finite_number(r.used) and 0 <= r.used <= 1))
            and all(v is None or (is_integer(v) and v >= 0) for v in (r.tokens, r.requests)))

def read_with_status(account, kind, *, context):
    if (reader := _readers.get(_reader_name(kind))) is None: return None, False
    try: return (None, False) if (rs := reader(account, context=context)) is None else ([r for r in rs if _valid(r)], False)
    except Exception: return None, True
