"""Per-project config loader for `.agent-pipeline.toml`, layered over `accounts.toml`."""
from __future__ import annotations

import os, re, shlex, sys, tomllib
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from difflib import get_close_matches
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .executors import PROFILE_PREFIX, PROVIDERS

CONFIG_NAME = CONFIG_FILENAME = ".agent-pipeline.toml"
CURRENT_SCHEMA, DEFAULT_LOCK_WAIT_S = 2, 30.0
EXECUTOR_NAMES = PROVIDERS.keys()
DEFAULT_EXECUTORS = tuple(name for name, provider in PROVIDERS.items() if provider.enabled_by_default)
TASK_CLASSES = ("small", "medium", "large")
TASK_CLASS_ALIASES = {"light": "small", "standard": "medium", "heavy": "large"}
LENS_CLASSES = ("light", "standard", "heavy", *TASK_CLASSES)


def normalize_task_class(value: str | None, default: str = "medium") -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return TASK_CLASS_ALIASES.get(default, default)
    return TASK_CLASS_ALIASES.get(raw, raw)
CLASS_DEADLINES = {"small": 900, "medium": 2700, "large": 5400, "light": 900, "standard": 2700, "heavy": 5400}
DEFAULT_TOKEN_CEILINGS = {"small": 2_000_000, "medium": 5_000_000, "large": 10_000_000, "light": 2_000_000, "standard": 5_000_000, "heavy": 10_000_000}
DEFAULT_MINUTE_CEILINGS = {"small": 10, "medium": 20, "large": 30, "light": 10, "standard": 20, "heavy": 30}
PROFILE_KEY_AS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
_PROFILE_NAME, _ENV_NAME, _PLACEHOLDER = re.compile(r"[a-z0-9][a-z0-9_-]*"), re.compile(r"[A-Za-z_][A-Za-z0-9_]*"), re.compile(r"\{(\w+)\}")
RESOURCE_NAME = re.compile(r"[a-z0-9_-]{1,32}")


class ConfigError(Exception):
    code = 1


class _ProjectSchemaError(ConfigError):
    code = 2


@dataclass(frozen=True)
class QuotaCfg:
    windows: list[str] = field(default_factory=lambda: ["5h", "weekly"])
    limits: dict[str, int | None] = field(default_factory=dict)
    reserve_for_orchestrator: bool = False; reserve_at: float = 0.8


@dataclass(frozen=True)
class AccountCfg:
    plan: str | None = None; enabled: bool | None = None


@dataclass(frozen=True)
class ProfileCfg:
    name: str; base_url: str; key_env: str; key_as: str; model: str; account: str
    models: list[str] = field(default_factory=list)
    small_model: str | None = None; context_tokens: int | None = None; effort: str | None = None
    max_concurrent: int = 1; signals: dict[str, str] = field(default_factory=dict); reader: str | None = None
    @property
    def executor(self) -> str: return PROFILE_PREFIX + self.name


@dataclass(frozen=True)
class ModelsCfg:
    allow_metered: bool | list[str] = False; disabled: list[str] = field(default_factory=list)
    enabled: list[str] = field(default_factory=list); default_class: str = "medium"


@dataclass(frozen=True)
class LimitsCfg:
    max_parallel: int = 3; quota_backoff_s: float = 600.0; lock_wait_s: float = DEFAULT_LOCK_WAIT_S
    token_ceilings: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_TOKEN_CEILINGS))
    minute_ceilings: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MINUTE_CEILINGS))
    resources: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectCfg:
    trunk: str = "main"; gate: str | None = None
    never_send: list[str] = field(default_factory=list); worktree_setup: str | None = None
    gate_written: list[str] = field(default_factory=list)
    never_send_mode: str = "sparse"
    require_scope: bool = False
    profile: str | None = None


@dataclass(frozen=True)
class RolesCfg:
    orchestrator: str | None = None; workers: list[str] | None = None; reviewers: list[str] | None = None


