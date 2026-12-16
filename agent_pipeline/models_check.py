"""`aa models check` and `aa models refresh`: query enabled providers against the catalogue."""
from __future__ import annotations

import datetime, json, os, re, subprocess, tempfile, time, unicodedata, urllib.error, urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .config import PROFILE_PREFIX, Config, ConfigError
from .executors import PROVIDERS, Provider, _binary, run_subprocess
from .usage import is_integer, is_number

PROBE_TIMEOUT_S, DOCTOR_BUDGET_S, MODELS_DEV_TIMEOUT_S = 5.0, 10.0, 15.0
AGY_PROBE_TIMEOUT_S = PROVIDERS["agy"].model_probe_timeout
MODELS_DEV_URL, MODELS_DEV_LABEL = "https://models.dev/api.json", "models.dev (may lag)"
AGY_SKIP_PREFIXES, AGY_SKIP_CONTAINS = ("claude-", "gpt-oss-"), ("orchestrator",)
_EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh")
_EFFORT = re.compile(r"-(?:" + "|".join(_EFFORT_LEVELS) + r")$")
PROFILE_MODELS_DEV_PROVIDERS = {"claude-kimi": ("moonshotai", "moonshotai-cn", "kimi-for-coding")}
MODELS_DEV_PLAN_PROVIDERS = frozenset({"kimi-for-coding"})
LONG_CONTEXT_TOKENS, NEW_CONTEXT_K_UNKNOWN, COMMENT_MAX = 500_000, 128, 80
_BAND = {1: "cost-high", 2: "cost-mid", 3: "cost-low"}
_BAND_PURPOSE: dict[str, tuple[str, ...]] = {
    "cost-high": ("frontier", "coding"),
    "cost-mid": ("coding",),
    "cost-low": ("fast", "cheap"),
}
_DATE, _DATED_ID = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}"), r"-\d{8}"


class ProbeError(Exception):
    """A source that could not be asked; message is always a fixed safe phrase."""


@dataclass
class ExecutorResult:
    executor: str; source: str; offered: set[str] | None = None
    reason: str = ""; new: list[str] = field(default_factory=list); missing: list[str] = field(default_factory=list)


@dataclass
class Report:
    results: list[ExecutorResult] = field(default_factory=list)
    @property
    def drift(self) -> bool: return any(r.new or r.missing for r in self.results)
    @property
    def code(self) -> int: return 1 if self.drift else 0

    def lines(self) -> list[str]:
        unknown = [r for r in self.results if r.offered is None]
        out = (["new (offered, not in the catalogue):"] + ([f"  {r.executor}: {m}   [{r.source}]" for r in self.results for m in r.new] or ["  none"])
               + ["missing (in the catalogue, not offered):"] + ([f"  {r.executor}: {m}   [{r.source}]" for r in self.results for m in r.missing] or ["  none"])
               + ["unknown (could not ask):"] + ([f"  {r.executor}: {r.reason}   [{r.source}]" for r in unknown] or ["  none"]))
        return [*out, "in sync with the catalogue" if not self.drift and not unknown else ("drift: the catalogue differs from what is offered" if self.drift else "no drift in what could be asked")]

    def note(self) -> str | None:
        if not self.drift: return None
        return f"model catalogue drift: {sum(len(r.new) for r in self.results)} new, {sum(len(r.missing) for r in self.results)} missing ({', '.join(r.executor for r in self.results if r.new or r.missing)}) - run `aa models check`"


def _run(argv: list[str], timeout: float) -> str:
    try: res = run_subprocess(argv, timeout=timeout)
    except FileNotFoundError: raise ProbeError(f"{argv[0]} not found") from None
    except subprocess.TimeoutExpired: raise ProbeError(f"timed out after {timeout:.0f}s") from None
    except OSError: raise ProbeError(f"cannot run {argv[0]}") from None
    if res.returncode != 0: raise ProbeError(f"exited {res.returncode}")
    return res.stdout


_agy_skipped = lambda mid: mid.startswith(AGY_SKIP_PREFIXES) or any(s in mid for s in AGY_SKIP_CONTAINS)


def _listing_output(provider: Provider, timeout: float) -> str:
    return _run([_binary(provider.program), *provider.model_probe_args], timeout)


