"""Executor definitions, stream parsing, limit-signal classification, and subprocess runner."""
from __future__ import annotations

import contextlib, json, os, re, shutil, subprocess
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import Callable, Iterable, NamedTuple, Protocol, TYPE_CHECKING

from . import procs

if TYPE_CHECKING:
    from .config import Config, ProfileCfg

PROFILE_PREFIX = "claude-"

AGY_PRINT_TIMEOUT_S = 5400
AGY_SETTINGS = '{"permissions":{"allow":["write_file(*)","command(*)"]}}'
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_RAW_LIMIT, LEAD_CHARS, MAX_LEAD_WORDS = 20000, 16, 1
ERROR_PREFIXES = ("agent executor error:", "Quota exhausted:", "Error:", "API Error")

_ALLOWED_STATUSES = ("allowed", "allowed_warning")
_CLAUDE_SESSION_LIMIT = re.compile(r"(?i)you[’']ve hit your session limit")


class Event(NamedTuple):
    kind: str; data: dict


@dataclass(frozen=True)
class ParsedResult:
    result_seen: bool; report: str; session_id: str | None; usage: dict; requests: int
    is_error: bool = False; raw: str = ""; requests_known: bool = True
    rate_limit_status: str | None = None; work_in_flight: bool | None = None


class Signal(NamedTuple):
    kind: str; reset_at_text: str | None; tz: str | None = None


