"""Model catalogue loader: shipped `models.toml` + refresh overlay + user overrides."""
from __future__ import annotations

import datetime, os, re, tomllib
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

from ..config import PROFILE_PREFIX, ConfigError
from ..executors import PROVIDERS

SHIPPED_CATALOGUE = Path(__file__).parent.with_name("models.toml")
COSTS = ("flat", "plan", "subscription", "included", "api")
TAG_VOCABULARY = ("vision", "audio", "video", "reasoning", "tools", "long-context",
                  "cost-low", "cost-mid", "cost-high", "frontier", "coding", "agentic",
                  "design", "writing", "math", "fast", "cheap")
PRICE_BANDS = ("cost-high", "cost-mid", "cost-low")
TAG_GROUPS = ("facts", "purpose")
PRICE_FIELDS = ("input", "output", "cache_read", "cache_write")
LIMIT_FIELDS = ("context", "output")
USE_ROLES = ("builder", "reviewer", "driver")
USE_FIELDS = ("ruled_out", "limits")

_REQUIRED = ("executor", "model_id", "account", "context_k", "cost")
_OPTIONAL = {"enabled": True, "offered": True, "price": None, "price_source": None,
             "price_fetched": None, "tags": None, "limits": None, "released": None,
             "efforts": [], "default_effort": "default", "takes_effort_flag": True,
             "notes": None, "usage_groups": [], "reported_as": [], "aliases": [], "use": None, "family": None}
_IGNORED = ("intelligence", "tier", "speed", "classes", "opt_in",
            "strengths", "declared", "use_for", "best_when", "avoid_when")
_POOL_WORD = re.compile(r"[a-z0-9-]+")
# Model vendor by model-id prefix; `o<digit>` ids are OpenAI's reasoning series.
FAMILY_PREFIXES = (("claude-", "anthropic"), ("gpt-", "openai"), ("gemini-", "google"),
                   ("qwen", "alibaba"), ("kimi", "moonshot"))
_O_SERIES = re.compile(r"o\d")


class Model(NamedTuple):
    key: str; executor: str; model_id: str; account: str; context_k: int; cost: str
    enabled: bool = True; offered: bool = True; price: Mapping | None = None
    price_source: str | None = None; price_fetched: str | None = None
    tags: Mapping | None = None; limits: Mapping | None = None; released: str | None = None
    efforts: tuple[str, ...] = (); default_effort: str = "default"; takes_effort_flag: bool = True
    notes: str | None = None; usage_groups: tuple[str, ...] = ()
    reported_as: tuple[str, ...] = (); aliases: tuple[str, ...] = (); use: Mapping | None = None
    family: str = ""


def infer_family(model_id: str, executor: str, account: str = "") -> str:
    """Vendor family from the model-id prefix; else the executor, or a claude profile's account."""
    for prefix, family in FAMILY_PREFIXES:
        if model_id.startswith(prefix): return family
    if _O_SERIES.match(model_id): return "openai"
    if executor.startswith(PROFILE_PREFIX) and executor not in PROVIDERS and account: return account
    return executor or account


user_models_path = lambda: (Path(h) if (h := os.environ.get("AP_CONFIG_HOME")) else Path.home() / ".config" / "agent-pipeline") / "models.toml"
refreshed_models_path = lambda: (Path(h) if (h := os.environ.get("AP_STATE_HOME")) else Path.home() / ".local" / "state" / "agent-pipeline") / "models.refreshed.toml"