def _tab_listing(provider: Provider, timeout: float) -> set[str]:
    ids = {m for ln in _listing_output(provider, timeout).splitlines()
           if "\t" in ln and (m := ln.split("\t", 1)[0].strip()) and not _agy_skipped(m)}
    if not ids: raise ProbeError(f"{provider.model_source} listed no usable models")
    return ids


def probe_agy(timeout: float) -> set[str]:
    return _tab_listing(PROVIDERS["agy"], timeout)


def _json_listing(provider: Provider, timeout: float) -> dict[str, dict]:
    try:
        models = json.loads(_listing_output(provider, timeout))["models"]
        return {m["slug"]: m for m in models if m.get("visibility") == "list"}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProbeError(f"{provider.model_source}: unreadable output") from None


def _probe_codex_details(timeout: float) -> dict[str, dict]:
    return _json_listing(PROVIDERS["codex"], timeout)


def probe_codex(timeout: float) -> set[str]:
    return set(_probe_codex_details(timeout))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs): return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def _fetch_json(url: str, headers: dict[str, str], timeout: float, follow_redirects: bool = False):
    req = urllib.request.Request(url, headers={"User-Agent": "agent-pipeline", **headers})
    try:
        with (urllib.request.urlopen if follow_redirects else _NO_REDIRECT_OPENER.open)(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        raise ProbeError("key rejected" if exc.code in (401, 403) else ("redirect refused" if 300 <= exc.code < 400 else f"HTTP {exc.code}")) from None
    except (urllib.error.URLError, TimeoutError, OSError): raise ProbeError("unreachable") from None
    except ValueError: raise ProbeError("unreadable reply") from None


def profile_models(p, env: dict[str, str], timeout: float) -> list[dict]:
    if not (key := env.get(p.key_env)): raise ProbeError(f"{p.key_env} is not set")
    base = p.base_url.rstrip("/")
    url = base + ("/models" if base.endswith("/v1") else "/v1/models")
    hdrs = {"Authorization": f"Bearer {key}"} if p.key_as == "ANTHROPIC_AUTH_TOKEN" else {"x-api-key": key}
    data = _fetch_json(url, {"anthropic-version": "2023-06-01", **hdrs}, timeout)
    try:
        entries = [dict(m) for m in data["data"]]
        for m in entries: m["id"]
        return entries
    except (KeyError, TypeError, ValueError): raise ProbeError("unreadable reply") from None


probe_profile = lambda p, env, timeout: {m["id"] for m in profile_models(p, env, timeout)}
models_dev_url = lambda: os.environ.get("AP_MODELS_DEV_URL") or MODELS_DEV_URL
fetch_models_dev = lambda timeout: _fetch_json(models_dev_url(), {}, timeout, follow_redirects=True)


def _dev_provider_models(data, providers) -> dict[str, dict]:
    out: dict[str, dict] = {}
    try:
        for name in providers:
            for mid, entry in ((data.get(name) or {}).get("models") or {}).items():
                out[str(mid)] = entry if isinstance(entry, dict) else {}
    except AttributeError: raise ProbeError("unreadable reply") from None
    return out


def _models_dev_ids(data, executor: str) -> set[str]:
    provider = PROVIDERS[executor]
    if not (ids := {i for i in _dev_provider_models(data, provider.models_dev_providers)
                    if i.startswith(provider.models_dev_prefix)}):
        raise ProbeError(f"models.dev lists no {executor} models")
    return ids


probe_models_dev = lambda executor, timeout: _models_dev_ids(fetch_models_dev(timeout), executor)
_agy_base = lambda model_id: _EFFORT.sub("", model_id)


def _model_id_style(executor: str) -> str:
    return provider.model_id_style if (provider := PROVIDERS.get(executor)) else "exact"


def compare(executor: str, catalogued: list[str], offered: set[str], also_known: Iterable[str] = ()) -> tuple[list[str], list[str]]:
    style, known = _model_id_style(executor), [*catalogued, *also_known]
    if style == "effort_suffix":
        return sorted({_agy_base(o) for o in offered} - {_agy_base(c) for c in known}), sorted(set(catalogued) - offered)
    if style == "dated":
        return sorted(o for o in offered if not any(o == c or re.fullmatch(re.escape(c) + _DATED_ID, o) for c in known)), sorted(c for c in catalogued if not any(c in o for o in offered))
    return sorted(offered - set(known)), sorted(set(catalogued) - offered)


def _probe_tab(provider: Provider, timeout: float) -> set[str]:
    return probe_agy(timeout) if provider is PROVIDERS["agy"] else _tab_listing(provider, timeout)


def _check_listing(ex: str, provider: Provider, timeout: float) -> set[str]:
    if provider.model_probe == "tab":
        return _probe_tab(provider, timeout)
    if provider.model_probe == "json":
        return probe_codex(timeout) if provider is PROVIDERS["codex"] else set(_json_listing(provider, timeout))
    if provider.model_probe == "models.dev":
        return probe_models_dev(ex, timeout)
    raise ProbeError(provider.model_probe_reason)


def _models_dev_providers(ex: str) -> tuple[str, ...]:
    if provider := PROVIDERS.get(ex):
        return provider.models_dev_providers
    return PROFILE_MODELS_DEV_PROVIDERS.get(ex, ())


def check(cfg: Config, catalogue=None, env=None, budget_s: float | None = None, clock=time.monotonic) -> Report:
    from .selection.catalogue import load_catalogue
    catalogue, env, start, report = load_catalogue() if catalogue is None else catalogue, os.environ if env is None else env, clock(), Report()
    for ex in cfg.enabled_executors:
        provider = PROVIDERS.get(ex)
        res = ExecutorResult(ex, provider.model_source if provider else "GET /v1/models"); report.results.append(res)
        timeout = provider.model_probe_timeout if provider else PROBE_TIMEOUT_S
        left = timeout if budget_s is None else min(timeout, budget_s - (clock() - start))
        if left <= 0.05: res.reason = "time budget spent"; continue
        try:
            if provider: res.offered = _check_listing(ex, provider, left)
            elif ex.startswith(PROFILE_PREFIX) and ex[len(PROFILE_PREFIX):] in cfg.profiles:
                res.offered = probe_profile(cfg.profiles[ex[len(PROFILE_PREFIX):]], env, left)
            else: res.reason = "no way to ask this executor"; continue
        except ProbeError as exc: res.reason = str(exc); continue
        res.new, res.missing = compare(ex, [m.model_id for m in catalogue.values() if m.executor == ex and m.offered], res.offered,
                                    [n for m in catalogue.values() if m.executor == ex and m.offered for n in m.reported_as])
    return report


def run(cfg: Config) -> tuple[list[str], int]:
    r = check(cfg); return r.lines(), r.code


def doctor_note(cfg: Config) -> str | None:
    try: return check(cfg, budget_s=DOCTOR_BUDGET_S).note()
    except Exception: return None


def one_line(text, cap: int = COMMENT_MAX) -> str | None:
    if not isinstance(text, str): return None
    return " ".join("".join(" " if c.isspace() or unicodedata.category(c)[0] in "CZ" else c for c in text).split())[:cap].strip() or None


_num = lambda v: v if is_number(v) and v > 0 else None
_pos_int = lambda v: v if is_integer(v) and v >= 1 else None


def _dev_info(entry: dict, price_fields: tuple[str, ...]) -> dict:
    info: dict = {}
    cost = entry.get("cost") if isinstance(entry.get("cost"), dict) else {}
    if any(cost.get(k) == 0 and not isinstance(cost.get(k), bool) and _num(cost.get(k)) is None for k in price_fields):
        info["price_0_ignored"] = True
    elif price := {k: _num(cost.get(k)) for k in price_fields if _num(cost.get(k)) is not None}:
        info["price"] = price
    limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
    if limits := {k: _pos_int(limit.get(k)) for k in ("context", "output") if _pos_int(limit.get(k))}: info["limits"] = limits
    mods = entry.get("modalities") if isinstance(entry.get("modalities"), dict) else {}
    if isinstance(mods.get("input"), list): info["vision"] = "image" in mods["input"]
    for k, src in (("reasoning", "reasoning"), ("tools", "tool_call")):
        if isinstance(entry.get(src), bool): info[k] = entry[src]
    if isinstance(rel := entry.get("release_date"), str) and _DATE.fullmatch(rel): info["released"] = rel
    return info


def _listing_info(item: dict) -> dict:
    info: dict = {}
    if disp := one_line(item.get("display_name")): info["display"] = disp
    if ctx := next((_pos_int(item[k]) for k in ("context_length", "context_window", "context") if _pos_int(item.get(k))), None):
        info["limits"] = {"context": ctx}
    if isinstance(mods := item.get("input_modalities"), list): info["vision"] = "image" in mods
    elif isinstance(item.get("supports_image_in"), bool): info["vision"] = item["supports_image_in"]
    if isinstance(eff := item.get("reasoning_efforts"), list): info["reasoning"] = bool(eff)
    elif isinstance(item.get("supports_reasoning"), bool): info["reasoning"] = item["supports_reasoning"]
    return info


def _dev_lookup(executor: str, model_id: str, models: dict[str, dict]) -> dict | None:
    style = _model_id_style(executor)
    mid = _EFFORT.sub("", model_id) if style == "effort_suffix" else model_id
    if style != "dated": return models.get(mid)
    want = mid.replace(".", "-")
    for cand in (want, f"{PROVIDERS[executor].models_dev_prefix}{want}"):
        if cand in models: return models[cand]
        if dated := [i for i in models if re.fullmatch(re.escape(cand) + _DATED_ID, i)]: return models[max(dated)]
    if not any(c.isdigit() for c in want) and (hits := [i for i in models if want in i]):
        return models[max(hits, key=lambda i: (models[i].get("release_date") or "", -len(i)))]
    return None


def _toml_value(v) -> str:
    if isinstance(v, bool): return "true" if v else "false"
    if isinstance(v, (int, float)): return repr(v)
    if isinstance(v, str): return json.dumps(v).replace("\x7f", "\\u007f")
    if isinstance(v, (list, tuple)): return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict): return "{ " + ", ".join(f"{k} = {_toml_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(f"cannot write {v!r} as TOML")


def render_overlay(models: dict[str, dict], comments: dict[str, str]) -> str:
    out = ["# Written by `aa models refresh`; safe to delete.", ""]
    for key, fields in models.items():
        if comment := one_line(comments.get(key)): out.append(f"# {comment}")
        out += [f"[models.{_toml_value(key)}]", *[f"{k} = {_toml_value(v)}" for k, v in fields.items()], ""]
    return "\n".join(out)


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh: fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True); raise