@dataclass(frozen=True)
class Config:
    accounts: dict[str, AccountCfg] = field(default_factory=dict)
    models: ModelsCfg = field(default_factory=ModelsCfg)
    limits: LimitsCfg = field(default_factory=LimitsCfg)
    project: ProjectCfg = field(default_factory=ProjectCfg)
    enabled_executors: list[str] = field(default_factory=lambda: list(DEFAULT_EXECUTORS))
    keep_env: list[str] = field(default_factory=list); claude_agent: str | None = None
    profiles: dict[str, ProfileCfg] = field(default_factory=dict); quota: dict[str, QuotaCfg] = field(default_factory=dict)
    report_timezone: str | None = None; schema: int = CURRENT_SCHEMA
    roles: RolesCfg = field(default_factory=RolesCfg)
    @property
    def trunk(self) -> str: return self.project.trunk
    @property
    def gate_land(self) -> str | None: return self.project.gate
    @property
    def never_send(self) -> list[str]: return self.project.never_send
    @property
    def gate_written(self) -> list[str]: return self.project.gate_written
    @property
    def worktree_setup(self) -> str | None: return self.project.worktree_setup
    @property
    def worktree_build(self) -> str | None: return None
    @property
    def wip(self) -> int: return self.limits.max_parallel
    @property
    def disabled_models(self) -> list[str]: return self.models.disabled
    @property
    def enable_models(self) -> tuple[str, ...]: return tuple(self.models.enabled)
    @property
    def allow_metered(self) -> bool | list[str]: return self.models.allow_metered
    @property
    def token_ceilings(self) -> dict[str, int]: return self.limits.token_ceilings
    @property
    def minute_ceilings(self) -> dict[str, int]: return self.limits.minute_ceilings
    @property
    def lock_wait_s(self) -> float: return self.limits.lock_wait_s


PipelineConfig = Config


def _table(data: dict, name: str) -> dict:
    if not isinstance(val := data.get(name, {}), dict): raise ConfigError(f"[{name}] must be a table")
    return val


_PROJECT_KEYS = {
    "accounts": ("enabled", "keep_env", "claude_agent"),
    "models": ("allow_metered", "enabled", "disabled", "default_class"),
    "limits": ("max_parallel", "quota_backoff_s", "lock_wait_s", "resources",
               *(f"{unit}_{cls}" for unit in ("tokens", "minutes") for cls in DEFAULT_TOKEN_CEILINGS)),
    "project": ("trunk", "gate", "never_send", "never_send_mode", "gate_written", "worktree_setup", "require_scope", "profile"),
    "quota": ("windows", "limits", "reserve_for_orchestrator", "reserve_at"),
    "roles": ("orchestrator", "workers", "reviewers"),
    "profiles": ("base_url", "key_env", "key_as", "model", "account", "models", "small_model",
                 "context_tokens", "effort", "max_concurrent", "signals", "reader"),
}
_LEGACY_SECTIONS = {
    "executors": "[executors] enabled → [accounts] enabled, [executors] keep_env → [accounts] keep_env, "
                 "[executors] claude_agent → [accounts] claude_agent, [executors] disabled_models → [models] disabled",
    "git": "[git] trunk → [project] trunk",
    "gate": "[gate] land → [project] gate",
    "policy": "[policy] wip → [limits] max_parallel, [policy] lock_wait_s → [limits] lock_wait_s, "
              "[policy] never_send → [project] never_send",
    "worktree": "[worktree] setup → [project] worktree_setup",
}
_REMOVED_SECTIONS = {"backlog", "verify", "review", "hooks", "routing"}
_LEGACY_KEYS = {
    "models.enable": "[models] enabled",
    "models.disable": "[models] disabled",
    "limits.wip": "[limits] max_parallel",
}


def _unknown_key(key: str, allowed: tuple[str, ...], section: str = "") -> _ProjectSchemaError:
    name = f"{section}.{key}" if section else key
    matches = get_close_matches(key, allowed, n=1)
    hint = f"; did you mean {matches[0]!r}?" if matches else ""
    if name in _LEGACY_KEYS:
        hint = f"; use {_LEGACY_KEYS[name]}"
    return _ProjectSchemaError(f"unknown config key {name!r}{hint}")


def _check_keys(table: dict, allowed: tuple[str, ...], section: str) -> None:
    for key in table:
        if key not in allowed:
            raise _unknown_key(key, allowed, section)