def _read(path: Path, optional: bool) -> dict:
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        if optional: return {}
        raise ConfigError(f"model catalogue not found: {path}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as exc:
        raise ConfigError(f"{path}: cannot read: {exc}") from None
    if (unknown := sorted(set(data) - {"models", "accounts"})):
        raise ConfigError(f"{path}: unknown top-level table(s) {unknown}")
    for table in ("models", "accounts"):
        if not isinstance(data.get(table, {}), dict):
            raise ConfigError(f"{path}: [{table}] must be a table")
    return data


def _int(key: str, name: str, val, lo: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < lo:
        raise ConfigError(f"model {key!r}: {name} must be an integer >= {lo}, got {val!r}")
    return val


def _strs(key: str, name: str, val) -> tuple[str, ...]:
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ConfigError(f"model {key!r}: {name} must be a list of strings, got {val!r}")
    return tuple(val)


def _bool(key: str, name: str, f: dict) -> bool:
    if not isinstance(val := f.get(name, _OPTIONAL[name]), bool):
        raise ConfigError(f"model {key!r}: {name} must be true or false, got {val!r}")
    return val


def _str_or_none(key: str, name: str, val) -> str | None:
    if val is not None and not isinstance(val, str):
        raise ConfigError(f"model {key!r}: {name} must be a string, got {val!r}")
    return val


def _price(key: str, val) -> Mapping | None:
    if val is None: return None
    if not isinstance(val, dict): raise ConfigError(f"model {key!r}: price must be a table")
    if (bad := sorted(set(val) - {*PRICE_FIELDS, "cache_write_ratio"})):
        raise ConfigError(f"model {key!r}: unknown price field(s) {bad}")
    for n, v in val.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise ConfigError(f"model {key!r}: price.{n} must be >= 0, got {v!r}")
    return MappingProxyType(dict(val))


def _tags(key: str, val) -> Mapping | None:
    if val is None: return None
    if not isinstance(val, dict): raise ConfigError(f"model {key!r}: tags must be a table")
    if (bad := sorted(set(val) - set(TAG_GROUPS) - {"self"})):
        raise ConfigError(f"model {key!r}: unknown tag group(s) {bad}")
    out = {}
    for g, words in val.items():
        if g == "self": continue
        w = _strs(key, f"tags.{g}", words)
        if (unk := [x for x in w if x not in TAG_VOCABULARY]):
            raise ConfigError(f"model {key!r}: unknown tag(s) {unk} in tags.{g}")
        out[g] = w
    return MappingProxyType(out)


def _limits(key: str, val) -> Mapping | None:
    if val is None: return None
    if not isinstance(val, dict): raise ConfigError(f"model {key!r}: limits must be a table")
    if (bad := sorted(set(val) - set(LIMIT_FIELDS))):
        raise ConfigError(f"model {key!r}: unknown limits field(s) {bad}")
    for n, v in val.items():
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            raise ConfigError(f"model {key!r}: limits.{n} must be a positive int")
    return MappingProxyType(dict(val))


def _use(key: str, val) -> Mapping | None:
    if val is None: return None
    if not isinstance(val, dict): raise ConfigError(f"model {key!r}: use must be a table")
    if (bad := sorted(set(val) - set(USE_FIELDS))):
        raise ConfigError(f"model {key!r}: unknown use field(s) {bad}")
    ro = val.get("ruled_out", {})
    if not isinstance(ro, dict): raise ConfigError(f"model {key!r}: use.ruled_out must be a table")
    for role, reason in ro.items():
        if role not in USE_ROLES or not isinstance(reason, str) or not 1 <= len(reason) <= 100:
            raise ConfigError(f"model {key!r}: invalid use.ruled_out.{role}")
    return MappingProxyType({"ruled_out": MappingProxyType(dict(ro)), "limits": _strs(key, "use.limits", val.get("limits", []))})


def _released(key: str, val) -> str | None:
    if val is None: return None
    if isinstance(val, datetime.date) and not isinstance(val, datetime.datetime): return val.isoformat()
    if isinstance(val, str) and len(val) == 10:
        try:
            if datetime.date.fromisoformat(val).isoformat() == val: return val
        except ValueError: pass
    raise ConfigError(f"model {key!r}: released must be YYYY-MM-DD, got {val!r}")


def _build(key: str, f: dict) -> Model:
    if (unknown := sorted(set(f) - set(_REQUIRED) - set(_OPTIONAL) - set(_IGNORED))):
        raise ConfigError(f"model {key!r}: unknown field(s) {unknown}")
    if (missing := [n for n in _REQUIRED if n not in f]):
        raise ConfigError(f"model {key!r}: missing field(s) {missing}")
    for n in ("executor", "model_id", "account"):
        if not isinstance(f[n], str) or not f[n]: raise ConfigError(f"model {key!r}: {n} must be non-empty")
    ex = f["executor"]
    provider = PROVIDERS.get(ex)
    if provider is None and not (ex.startswith(PROFILE_PREFIX) and len(ex) > len(PROFILE_PREFIX)):
        raise ConfigError(f"model {key!r}: unknown executor {ex!r}")
    if provider is not None and f["account"] != ex:
        raise ConfigError(f"model {key!r}: account {f['account']!r} must match executor {ex!r}")
    if f["cost"] not in COSTS: raise ConfigError(f"model {key!r}: invalid cost {f['cost']!r}")
    efforts = _strs(key, "efforts", f.get("efforts", []))
    if provider is not None and not provider.effort_flag and efforts:
        raise ConfigError(f"model {key!r}: {ex} requires efforts = []")
    if "" in efforts or "default" in efforts: raise ConfigError(f"model {key!r}: efforts must be explicit")
    de = f.get("default_effort", "default")
    if de not in (efforts or ("default",)): raise ConfigError(f"model {key!r}: default_effort {de!r} not in efforts")
    ug = _strs(key, "usage_groups", f.get("usage_groups", []))
    if not all(_POOL_WORD.fullmatch(x) for x in ug): raise ConfigError(f"model {key!r}: invalid usage_groups")
    family = f.get("family")
    if family is not None and not (isinstance(family, str) and _POOL_WORD.fullmatch(family)):
        raise ConfigError(f"model {key!r}: family must match [a-z0-9-]+, got {family!r}")
    return Model(
        key=key, executor=ex, model_id=f["model_id"], account=f["account"],
        context_k=_int(key, "context_k", f["context_k"], 1), cost=f["cost"],
        enabled=_bool(key, "enabled", f), offered=_bool(key, "offered", f),
        takes_effort_flag=_bool(key, "takes_effort_flag", f),
        price=_price(key, f.get("price")), price_source=_str_or_none(key, "price_source", f.get("price_source")),
        price_fetched=_str_or_none(key, "price_fetched", f.get("price_fetched")),
        tags=_tags(key, f.get("tags")), limits=_limits(key, f.get("limits")),
        released=_released(key, f.get("released")), efforts=efforts, default_effort=de,
        notes=_str_or_none(key, "notes", f.get("notes")), usage_groups=ug,
        reported_as=_strs(key, "reported_as", f.get("reported_as", [])),
        aliases=_strs(key, "aliases", f.get("aliases", [])), use=_use(key, f.get("use")),
        family=family or infer_family(f["model_id"], ex, f["account"]),
    )


def load_catalogue() -> dict[str, Model]:
    """Load shipped catalogue, then refresh overlay, then user overrides."""
    merged: dict[str, dict] = {k: dict(v) for k, v in _read(SHIPPED_CATALOGUE, False).get("models", {}).items()}
    for path in (refreshed_models_path(), user_models_path()):
        for key, fields in _read(path, True).get("models", {}).items():
            if not isinstance(fields, dict): raise ConfigError(f"model {key!r} in {path} must be a table")
            row = merged.setdefault(key, {})
            names = list(row.get("reported_as", []))
            row.update(fields)
            if "reported_as" in fields:
                new = _strs(key, "reported_as", fields["reported_as"])
                row["reported_as"] = names + [n for n in new if n not in names]
    cat = {key: _build(key, f) for key, f in merged.items()}
    rep_owner, alias_owner = {}, {}
    for key, m in cat.items():
        for n in {key, m.model_id}: rep_owner.setdefault(n, key)
        alias_owner.setdefault((m.executor, m.model_id), key)
    for key, m in cat.items():
        for n in m.reported_as:
            if (other := rep_owner.setdefault(n, key)) != key: raise ConfigError(f"model {key!r}: reported_as {n!r} claimed by {other!r}")
        for n in m.aliases:
            if (other := alias_owner.setdefault((m.executor, n), key)) != key: raise ConfigError(f"model {key!r}: alias {n!r} claimed by {other!r}")
    return cat


def canonical_runs(runs, cat: dict[str, Model]) -> list[dict]:
    rows = {(m.executor, alias): m for m in cat.values() for alias in m.aliases}
    if not rows: return list(runs)
    out = []
    for r in runs:
        if (m := rows.get((r.get("executor"), r.get("model")))) is None:
            out.append(r); continue
        new = {**r, "model": m.model_id}
        if not new.get("effort"):
            new["effort"] = next((e for e in m.efforts if r["model"].endswith(f"-{e}")), m.default_effort)
        out.append(new)
    return out


def catalogue_row(catalogue: dict[str, Model], name: str) -> Model | None:
    return catalogue.get(name) or next((m for m in catalogue.values() if m.model_id == name or name in m.reported_as), None)


def model_family(catalogue: dict[str, Model], executor: str, model: str, account: str = "") -> str:
    """Family of a run's model: its catalogue row's (same executor first), else inferred from the id."""
    row = next((m for m in catalogue.values() if m.executor == executor and model in (m.key, m.model_id, *m.aliases)), None)
    if model and (row or (row := catalogue_row(catalogue, model))): return row.family
    return infer_family(model or "", executor or "", account)


def normalise_model(name: str, catalogue: dict[str, Model]) -> str:
    if (found := catalogue_row(catalogue, name)) is None: raise ConfigError(f"unknown model {name!r}")
    return found.model_id


_accounts = lambda: _read(user_models_path(), True).get("accounts", {})


def plan_usd_month(account: str) -> float | None:
    entry = _accounts().get(account)
    if not isinstance(entry, dict) or "plan_usd_month" not in entry: return None
    val = entry["plan_usd_month"]
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0 or val != val:
        raise ConfigError(f"[accounts.{account}] plan_usd_month must be >= 0, got {val!r}")
    return float(val)


plan_fees = lambda: {n: f for n in sorted(_accounts()) if (f := plan_usd_month(n)) is not None}