def _old_comments(text: str) -> dict[str, str]:
    out, lines = {}, text.splitlines()
    for i, line in enumerate(lines):
        if (m := re.fullmatch(r'\[models\.("(?:[^"\\]|\\.)*")\]', line)) and i and lines[i - 1].startswith("# ") and not lines[i - 1].startswith("# Written by"):
            if comment := one_line(lines[i - 1][2:]):
                try: out[json.loads(m.group(1))] = comment
                except ValueError: pass
    return out


def _rank(priced: dict[str, float]) -> dict[str, int]:
    ordered = sorted(priced, key=lambda k: (-priced[k], k))
    return {k: 1 if i * 3 < len(ordered) else 2 if i * 3 < 2 * len(ordered) else 3 for i, k in enumerate(ordered)}


@dataclass
class RefreshResult:
    new: list[str] = field(default_factory=list); retired: list[str] = field(default_factory=list)
    prices: list[str] = field(default_factory=list); unknown: list[tuple[str, str]] = field(default_factory=list)
    path: Path | None = None; written: bool = False

    def lines(self) -> list[str]:
        return (["new (added disabled; enable in models.toml or .agent-pipeline.toml):"] + ([f"  {x}" for x in self.new] or ["  none"])
                + ["retired (catalogued, no longer offered):"] + ([f"  {x}" for x in self.retired] or ["  none"])
                + ["prices changed:"] + ([f"  {x}" for x in self.prices] or ["  none"])
                + ["unknown (could not ask; earlier values kept):"] + ([f"  {w}: {y}" for w, y in self.unknown] or ["  none"])
                + [f"wrote {self.path}" if self.written else "nothing written"])