def _validate_project(data: dict) -> None:
    for section, value in data.items():
        if section == "schema":
            if type(value) is not int:
                raise _ProjectSchemaError("schema must be an integer")
            continue
        if section in _LEGACY_SECTIONS:
            raise _ProjectSchemaError(f"[{section}] is retired; migrate {_LEGACY_SECTIONS[section]}")
        if section in _REMOVED_SECTIONS:
            raise _ProjectSchemaError(f"[{section}] was removed")
        if section not in _PROJECT_KEYS:
            raise _unknown_key(section, ("schema", *_PROJECT_KEYS))
        if not isinstance(value, dict):
            raise _ProjectSchemaError(f"[{section}] must be a table")

        allowed = _PROJECT_KEYS[section]
        if section in ("quota", "profiles"):
            # Account and profile names are user-defined, as are limits and signals map keys.
            for name, settings in value.items():
                where = f"{section}.{name}"
                if not isinstance(settings, dict):
                    raise _ProjectSchemaError(f"[{where}] must be a table")
                _check_keys(settings, allowed, where)
        elif section == "accounts":
            for key, account in value.items():
                if key in allowed:
                    continue
                if not isinstance(account, dict):
                    raise _unknown_key(key, allowed, section)
                if "enabled" in account:
                    raise _ProjectSchemaError(f"accounts.{key}.enabled is retired; use [accounts] enabled")
                _check_keys(account, ("plan",), f"accounts.{key}")
        else:
            _check_keys(value, allowed, section)


def _str_list(val, key: str) -> list[str]:
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val): raise ConfigError(f"{key} must be a list of strings")
    return list(val)