def run_subprocess(argv: list[str], *, cwd: Path | str | None = None, env: dict[str, str] | None = None,
                   stdin=subprocess.DEVNULL, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run `argv` in a dedicated session, killing its whole process group on timeout."""
    proc = subprocess.Popen(argv, cwd=str(cwd) if cwd is not None else None, env=env, stdin=stdin,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        procs.kill_group(proc.pid, proc); proc.communicate(); raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _load(line: str) -> dict | None:
    line = line.strip()
    if not line.startswith("{"): return None
    try: data = json.loads(line)
    except ValueError: return None
    return data if isinstance(data, dict) else None


def parse_line(executor: str, line: str) -> Event | None:
    return _parse_line(_stream_format(executor), line)


def _parse_line(stream_format: str, line: str) -> Event | None:
    if (data := _load(line)) is None: return None
    if stream_format == "agy":
        if data.get("event") == "result" and isinstance(data.get("result"), dict): return Event("result", data["result"])
        if "type" not in data and "status" in data and "response" in data: return Event("result", data)
    return Event(t, data) if (t := data.get("type")) in ("result", "assistant") else Event("other", data)


_CODEX_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
_CLAUDE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_AGY_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "thinking_tokens", "total_tokens")


def _sum_usage(acc: dict | None, usage: dict, keys, previous=None) -> dict:
    out = dict(acc or {})
    for k in keys:
        v = usage.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            if previous is not None:
                prior = previous.get(k, 0); previous[k] = max(prior, v); v = previous[k] - prior
            out[k] = out.get(k, 0) + v
    return out


def _codex_usage(raw: dict | None) -> dict:
    if not raw: return {}
    out: dict = {}
    inp, cached = raw.get("input_tokens"), raw.get("cached_input_tokens")
    if inp is not None: out["input_tokens"] = max(0, inp - (cached or 0))
    if cached is not None: out["cache_read_input_tokens"] = cached
    for k in ("output_tokens", "reasoning_output_tokens"):
        if k in raw: out[k] = raw[k]
    return out


class _StreamExecutor(str):
    """A format name for supervisor framing that also carries the signal lookup key."""

    def __new__(cls, stream_format: str, provider_name: str):
        label = super().__new__(cls, stream_format)
        label.provider_name = provider_name
        return label


class _Acc:
    def __init__(self, executor: str):
        self.stream_format = _stream_format(executor)
        self.executor = (_StreamExecutor(self.stream_format, executor)
                         if executor in PROVIDERS and self.stream_format != executor else executor)
        self.result, self.assistants, self.session = None, 0, None
        self.raw: list[str] = []; self.rate_limit_status: str | None = None
        self.stream_usage: dict = {}; self.claude_messages: dict[str, dict] = {}
        self.cx_report, self.cx_usage, self.cx_done = "", None, False
        self.cx_turns, self.cx_failed, self.cx_open = 0, None, set()

    def feed(self, line: str) -> None:
        if self.stream_format == "codex": return self._feed_codex(line)
        if (ev := _parse_line(self.stream_format, line)) is None:
            if line.strip(): self.raw.append(line.rstrip("\n"))
            return
        if ev.kind == "result":
            err = (ev.data.get("status") != "SUCCESS") if self.stream_format == "agy" else bool(ev.data.get("is_error"))
            if not self._is_verdict(self.result) or err: self.result = ev.data
            self._take_session(ev.data)
        elif ev.kind == "assistant":
            self.assistants += 1; self._take_session(ev.data)
            msg = ev.data.get("message")
            if isinstance(content := (msg.get("content") if isinstance(msg, dict) else None), list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text" and isinstance(t := b.get("text"), str) and t.lstrip().startswith("[API Error:"):
                        self.raw.append(t.strip())
            if self.stream_format == "claude" and isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                mid = msg.get("id")
                prev = self.claude_messages.setdefault(mid, {}) if isinstance(mid, str) and mid else None
                self.stream_usage = _sum_usage(self.stream_usage, msg["usage"], _CLAUDE_KEYS, prev)
        elif self.stream_format == "agy" and ev.data.get("event") == "step_update":
            if isinstance(step := ev.data.get("step_update"), dict):
                self._take_session(step)
                if step.get("state") == "DONE" and isinstance(step.get("usage"), dict):
                    self.stream_usage = _sum_usage(self.stream_usage, step["usage"], _AGY_KEYS)
        elif ev.data.get("type") == "rate_limit_event":
            info = ev.data.get("rate_limit_info")
            st = info.get("status") if isinstance(info, dict) and isinstance(info.get("status"), str) and info.get("status") else "unknown"
            if self.rate_limit_status in (None, *_ALLOWED_STATUSES):
                self.rate_limit_status = st if st not in _ALLOWED_STATUSES else "allowed"
        elif ("type" not in ev.data or ev.data["type"] == "error" or ev.data.get("is_error")
              or (ev.data["type"] == "system" and ev.data.get("subtype") in ("api_error", "api_retry"))):
            self._take_session(ev.data)
            self.raw.append(json.dumps(ev.data, ensure_ascii=False))
        else:
            self._take_session(ev.data)

    def _feed_codex(self, line: str) -> None:
        if (data := _load(line)) is None:
            if line.strip(): self.raw.append(line.rstrip("\n"))
            return
        t = data.get("type")
        if t == "thread.started" and self.session is None and isinstance(tid := data.get("thread_id"), str) and tid:
            self.session = tid
        elif t == "turn.completed":
            self.cx_done = True; self.cx_turns += 1
            if isinstance(data.get("usage"), dict): self.cx_usage = _sum_usage(self.cx_usage, data["usage"], _CODEX_KEYS)
        elif t in ("turn.failed", "error"):
            msg = data.get("error", {}).get("message") if t == "turn.failed" and isinstance(data.get("error"), dict) else data.get("message")
            if isinstance(msg, str) and msg.strip():
                if t == "turn.failed": self.cx_failed = msg.strip()
                if not self.raw or self.raw[-1] != msg.strip(): self.raw.append(msg.strip())
            elif t == "turn.failed": self.cx_failed = "turn.failed"
        elif t in ("item.started", "item.completed") and isinstance(item := data.get("item"), dict):
            if item.get("type") == "command_execution":
                (self.cx_open.add if t == "item.started" else self.cx_open.discard)(item.get("id"))
            elif t == "item.completed" and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                self.cx_report = item["text"]

    def _take_session(self, data: dict) -> None:
        if self.session is None and isinstance(sid := data.get("conversation_id" if self.stream_format == "agy" else "session_id"), str) and sid:
            self.session = sid

    def _is_verdict(self, data: dict | None) -> bool:
        rep = data.get("response" if self.stream_format == "agy" else "result") if data else None
        parts = rep.lstrip().split(None, 1) if isinstance(rep, str) else []
        return bool(parts and parts[0] in ("APPROVE", "REJECT"))

    def parsed(self) -> ParsedResult:
        raw = "\n".join(self.raw)[-_RAW_LIMIT:]
        if self.stream_format == "codex":
            if not (self.cx_done or self.cx_failed):
                return ParsedResult(False, "", self.session, {}, 1, False, raw, requests_known=False)
            return ParsedResult(True, self.cx_report, self.session, _codex_usage(self.cx_usage),
                                self.cx_turns or 1, self.cx_failed is not None, raw, requests_known=False, work_in_flight=bool(self.cx_open))
        if (d := self.result) is None:
            return ParsedResult(False, "", self.session, self.stream_usage, self.assistants, False, raw,
                                requests_known=self.assistants > 0, rate_limit_status=self.rate_limit_status)
        agy = self.stream_format == "agy"
        rep = r if isinstance(r := d.get("response" if agy else "result"), str) else ""
        sid = d.get("conversation_id" if agy else "session_id")
        usage, turns = d.get("usage"), d.get("num_turns")
        turns = turns if isinstance(turns, int) and turns > 0 else 0
        is_err = (d.get("status") != "SUCCESS") if agy else bool(d.get("is_error"))
        err_msg = d.get("error", {}).get("message") if isinstance(d.get("error"), dict) else None
        if is_err and isinstance(err_msg, str) and err_msg.strip() and err_msg not in rep:
            rep = f"{rep}\n{err_msg}".strip()
        counted = (turns or self.assistants) if self.stream_format == "qwen" else (self.assistants or turns)
        return ParsedResult(True, rep, sid if isinstance(sid, str) else self.session,
                            usage if isinstance(usage, dict) and usage else self.stream_usage,
                            counted or 1, is_err, raw, requests_known=bool(counted), rate_limit_status=self.rate_limit_status)


def parse_stream(executor: str, lines: Iterable[str]) -> ParsedResult:
    lines, acc = list(lines), _Acc(executor)
    for ln in lines: acc.feed(ln)
    if acc.result is None and acc.stream_format == "agy":
        whole = _Acc(executor); whole.feed("".join(x.rstrip("\n") for x in lines))
        if whole.result is not None: return whole.parsed()
    return acc.parsed()


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_CODEX_DATED = re.compile(r"(?P<mon>[A-Za-z]{3})[A-Za-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:(?P<year>\d{4}),?\s+)?(?P<hour>\d{1,2}):(?P<min>\d{2})\s*(?P<ap>[AaPp])\.?[Mm]")


def _codex_dated_reset(text: str, now: datetime | None = None) -> str | None:
    if not (m := _CODEX_DATED.search(text)) or m.group("mon").lower() not in _MONTHS: return None
    hr, mn = int(m.group("hour")), int(m.group("min"))
    if not (1 <= hr <= 12 and mn < 60): return None
    hr, now = hr % 12 + (12 if m.group("ap").lower() == "p" else 0), now or datetime.now()
    mon, day = _MONTHS.index(m.group("mon").lower()) + 1, int(m.group("day"))
    try:
        yr = int(m.group("year") or now.year)
        when = datetime(yr, mon, day, hr, mn)
        if m.group("year") is None and when < now: when = datetime(yr + 1, mon, day, hr, mn)
    except ValueError: return None
    return when.astimezone().isoformat(timespec="minutes")


def stream_error_signal(executor: str, line: str, signals: dict[str, re.Pattern] | None = None) -> str | None:
    """Return 'auth' or 'quota' if `line` is a structured error event matching fatal signals."""
    if (data := _load(line)) is None: return None
    t, sub = data.get("type"), data.get("subtype")
    if not ((t == "system" and sub in ("api_error", "api_retry")) or t == "error"): return None
    if t == "system" and sub == "api_retry":
        status, err = data.get("error_status"), data.get("error")
        if status in (401, 403) or err == "authentication_error": return "auth"
        if status == 429 and err == "rate_limit": return "quota"
    payload = data.get("error") if data.get("error") is not None else data.get("message")
    if payload is None: return None
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    if isinstance(executor, _StreamExecutor):
        executor = executor.provider_name
    provider = PROVIDERS.get(executor) or (PROVIDERS["claude"] if executor.startswith(PROFILE_PREFIX) else None)
    rx = signals or (provider.compiled_signals if provider else None)
    if not rx: return None
    if rx["auth"].search(text): return "auth"
    if rx["quota"].search(text): return "quota"
    return None


def classify(executor: str, exit_code: int | None, stderr: str, parsed: ParsedResult,
             signals: dict[str, re.Pattern] | None = None) -> Signal:
    clean_exit = exit_code in (0, None)
    clean = clean_exit and parsed.result_seen and not parsed.is_error
    report = parsed.report or ""
    parts = [stderr or "", parsed.raw or ""] + ([report] if not clean else [])
    provider = PROVIDERS.get(executor)
    stream_format = provider.stream_format if provider else executor
    text, rx = "\n".join(parts), signals or PROVIDERS[executor].compiled_signals

    def _quota(src: str) -> Signal:
        if not (m := rx["reset"].search(src)): return Signal("quota", None)
        rst = _codex_dated_reset(m.group("reset")) or m.group("reset") if stream_format == "codex" else m.group("reset")
        return Signal("quota", rst, m.groupdict().get("tz"))

    def _unconfirmed(src: str) -> bool:
        if not provider or stream_format != "claude" or not _CLAUDE_SESSION_LIMIT.search(src): return False
        if parsed.rate_limit_status is None: return clean_exit
        return parsed.rate_limit_status == "allowed" and not provider.compiled_signals["quota"].search(_CLAUDE_SESSION_LIMIT.sub("", src))

    if rx["auth"].search(text): return Signal("auth", None)
    if rx["quota"].search(text) and not _unconfirmed(text): return _quota(text)
    if not clean and parsed.raw:
        for ln in parsed.raw.splitlines():
            if (kind := stream_error_signal(executor, ln, signals=rx)) == "auth": return Signal("auth", None)
            if kind == "quota": return _quota(text)
    if clean and (m := rx["quota"].search(rep := report.strip())) and (
        rep.startswith(ERROR_PREFIXES) or (m.start() < LEAD_CHARS and len(rep[:m.start()].split()) <= MAX_LEAD_WORDS)
    ) and not _unconfirmed(report):
        return _quota("\n".join((report, *parts)))
    if not clean and "busy" in rx and rx["busy"].search(text): return Signal("busy", None)
    return Signal("ok", None) if clean else Signal("error", None)


class _Argv(Protocol):
    def __call__(self, model: str, brief_path: Path, cfg: Config, effort: str | None = None, *, cwd: Path | None = None) -> list[str]: ...


@dataclass(frozen=True)
class ExecSpec:
    account: str; max_concurrent: int; argv: _Argv; env: Callable[[Config], dict[str, str | None]]
    keep_env: tuple[str, ...] = (); scrub: bool = True; profile: ProfileCfg | None = None; prompt_via: str = "stdin"


ARGV_PROMPT_MAX_BYTES = 100_000
CREDENTIAL_PATTERNS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "CREDENTIAL")
_INSTALLED: dict[str, bool] = {}


def check_argv_prompt_size(spec: ExecSpec, brief_path: Path) -> None:
    if spec.prompt_via == "argv" and (n := Path(brief_path).stat().st_size) > ARGV_PROMPT_MAX_BYTES:
        raise ValueError(f"prompt too large for command line ({n} bytes)")


@contextlib.contextmanager
def open_prompt_stdin(spec: ExecSpec, brief_path: Path):
    if spec.prompt_via == "stdin":
        with open(brief_path, "rb") as fh: yield fh
        return
    if spec.prompt_via != "argv": raise ValueError(f"unknown prompt_via {spec.prompt_via!r}")
    check_argv_prompt_size(spec, brief_path)
    yield subprocess.DEVNULL


def scrub_env(env: dict[str, str], keep: Iterable[str] = ()) -> tuple[dict[str, str], list[str]]:
    ks = [k.upper() for k in keep]
    exact, prefixes = {k for k in ks if not k.endswith("*")}, tuple(k[:-1] for k in ks if k.endswith("*"))
    clean, removed = {}, []
    for name, val in env.items():
        up = name.upper()
        if up not in exact and not up.startswith("GIT_CONFIG_KEY_") and not (prefixes and up.startswith(prefixes)) and any(p in up for p in CREDENTIAL_PATTERNS):
            removed.append(name)
        else: clean[name] = val
    return clean, sorted(removed)


build_env = lambda spec, env, cfg: (dict(env), []) if not spec.scrub else scrub_env(env, (*spec.keep_env, *cfg.keep_env))
_binary = lambda name: os.environ.get(f"AP_EXECUTOR_{name.upper()}") or name
CODEX_SANDBOXES = ("workspace-write", "danger-full-access")
CODEX_SANDBOX_FILE = Path("/etc/agents-agent/codex-sandbox")


def codex_sandbox() -> str:
    """Resolve the launcher override, system policy, or workspace-write default."""
    source = "AP_CODEX_SANDBOX"
    value = os.environ.get(source)
    if not value:
        source = str(CODEX_SANDBOX_FILE)
        try:
            value = CODEX_SANDBOX_FILE.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return CODEX_SANDBOXES[0]
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Cannot read Codex sandbox policy at {source}") from exc
    if value not in CODEX_SANDBOXES:
        raise ValueError(f"{source} must be {CODEX_SANDBOXES[0]} or {CODEX_SANDBOXES[1]}")
    return value


def program_installed(program: str) -> bool:
    provider = PROVIDERS.get(program)
    binary = _binary(provider.program if provider else program)
    return _INSTALLED.setdefault(binary, shutil.which(binary) is not None)


def program_of(name: str, cfg: Config) -> str:
    if name.startswith(PROFILE_PREFIX) and name[len(PROFILE_PREFIX):] in cfg.profiles:
        name = "claude"
    return provider.program if (provider := PROVIDERS.get(name)) else name


CLAUDE_KEEP_ENV = (
    "ANTHROPIC_*", "CLAUDE_CODE_*", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK", "GOOGLE_APPLICATION_CREDENTIALS", "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN", "AWS_SHARED_CREDENTIALS_FILE",
)
@dataclass(frozen=True)
class Provider:
    program: str
    argv_template: tuple[str, ...]
    stream_format: str
    signals: dict[str, str]
    effort_flag: tuple[str, ...] = ()
    default_effort: str | None = None
    effort_in_model: bool = False
    token_shape: str = "standard"
    auth_command: tuple[str, ...] = ()
    auth_format: str = "exit"
    usage_reader: str | None = None
    enabled_by_default: bool = False
    prompt_via: str = "stdin"
    keep_env: tuple[str, ...] = ()
    unset_env: tuple[str, ...] = ()
    max_concurrent: int = 2
    model_source: str = "GET /v1/models"
    model_probe: str | None = None
    model_probe_args: tuple[str, ...] = ()
    model_probe_timeout: float = 5.0
    model_probe_reason: str = "no way to ask this executor"
    model_id_style: str = "exact"
    models_dev_providers: tuple[str, ...] = ()
    models_dev_prefix: str = ""

    @cached_property
    def compiled_signals(self) -> dict[str, re.Pattern]:
        return {kind: re.compile(pattern) for kind, pattern in self.signals.items()}

    def argv(self, model: str, brief_path: Path, cfg: Config, effort: str | None = None,
             *, cwd: Path | None = None) -> list[str]:
        flag_effort = effort
        if self.effort_in_model:
            base, _, suffix = model.rpartition("-")
            if base and suffix in _EFFORTS:
                model = base
            else:
                suffix = self.default_effort
            if effort:
                model, flag_effort = f"{model}-{effort}", None
            else:
                flag_effort = suffix

        argv = [_binary(self.program)]
        for arg in self.argv_template:
            if arg == "{model}":
                argv.append(model)
            elif arg == "{sandbox}":
                argv.append(codex_sandbox())
            elif arg == "{prompt}":
                argv.append(Path(brief_path).read_text())
            elif arg == "{effort}":
                if flag_effort:
                    argv.extend(part.replace("{effort}", flag_effort) for part in self.effort_flag)
            elif arg == "{mcp}":
                if (cwd / ".mcp.json").is_file():
                    argv.extend(("--mcp-config", ".mcp.json"))
            elif arg == "{agent}":
                if cfg.claude_agent:
                    argv.extend(("--agent", cfg.claude_agent))
            else:
                argv.append(arg)
        return argv

    def spec(self, account: str) -> ExecSpec:
        return ExecSpec(account, self.max_concurrent, self.argv, lambda _cfg: dict.fromkeys(self.unset_env),
                        keep_env=self.keep_env, prompt_via=self.prompt_via)


PROVIDERS: dict[str, Provider] = {
    "qwen": Provider(
        program="qwen", stream_format="qwen", token_shape="qwen", usage_reader="qwen",
        argv_template=("-m", "{model}", "-o", "stream-json", "--approval-mode", "yolo", "--input-format", "text"),
        enabled_by_default=True, unset_env=("QWEN_CODE_UNATTENDED_RETRY",),
        model_source="qwen CLI", model_probe_reason="no listing the qwen CLI offers",
        signals={
            "quota": r"(?i)(used up your (weekly )?credits|insufficient_quota|free allocated quota exceeded|Quota exhausted:|Qwen OAuth quota exceeded)",
            "auth": r"(?i)(login credentials are no longer valid|run /auth)",
            "reset": r'(?:expected to reset in |"reset_at"\s*:\s*")(?P<reset>\d+ days?(?: and \d+ hours?)?|\d+ hours?(?: and \d+ minutes?)?|\d+ minutes?|\d{4}-\d\d-\d\dT[^"\s]+)',
            "busy": r"(?i)(\b(?:429|503|529)\b[^\n]*(?:capacity|overloaded)|(?:capacity|overloaded)[^\n]*\b(?:429|503|529)\b)",
        },
    ),
    "agy": Provider(
        program="agy", stream_format="agy", usage_reader="agy",
        argv_template=("-p", "{prompt}", "--model", "{model}", "{effort}", "--mode", "accept-edits",
                       "--print-timeout", f"{AGY_PRINT_TIMEOUT_S}s", "--output-format", "json", "--settings", AGY_SETTINGS),
        effort_flag=("--effort", "{effort}"), default_effort="medium", effort_in_model=True,
        auth_command=("-p", "/usage"), auth_format="usage",
        enabled_by_default=True, prompt_via="argv",
        model_source="agy models", model_probe="tab", model_probe_args=("models",), model_probe_timeout=15.0,
        model_id_style="effort_suffix", models_dev_providers=("google",),
        signals={
            "quota": r"(RESOURCE_EXHAUSTED|Individual quota reached|Resource has been exhausted)",
            "auth": r"(?i)(UNAUTHENTICATED|not logged in|run /login)",
            "reset": r"Resets in (?P<reset>(?:\d+[dhms])+)",
            "busy": r"(MODEL_CAPACITY_EXHAUSTED|exhausted your capacity on this model)",
        },
    ),
    "claude": Provider(
        program="claude", stream_format="claude", usage_reader="claude",
        argv_template=("-p", "--model", "{model}", "--output-format", "stream-json", "--verbose",
                       "--permission-mode", "bypassPermissions", "--setting-sources", "project,local",
                       "--strict-mcp-config", "{mcp}", "{effort}", "{agent}"),
        effort_flag=("--effort", "{effort}"), default_effort="medium",
        auth_command=("auth", "status"), auth_format="logged_in",
        enabled_by_default=True, keep_env=CLAUDE_KEEP_ENV,
        model_source="models.dev (may lag)", model_probe="models.dev", model_id_style="dated",
        models_dev_providers=("anthropic",), models_dev_prefix="claude-",
        signals={
            "quota": r"(?i)you[’']ve (?:hit|reached) your (?:(?:session|daily|weekly|monthly|opus|sonnet) )?(?:usage )?limit|usage limit reached|exceeded_current_quota_error",
            "auth": r"(?i)(invalid api key|run /login|authentication_error|oauth token has expired)",
            "reset": r'''(?:resets|will reset at) (?P<reset>[^()"\\\n]+?)\s*(?:\((?P<tz>[A-Za-z_]+/[A-Za-z_]+)\)|["\\\n]|$)''',
            "busy": r"overloaded_error",
        },
    ),
    "codex": Provider(
        program="codex", stream_format="codex", usage_reader="codex",
        argv_template=("exec", "--json", "--sandbox", "{sandbox}", "-C", ".", "-m", "{model}", "{effort}", "-"),
        effort_flag=("-c", "model_reasoning_effort={effort}"), default_effort="medium",
        auth_command=("login", "status"), auth_format="login_status",
        model_source="codex debug models", model_probe="json", model_probe_args=("debug", "models"),
        models_dev_providers=("openai",),
        signals={
            "quota": r"You[’']ve hit your usage limit",
            "auth": r"(?i)(not logged in|codex login|invalid api key|incorrect api key|refresh token (?:was )?(?:expired|revoked|reused))",
            "reset": r'''try again at (?P<reset>[^"\\\n]+?)\.?(?:["\\\n]|$)''',
        },
    ),
}
SIGNALS = {name: provider.signals for name, provider in PROVIDERS.items()}
DEFAULT_EFFORT = {name: provider.default_effort for name, provider in PROVIDERS.items() if provider.default_effort}
EXECUTORS = {name: provider.spec(name) for name, provider in PROVIDERS.items()}


def _stream_format(executor: str) -> str:
    if provider := PROVIDERS.get(executor):
        return provider.stream_format
    return "claude" if executor.startswith(PROFILE_PREFIX) else executor


PROFILE_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
PROFILE_ACCESS_VARS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
                       "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_PROJECT_ID", "ANTHROPIC_CUSTOM_HEADERS")
PROFILE_UNSET_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_")
PROFILE_MODEL_VARS = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                      "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL")

_profile_model = lambda p, model: model if model and (not p.models or model in p.models) else p.model
def default_effort_for(executor: str) -> str:
    provider = PROVIDERS.get(executor) or (PROVIDERS["claude"] if executor.startswith(PROFILE_PREFIX) else None)
    return (provider.default_effort or "none") if provider else "none"


def profile_spec(p: ProfileCfg) -> ExecSpec:
    return ExecSpec(p.account, p.max_concurrent,
                    lambda m, bp, cfg, eff=None, *, cwd: PROVIDERS["claude"].argv(_profile_model(p, m), bp, cfg, eff, cwd=cwd),
                    lambda _c: {}, keep_env=(p.key_env,), profile=p, prompt_via="stdin")


def spec_for(name: str, cfg: Config) -> ExecSpec:
    if provider := PROVIDERS.get(name): return provider.spec(name)
    if name.startswith(PROFILE_PREFIX) and (p := cfg.profiles.get(name[len(PROFILE_PREFIX):])) is not None:
        return profile_spec(p)
    raise KeyError(name)


def profile_env(p: ProfileCfg, env: dict[str, str], config_dir: Path, model: str | None = None) -> dict[str, str | None]:
    out: dict[str, str | None] = {k: None for k in (*PROFILE_KEY_VARS, *PROFILE_ACCESS_VARS)}
    for name in env:
        if name.upper().startswith(PROFILE_UNSET_PREFIXES): out[name] = None
    if key := env.get(p.key_env): out[p.key_as] = key
    sel = _profile_model(p, model)
    out.update({var: sel for var in PROFILE_MODEL_VARS})
    out.update({"ANTHROPIC_BASE_URL": p.base_url, "ANTHROPIC_SMALL_FAST_MODEL": p.small_model or sel, "CLAUDE_CONFIG_DIR": str(config_dir)})
    return out


profile_key_missing = lambda p, env=None: not (os.environ if env is None else env).get(p.key_env)
profile_config_dir = lambda state, p: Path(state) / "profiles" / p.name / "claude-config"
profile_signals = lambda p: {**PROVIDERS["claude"].compiled_signals, **{k: re.compile(rx) for k, rx in p.signals.items()}}