def _agy_efforts(mid: str, offered: set[str]) -> tuple[list[str], str]:
    nid = _agy_base(mid)
    variants = {o for o in offered if _agy_base(o) == nid}
    efforts = [e for e in _EFFORT_LEVELS if f"{nid}-{e}" in variants]
    match = _EFFORT.search(mid)
    suffix = match.group(0)[1:] if match else None
    if efforts:
        return efforts, suffix if suffix in efforts else efforts[0]
    return [], "default"


def _codex_efforts(entry: dict) -> tuple[list[str], str] | None:
    raw = entry.get("supported_reasoning_levels")
    if not isinstance(raw, list):
        return None
    efforts: list[str] = []
    for item in raw:
        val = item.get("effort") if isinstance(item, dict) else item
        if isinstance(val, str) and val and val != "default" and val not in efforts:
            efforts.append(val)
    if not efforts:
        return None
    default = entry.get("default_reasoning_level")
    if not isinstance(default, str) or default not in efforts:
        default = "medium" if "medium" in efforts else efforts[0]
    return efforts, default


def _facts(info: dict, prior, band: str | None, tag_vocab: tuple[str, ...]) -> list[str]:
    on = set(prior)
    for name in ("vision", "reasoning", "tools"):
        if (val := info.get(name)) is not None: (on.add if val else on.discard)(name)
    if (ctx := info.get("limits", {}).get("context")) is not None:
        (on.add if ctx >= LONG_CONTEXT_TOKENS else on.discard)("long-context")
    if band: on = (on - set(_BAND.values())) | {band}
    return [w for w in tag_vocab if w in on]