def _pos_int(val, key: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0: raise ConfigError(f"{key} must be a positive integer, got {val!r}")
    return val


def _resources(val) -> dict[str, int]:
    """`[limits.resources]`: per-repository named concurrency caps, `name = <positive int>`."""
    if not isinstance(val, dict): raise _ProjectSchemaError("[limits.resources] must be a table of name = positive integer")
    for name in val:
        if not RESOURCE_NAME.fullmatch(name): raise _ProjectSchemaError(f"limits.resources: invalid resource name {name!r} (use [a-z0-9_-]{{1,32}})")
    return {name: _pos_int(cap, f"limits.resources.{name}") for name, cap in val.items()}


def user_accounts_path() -> Path:
    return (Path(h) if (h := os.environ.get("AP_STATE_HOME")) else Path.home() / ".local" / "state" / "agent-pipeline") / "accounts.toml"


def resolve_report_zone(configured: str | None = None) -> tzinfo:
    for cand in (configured, os.environ.get("TZ", "").strip().removeprefix(":")):
        if cand:
            try: return ZoneInfo(cand)
            except (ZoneInfoNotFoundError, ValueError, KeyError):
                if cand == configured: raise ConfigError(f"report.timezone: unknown timezone {cand!r}") from None
    return datetime.now().astimezone().tzinfo


def _layer(project: dict, user: dict) -> dict:
    return {k: (_layer(project[k], user[k]) if k in project and k in user and isinstance(project[k], dict) and isinstance(user[k], dict) else project.get(k, user.get(k)))
            for k in (*project, *(k for k in user if k not in project))}


def _read_toml(path: Path, *, missing_ok: bool = False) -> dict:
    try:
        with open(path, "rb") as fh: return tomllib.load(fh)
    except FileNotFoundError:
        if missing_ok: return {}
        raise ConfigError(f"config not found: {path}") from None
    except tomllib.TOMLDecodeError as exc: raise ConfigError(f"{path}: invalid TOML: {exc}") from None
    except (UnicodeDecodeError, OSError) as exc: raise ConfigError(f"{path}: cannot read: {exc}") from None


def _parse_accounts(table: dict) -> dict[str, AccountCfg]:
    out = {}
    for acct, a in table.items():
        if not isinstance(a, dict): continue
        if (plan := a.get("plan")) is not None and not isinstance(plan, str): raise ConfigError(f"accounts.{acct}.plan must be a string")
        if (en := a.get("enabled")) is not None and not isinstance(en, bool): raise ConfigError(f"accounts.{acct}.enabled must be a boolean")
        out[acct] = AccountCfg(plan=plan, enabled=en)
    return out


def _parse_quota(table: dict) -> dict[str, QuotaCfg]:
    from .quota import DEFAULT_WINDOWS
    quota = {}
    for acct, q in table.items():
        if not isinstance(q, dict): raise ConfigError(f"[quota.{acct}] must be a table")
        ra = q.get("reserve_at", 0.8)
        if isinstance(ra, bool) or not isinstance(ra, (int, float)) or not 0 < ra <= 1: raise ConfigError(f"quota.{acct}.reserve_at must be in (0, 1]")
        limits = q.get("limits", {})
        if not isinstance(limits, dict) or any(type(v) is not int for v in limits.values()): raise ConfigError(f"quota.{acct}.limits values must be integers")
        quota[acct] = QuotaCfg(_str_list(q.get("windows", DEFAULT_WINDOWS), f"quota.{acct}.windows"), dict(limits), bool(q.get("reserve_for_orchestrator", False)), float(ra))
    return quota


def _parse_profiles(table: dict) -> dict[str, ProfileCfg]:
    profiles = {}
    for name, p in table.items():
        where = f"profiles.{name}"
        if not isinstance(name, str) or not _PROFILE_NAME.fullmatch(name) or not isinstance(p, dict): raise ConfigError(f"[{where}] invalid")
        for k in ("base_url", "key_env", "key_as", "model"):
            if not isinstance(p.get(k), str) or not p[k]: raise ConfigError(f"{where}.{k} must be a non-empty string")
        if not _ENV_NAME.fullmatch(p["key_env"]) or p["key_env"].upper().startswith(("ANTHROPIC_", "CLAUDE_")): raise ConfigError(f"{where}.key_env invalid")
        if p["key_as"] not in PROFILE_KEY_AS: raise ConfigError(f"{where}.key_as must be one of {PROFILE_KEY_AS}")
        if "models" in p:
            if p["model"] not in (models := _str_list(p["models"], f"{where}.models")): raise ConfigError(f"{where}.models must include {p['model']!r}")
        else:
            models = []
        if not isinstance(signals := p.get("signals", {}), dict): raise ConfigError(f"{where}.signals must be a table")
        if (reader := p.get("reader")) is not None:
            from . import usage
            if not isinstance(reader, str) or (reader not in usage.BUILTIN_READERS and not usage.has_reader(reader)):
                raise ConfigError(f"{where}.reader unknown: {reader!r}")
        profiles[name] = ProfileCfg(name, p["base_url"], p["key_env"], p["key_as"], p["model"], p.get("account", PROFILE_PREFIX + name),
                                    models, p.get("small_model"), p.get("context_tokens"), p.get("effort"), p.get("max_concurrent", 1), dict(signals), reader)
    return profiles


def _lock_wait_s(val) -> float:
    if val is None:
        if not (raw := os.environ.get("AP_LOCK_WAIT_DEFAULT_S", "").strip()): return DEFAULT_LOCK_WAIT_S
        try: val = float(raw)
        except ValueError: raise ConfigError(f"AP_LOCK_WAIT_DEFAULT_S invalid: {raw!r}") from None
    if type(val) not in (int, float) or not 0 <= val <= sys.float_info.max: raise ConfigError(f"lock_wait_s invalid: {val!r}")
    return float(val)


def load_lock_wait_s(repo: Path) -> float:
    data = _read_toml(Path(repo) / CONFIG_NAME, missing_ok=True)
    limits = data.get("limits")
    return _lock_wait_s(limits.get("lock_wait_s") if isinstance(limits, dict) else None)


def load_config(repo: Path, *, allow_missing: bool = False) -> Config:
    repo = Path(repo)
    data = _read_toml(repo / CONFIG_NAME, missing_ok=allow_missing)
    _validate_project(data)
    u_data = _read_toml(user_accounts_path(), missing_ok=True)
    acct_tbl, models_tbl, limits_tbl, proj_tbl = (_table(data, k) for k in ("accounts", "models", "limits", "project"))
    profiles = _parse_profiles(_table(data, "profiles"))
    accounts = _parse_accounts(_layer(acct_tbl, _table(u_data, "accounts")))
    quota_tbl = _layer(_table(data, "quota"), _table(u_data, "quota"))
    roles_tbl = _table(data, "roles")
    if (orch := roles_tbl.get("orchestrator")) is not None:
        if not isinstance(orch, str): raise ConfigError("roles.orchestrator must be a string")
        if not isinstance(acct_q := quota_tbl.get(orch, {}), dict): raise ConfigError(f"[quota.{orch}] must be a table")
        if "reserve_for_orchestrator" not in acct_q: quota_tbl[orch] = {**acct_q, "reserve_for_orchestrator": True}
    quota = _parse_quota(quota_tbl)
    roles_cfg = RolesCfg(orch, *(_str_list(roles_tbl[k], f"roles.{k}") if k in roles_tbl else None for k in ("workers", "reviewers")))
    known = [*EXECUTOR_NAMES, *(p.executor for p in profiles.values())]
    if "enabled" in acct_tbl:
        enabled = _str_list(acct_tbl["enabled"], "accounts.enabled")
    else:
        enabled = list(DEFAULT_EXECUTORS)
        for name, ac in accounts.items():
            if name in known and ac.enabled is True and name not in enabled: enabled.append(name)
            elif name in known and ac.enabled is False and name in enabled: enabled.remove(name)
    if bad := [n for n in enabled if n not in known]: raise ConfigError(f"unknown enabled executor(s): {bad}")
    if (default_cls := models_tbl.get("default_class", "medium")) not in LENS_CLASSES: raise ConfigError(f"models.default_class must be one of {LENS_CLASSES}")
    raw_am = models_tbl.get("allow_metered", False)
    if isinstance(raw_am, list):
        raw_am = _str_list(raw_am, "models.allow_metered")
    elif not isinstance(raw_am, bool):
        raise ConfigError("models.allow_metered must be a boolean or a list of strings")
    models_cfg = ModelsCfg(raw_am,
                           _str_list(models_tbl.get("disabled", []), "models.disabled"),
                           _str_list(models_tbl.get("enabled", []), "models.enabled"), default_cls)
    backoff = limits_tbl.get("quota_backoff_s", 600.0)
    if isinstance(backoff, bool) or not isinstance(backoff, (int, float)) or backoff < 0: raise ConfigError("limits.quota_backoff_s must be non-negative")
    t_ceilings, m_ceilings = dict(DEFAULT_TOKEN_CEILINGS), dict(DEFAULT_MINUTE_CEILINGS)
    for cls in DEFAULT_TOKEN_CEILINGS:
        if f"tokens_{cls}" in limits_tbl: t_ceilings[cls] = _pos_int(limits_tbl[f"tokens_{cls}"], f"limits.tokens_{cls}")
        if f"minutes_{cls}" in limits_tbl: m_ceilings[cls] = _pos_int(limits_tbl[f"minutes_{cls}"], f"limits.minutes_{cls}")
    limits = LimitsCfg(_pos_int(limits_tbl.get("max_parallel", 3), "limits.max_parallel"),
                       float(backoff), _lock_wait_s(limits_tbl.get("lock_wait_s")), t_ceilings, m_ceilings,
                       _resources(limits_tbl.get("resources", {})))
    if (never_send_mode := proj_tbl.get("never_send_mode", "sparse")) not in ("sparse", "wall"):
        raise _ProjectSchemaError('project.never_send_mode must be "sparse" or "wall"')
    if not isinstance(require_scope := proj_tbl.get("require_scope", False), bool): raise ConfigError("project.require_scope must be a boolean")
    if (profile := proj_tbl.get("profile")) is not None and (not isinstance(profile, str) or not profile.strip()): raise ConfigError("project.profile must be a non-empty string")
    project = ProjectCfg(proj_tbl.get("trunk") or "main", proj_tbl.get("gate"),
                         _str_list(proj_tbl.get("never_send", []), "project.never_send"),
                         proj_tbl.get("worktree_setup"),
                         _str_list(proj_tbl.get("gate_written", []), "project.gate_written"), never_send_mode, require_scope, profile)
    cfg = Config(accounts, models_cfg, limits, project, enabled, _str_list(acct_tbl.get("keep_env", []), "keep_env"),
                 acct_tbl.get("claude_agent"), profiles, quota, _table(u_data, "report").get("timezone"),
                 data.get("schema", CURRENT_SCHEMA), roles_cfg)
    if roles_tbl:
        from .selection import roles
        from .selection.catalogue import load_catalogue
        roles.check(cfg, load_catalogue())
    return cfg


render = lambda template, **values: shlex.split(_PLACEHOLDER.sub(lambda m: shlex.quote(str(values[m.group(1)])), template))