_price_text = lambda price: ", ".join(f"{k} {v:g}" for k, v in price.items()) if price else "none"


def refresh(cfg: Config, catalogue=None, env=None, today: str | None = None) -> RefreshResult:
    from .selection.catalogue import PRICE_FIELDS, TAG_VOCABULARY, _read, load_catalogue, refreshed_models_path
    catalogue, env, today = load_catalogue() if catalogue is None else catalogue, os.environ if env is None else env, today or datetime.date.today().isoformat()
    path = refreshed_models_path()
    try: old_text = path.read_text(encoding="utf-8")
    except FileNotFoundError: old_text = ""
    except (OSError, UnicodeDecodeError) as exc: raise ConfigError(f"{path}: cannot read: {exc}") from None
    overlay = {k: dict(v) for k, v in _read(path, True).get("models", {}).items()}
    comments, res, reached, dev = _old_comments(old_text), RefreshResult(path=path), 0, None
    if any(_models_dev_providers(ex) for ex in cfg.enabled_executors):
        try:
            dev = fetch_models_dev(MODELS_DEV_TIMEOUT_S)
            if not isinstance(dev, dict): raise ProbeError("unreadable reply")
        except ProbeError as exc: res.unknown.append((f"models.dev ({models_dev_url()})", str(exc)))

    for ex in cfg.enabled_executors:
        provider = PROVIDERS.get(ex)
        style = _model_id_style(ex)
        listing: dict[str, dict] = {}
        model_details: dict[str, dict] = {}
        try:
            if provider:
                timeout = provider.model_probe_timeout
                if provider.model_probe == "json":
                    model_details = (_probe_codex_details(timeout) if provider is PROVIDERS["codex"]
                                     else _json_listing(provider, timeout))
                    offered = set(model_details)
                elif provider.model_probe == "models.dev":
                    if dev is None: raise ProbeError("models.dev not reached")
                    offered = _models_dev_ids(dev, ex)
                else:
                    offered = _check_listing(ex, provider, timeout)
            elif ex.startswith(PROFILE_PREFIX) and ex[len(PROFILE_PREFIX):] in cfg.profiles:
                entries = [e for e in profile_models(cfg.profiles[ex[len(PROFILE_PREFIX):]], env, PROBE_TIMEOUT_S)
                           if isinstance(e["id"], str) and e["id"] == one_line(e["id"], 200)]
                offered, listing = {e["id"] for e in entries}, {e["id"]: _listing_info(e) for e in entries}
            else: raise ProbeError("no way to ask this executor")
        except ProbeError as exc: res.unknown.append((ex, str(exc))); continue
        reached += 1
        dev_providers = _models_dev_providers(ex)
        dev_m = _dev_provider_models(dev, dev_providers) if dev is not None and dev_providers else None
        pp = tuple(p for p in dev_providers if p not in MODELS_DEV_PLAN_PROVIDERS)
        dev_pm = _dev_provider_models(dev, pp) if dev_m is not None and pp != dev_providers else dev_m
        have = {m.key: m for m in catalogue.values() if m.executor == ex}
        new_ids, missing = compare(ex, [m.model_id for m in have.values()], offered, [n for m in have.values() for n in m.reported_as])
        rows = [(k, m.model_id, m) for k, m in have.items()]
        for nid in new_ids:
            mid = next((v for v in sorted(o for o in offered if _agy_base(o) == nid) if v.endswith("-medium")), sorted(o for o in offered if _agy_base(o) == nid)[0]) if style == "effort_suffix" else nid
            rows.append((nid if nid not in catalogue else f"{ex}/{nid}", mid, None))
        infos: dict[str, dict] = {}
        for key, mid, _m in rows:
            info = _dev_info(e, PRICE_FIELDS) if (dev_m is not None and (e := _dev_lookup(ex, mid, dev_m)) is not None) else {}
            if dev_pm is not dev_m and dev_pm is not None:
                pe = _dev_lookup(ex, mid, dev_pm); pi = _dev_info(pe, PRICE_FIELDS) if pe is not None else {}
                info.pop("price", None); info.pop("price_0_ignored", None)
                info.update({k: pi[k] for k in ("price", "price_0_ignored") if k in pi})
            if lst := listing.get(mid):
                for k, v in lst.items(): info[k] = {**info.get(k, {}), **v} if isinstance(v, dict) else v
            infos[key] = info
        rank = _rank({k: i["price"].get("output", i["price"].get("input", 0)) for k, i in infos.items() if i.get("price")})
        for key, mid, m in rows:
            info, fields = infos[key], {}
            if info.get("price_0_ignored"): res.unknown.append((f"{ex}: {mid}", "price 0 ignored"))
            if m is None:
                limits = info.get("limits", {})
                fields.update(executor=ex, model_id=mid, account=ex,
                              context_k=max(1, limits["context"] // 1000) if "context" in limits else NEW_CONTEXT_K_UNKNOWN,
                              cost=next((x.cost for x in have.values()), "plan"), strengths=[], declared=True, enabled=False)
                if style == "effort_suffix":
                    efforts, default_effort = _agy_efforts(mid, offered)
                    fields.update(efforts=efforts, default_effort=default_effort)
                elif provider and provider.effort_flag and (codex_eff := _codex_efforts(model_details.get(mid, {}))):
                    fields.update(efforts=codex_eff[0], default_effort=codex_eff[1])
                res.new.append(f"{ex}: {mid}" + (f"   ({info['display']})" if info.get("display") else ""))
            elif mid in missing and m.offered: res.retired.append(f"{ex}: {mid}")
            fields["offered"] = m is None or mid not in missing
            if "price" in info:
                fields.update(price=info["price"], price_source="models.dev", price_fetched=today)
                if m is not None and (dict(m.price) if m.price else None) != info["price"]:
                    res.prices.append(f"{ex}: {mid}   {_price_text(m.price)} -> {_price_text(info['price'])}")
            if "limits" in info: fields["limits"] = {**(overlay.get(key, {}).get("limits") or {}), **info["limits"]}
            if "released" in info: fields["released"] = info["released"]
            if info:
                band = _BAND.get(rank.get(key))
                groups = {g: list(w) for g, w in (m.tags or {}).items()} if m is not None else {}
                groups["facts"] = _facts(info, groups.get("facts", []), band, TAG_VOCABULARY)
                if m is None and band in _BAND_PURPOSE:
                    groups["purpose"] = list(_BAND_PURPOSE[band])
                    if len(rank) < 3 and "frontier" in groups["purpose"]: groups["purpose"].remove("frontier")
                fields["tags"] = groups
            overlay[key] = {**overlay.get(key, {}), **fields}
            if info.get("display"): comments[key] = info["display"]
    if reached == 0:
        raise ConfigError("no source could be reached; nothing written (" + "; ".join(f"{w}: {y}" for w, y in res.unknown) + ")")
    write_atomic(path, render_overlay(overlay, comments)); res.written = True
    return res


def run_refresh(cfg: Config) -> tuple[list[str], int]:
    try: return refresh(cfg).lines(), 0
    except (ConfigError, OSError) as exc: return [f"aa models refresh: {exc}"], 2
