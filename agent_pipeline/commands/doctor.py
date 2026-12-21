"""`aa doctor`: local crash cleanup, provider auth/quota probes, and repo readiness."""
from __future__ import annotations

import json, os, re, shutil, subprocess, time
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from .. import __version__, executors, init, models_check, status, worktree
from .._resources import resource_dir
from ..config import CONFIG_FILENAME, Config, ConfigError, ProfileCfg, load_config
from ..executors import PROVIDERS, _binary, build_env, program_of, run_subprocess, spec_for
from ..quota import QuotaBook, quota_path
from ..usage.agy import AGY_PROBE_TIMEOUT_S, AgyProbeError, probe_agy_usage
from .common import _fail

PROBE_TIMEOUT_S = 5.0
PROVIDERS_DOC = resource_dir("references") / "providers.md"
_TASK_JSON_NAMES = {"tasks.json", "backlog.json", "issues.json", "todo.json"}
_TASK_JSON_RE = re.compile(r"(task|backlog|issue|todo)", re.I)
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-?dev(\d+))?$")
_OK = ("ok", f"See {PROVIDERS_DOC} for setup details.")


def _parse_version(ver: str) -> tuple[int, int, int, int, int] | None:
    m = _VERSION_RE.match(ver.strip())
    if not m: return None
    major, minor, patch, dev = m.groups()
    return (int(major), int(minor), int(patch), 0 if dev is not None else 1, int(dev or 0))


def _claude_config_dir() -> Path:
    return Path(val).expanduser() if (val := os.environ.get("CLAUDE_CONFIG_DIR", "").strip()) else Path.home() / ".claude"


NEW_PLUGIN_KEY = "agents-agent@agents-agent"
MARKETPLACE_SOURCE = "jkeaney/agents-agent"


def _plugin_selection(repo: Path) -> tuple[str, dict] | None:
    """(plugin key, entry) for the installation that applies to `repo`.

    Project/local entries for this repo beat user entries; within a scope the order is agents-agent@agents-agent,
    the prior agent-pipeline@agent-pipeline, the 1.8 `-local` marketplace, then any other `agents-agent@*`/`agent-pipeline@*` key (sorted). Empty or malformed keys/entries (no installPath or version) are skipped."""
    reg_path = _claude_config_dir() / "plugins" / "installed_plugins.json"
    try: data = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError): return None
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), dict): return None
    plugins = data["plugins"]
    preferred = (NEW_PLUGIN_KEY, "agent-pipeline@agent-pipeline", "agent-pipeline@agent-pipeline-local")
    others = sorted(k for k in plugins if isinstance(k, str) and k.startswith(("agents-agent@", "agent-pipeline@")) and k not in preferred)
    repo_resolved = repo.resolve()
    proj_hit = user_hit = None
    for key in (*preferred, *others):
        entries = plugins.get(key)
        if not isinstance(entries, list): continue
        for entry in entries:
            if not isinstance(entry, dict) or not any(isinstance(entry.get(f), str) and entry[f].strip() for f in ("installPath", "version")): continue
            scope = entry.get("scope")
            if scope in ("local", "project") and isinstance(entry.get("projectPath"), str) and entry["projectPath"]:
                try: match = Path(entry["projectPath"]).resolve() == repo_resolved
                except (OSError, ValueError): match = False
                if match and proj_hit is None: proj_hit = (key, entry)
            elif scope == "user" and user_hit is None: user_hit = (key, entry)
    return proj_hit or user_hit


def _plugin_entry(repo: Path) -> dict | None:
    sel = _plugin_selection(repo)
    return sel[1] if sel else None


def _installed_plugin_version(repo: Path) -> str | None:
    chosen = _plugin_entry(repo)
    if not chosen: return None
    install_path = chosen.get("installPath")
    if isinstance(install_path, str) and install_path:
        manifest = Path(install_path) / ".claude-plugin" / "plugin.json"
        try:
            mdata = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(mdata, dict) and isinstance(mdata.get("version"), str) and mdata["version"].strip():
                return mdata["version"].strip()
        except (OSError, ValueError): pass
    ver = chosen.get("version")
    return ver.strip() if isinstance(ver, str) and ver.strip() else None


_PLUGIN_PATHS = ("skills", "agents", "references", ".claude-plugin")


def _plugin_files_changed(repo: Path) -> bool:
    """True when the plugin files differ between the cached install's commit and this ap checkout."""
    entry, root = _plugin_entry(repo), Path(__file__).resolve().parents[2]
    sha = entry.get("gitCommitSha") if entry else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{7,40}", sha) or not (root / ".git").exists(): return False
    try:
        res = subprocess.run(["git", "-C", str(root), "diff", "--quiet", sha, "HEAD", "--", *_PLUGIN_PATHS],
                             capture_output=True, timeout=PROBE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError): return False
    return res.returncode == 1


def _dual_plugins(repo: Path) -> bool:
    """True when both agents-agent@* and legacy agent-pipeline@* installs apply to `repo` (user scope or this project)."""
    try: plugins = json.loads((_claude_config_dir() / "plugins" / "installed_plugins.json").read_text(encoding="utf-8")).get("plugins")
    except (OSError, ValueError, AttributeError): return False
    if not isinstance(plugins, dict): return False
    def applies(entries) -> bool:
        for e in entries if isinstance(entries, list) else ():
            if not isinstance(e, dict): continue
            if e.get("scope") == "user": return True
            if e.get("scope") in ("local", "project") and isinstance(e.get("projectPath"), str) and e["projectPath"]:
                try:
                    if Path(e["projectPath"]).resolve() == repo.resolve(): return True
                except (OSError, ValueError): pass
        return False
    has = lambda prefix: any(isinstance(k, str) and k.startswith(prefix) and applies(v) for k, v in plugins.items())
    return has("agents-agent@") and has("agent-pipeline@")


def _check_dual_plugins(repo: Path) -> status.Finding | None:
    if not _dual_plugins(repo): return None
    return status.Finding(
        "Both agents-agent and legacy agent-pipeline plugins are installed: invoke skills as `agents-agent:<skill>` to avoid mix-ups, "
        "and remove the legacy plugin once the new one works. Plugin installs and updates only become visible after restarting "
        "the Claude session (or reloading plugins).", "warn")


def _check_installed_skills(repo: Path) -> status.Finding | None:
    installed = _installed_plugin_version(repo)
    if not installed: return None
    key = (_plugin_selection(repo) or (NEW_PLUGIN_KEY,))[0]
    update = f"`claude plugin update {key}`"
    legacy = not key.startswith("agents-agent@")
    migrate = (f"to migrate to {NEW_PLUGIN_KEY}, run `claude plugin marketplace add {MARKETPLACE_SOURCE}` then "
               f"`claude plugin install {NEW_PLUGIN_KEY}` (the legacy install is left in place; remove it yourself once the new one works)")
    if legacy: update += f"; {migrate}"
    p_inst, p_cli = _parse_version(installed), _parse_version(__version__)
    if (p_inst is not None and p_cli is not None and p_inst == p_cli) or installed == __version__:
        if not _plugin_files_changed(repo):
            return status.Finding(f"Installed Claude plugin ({installed}) uses the legacy {key} identity; {migrate}.", "info") if legacy else None
        return status.Finding(
            f"Installed Claude plugin ({installed}) was cached from an older commit and the plugin files have changed since; "
            f"bump the version, then refresh with {update}.", "info")
    return status.Finding(
        f"Installed Claude plugin skills ({installed}) differ from aa CLI ({__version__}); "
        f"refresh with {update}.",
        "info",
    )


def _check_marketplace_path() -> status.Finding | None:
    """A folder marketplace that does not exist here (a shared config seen from another container)."""
    try: data = json.loads((_claude_config_dir() / "plugins" / "known_marketplaces.json").read_text(encoding="utf-8"))
    except (OSError, ValueError): return None
    if not isinstance(data, dict): return None
    mkt_name = next((k for k in ("agents-agent", "agent-pipeline", "agent-pipeline-local") if isinstance(data.get(k), dict)), None)
    entry = data.get(mkt_name) if mkt_name else None
    src = entry.get("source") if isinstance(entry, dict) else None
    path = src.get("path") if isinstance(src, dict) and src.get("source") == "directory" else None
    if not isinstance(path, str) or not path or Path(path).exists(): return None
    return status.Finding(
        f"The {mkt_name} plugin marketplace points at {path}, which does not exist here, so the plugin cannot load; "
        f"register it from GitHub: `claude plugin marketplace remove {mkt_name}`, then `claude plugin marketplace add {MARKETPLACE_SOURCE}` "
        "(see docs/install-and-update.md).", "info")


def _login_status(ex: str, cfg: Config) -> tuple[str, str]:
    provider = PROVIDERS[ex]
    act = f"Check {ex} setup in {PROVIDERS_DOC}."
    try:
        res = run_subprocess([_binary(provider.program), *provider.auth_command],
                             env=build_env(spec_for(ex, cfg), os.environ, cfg)[0], timeout=PROBE_TIMEOUT_S)
    except subprocess.TimeoutExpired: return "unknown (login check timed out)", act
    except FileNotFoundError: return "unknown (CLI not found)", f"Install {ex} using {PROVIDERS_DOC}."
    except (OSError, ValueError): return "unknown (could not start CLI)", act
    if provider.auth_format == "login_status":
        if res.returncode == 0: return _OK
        out_flag = res.returncode == 1 and "Not logged in" in (res.stdout + "\n" + res.stderr).splitlines()
    elif provider.auth_format == "logged_in":
        try: logged_in = json.loads(res.stdout)["loggedIn"]
        except (ValueError, TypeError, KeyError): return "unknown (Claude CLI did not return auth status)", act
        if res.returncode == 0 and logged_in is True: return _OK
        out_flag = res.returncode == 1 and logged_in is False
    else:
        return _OK if res.returncode == 0 else ("unknown (login check failed)", act)
    return ("not logged in", f"Sign in to {ex} using {PROVIDERS_DOC}.") if out_flag else ("unknown (login check failed)", act)


def _agy_status(cfg: Config) -> tuple[str, str]:
    act = f"Check agy sign-in in {PROVIDERS_DOC}."
    try: usage = probe_agy_usage(timeout=AGY_PROBE_TIMEOUT_S, keep_env=cfg.keep_env, explicit=True)
    except AgyProbeError as exc: return f"unknown ({exc.reason})", act
    except FileNotFoundError: return "unknown (CLI not found)", f"Install agy using {PROVIDERS_DOC}."
    except subprocess.TimeoutExpired: return "unknown (usage check timed out)", act
    except (OSError, ValueError): return "unknown (usage check failed)", act
    groups = usage.get("command", {}).get("data", {}).get("groups") if isinstance(usage, dict) else None
    return _OK if isinstance(groups, list) and groups else ("unknown (agy did not return account usage)", act)


def _profile_status(profile: ProfileCfg) -> tuple[str, str]:
    if not os.environ.get(profile.key_env): return "key missing", f"Set {profile.key_env} using {PROVIDERS_DOC}."
    act = f"Check provider endpoint and setup in {PROVIDERS_DOC}."
    try:
        base = urlsplit(profile.base_url)
        if base.scheme not in ("http", "https") or not base.hostname or base.username is not None or base.query or base.fragment:
            return "unknown (invalid provider base URL)", act
        models_check.probe_profile(profile, os.environ, PROBE_TIMEOUT_S)
    except models_check.ProbeError as exc:
        if (r := str(exc)) == "key rejected": return "key rejected", f"Replace {profile.key_env} using {PROVIDERS_DOC}."
        return (f"unknown ({r})", act) if r in ("redirect refused", "unreadable reply") or re.fullmatch(r"HTTP \d{3}", r) else ("unknown (unreachable)", act)
    except (HTTPException, OSError, ValueError): return "unknown (provider request failed)", act
    return _OK


def check_providers(cfg: Config) -> list[dict]:
    profiles = {p.executor: p for p in cfg.profiles.values()}
    out = []
    for ex in dict.fromkeys(cfg.enabled_executors):
        provider = PROVIDERS.get(ex)
        if ex in profiles:
            st, act = _profile_status(profiles[ex])
        elif provider and provider.auth_command:
            st, act = _agy_status(cfg) if provider.auth_format == "usage" else _login_status(ex, cfg)
        else:
            st, act = "unknown (no read-only login check)", f"Check {ex} in {PROVIDERS_DOC}."
        out.append({"executor": ex, "status": st, "action": act, "ok": st == "ok"})
    return out


def _cli_installed(program: str) -> bool:
    executors._INSTALLED.clear()
    return executors.program_installed(program)


def provider_table(cfg: Config, has_config: bool, quick: bool) -> list[dict]:
    """Every built-in and profile provider with enabled/installed flags; --quick skips auth/network probes."""
    enabled = list(dict.fromkeys(cfg.enabled_executors))
    live = {} if quick else {r["executor"]: r for r in check_providers(cfg)}
    names = list(dict.fromkeys([*PROVIDERS, *(p.executor for p in cfg.profiles.values()), *enabled]))
    out = []
    for ex in names:
        on = ex in enabled
        installed = _cli_installed(program_of(ex, cfg))
        if on and ex in live: row = dict(live[ex])
        elif on: row = {"executor": ex, "status": "ok" if installed else "unknown", "action": f"Run without --quick to check {ex} login.", "ok": True}
        else: row = {"executor": ex, "status": "disabled", "action": f"Enable {ex} under [accounts] enabled to use it.", "ok": True}
        row.update(executor=ex, enabled=on, installed=installed)
        if on and not installed and has_config:
            row.update(status="CLI not installed", ok=False, action=f"Install {program_of(ex, cfg)} using {PROVIDERS_DOC}.")
        elif not installed and row["status"] in ("ok", "disabled"):
            row.update(status="CLI not installed" if on else "disabled (CLI not installed)", ok=True)
        out.append(row)
    return out


def _in_container() -> bool:
    return os.path.exists("/.dockerenv") or any(os.environ.get(v) for v in ("REMOTE_CONTAINERS", "CODESPACES", "DEVCONTAINER"))


def _device(path: Path) -> int | None:
    p = Path(path).absolute()
    while True:
        try: return os.stat(p).st_dev
        except OSError:
            if p.parent == p: return None
            p = p.parent


def _container_findings(repo: Path) -> list[status.Finding]:
    root, out = _device(Path("/")), []
    for label, path in (("ap state home", quota_path().parent), ("worktree root", worktree.default_root(repo))):
        if root is not None and _device(path) == root:
            out.append(status.Finding(f"{label} {path} is on the container filesystem and is lost on rebuild: mount a volume there", "warn"))
    return out


def _userns_blocked() -> bool:
    if not shutil.which("unshare"): return False
    try: return subprocess.run(["unshare", "-U", "true"], capture_output=True, timeout=2).returncode != 0
    except (OSError, subprocess.SubprocessError): return True


def _mark_codex_sandbox(providers: list[dict]) -> None:
    row = next((p for p in providers if p["executor"] == "codex"), None)
    if row is None: return
    try:
        sandbox = executors.codex_sandbox()
    except ValueError as exc:
        row.update(status="invalid sandbox policy", ok=False, action=str(exc))
        return
    if sandbox == "danger-full-access" or not _userns_blocked(): return
    row.update(status="sandbox unavailable", ok=False,
               action=f"Codex cannot start its sandbox in this container. "
                      f"For dedicated AA containers, see the sandbox setup in {PROVIDERS_DOC}.")


def scan_candidate_backlogs(repo: Path) -> list[str]:
    found = [d for d in ("backlog/", "docs/backlog/") if (repo / d.rstrip("/")).is_dir()]
    names = {p.name.lower(): p.name for p in repo.iterdir() if p.is_file()}
    found += [names[k] for k in ("todo.md", "roadmap.md") if k in names]
    dirs = [
        (repo, ""),
        (repo / "backlog", "backlog/"),
        (repo / "docs", "docs/"),
        (repo / "docs" / "backlog", "docs/backlog/"),
        (repo / "tasks", "tasks/"),
        (repo / "tools", "tools/"),
        (repo / ".claude", ".claude/"),
    ]
    for parent_name in ("backlog", "docs"):
        parent = repo / parent_name
        if parent.is_dir():
            dirs += [(sub, f"{parent_name}/{sub.name}/") for sub in sorted(parent.iterdir())
                     if sub.is_dir() and not sub.name.startswith(".")]
    for base, prefix in dict.fromkeys(dirs):
        if base.is_dir():
            found += [f"{prefix}{p.name}" for p in sorted(base.glob("*.json"))
                      if p.is_file() and (p.name.lower() in _TASK_JSON_NAMES or _TASK_JSON_RE.search(p.stem))]
    return list(dict.fromkeys(found))


_PROFILE_CANDIDATES = ("docs/aa-profile.md", "docs/delivery-profile.md", "docs/ap-profile.md")


def repo_readiness(repo: Path, cfg: Config | None, has_config: bool) -> dict:
    detected_gate, candidates = init.discover_gate(repo), scan_candidate_backlogs(repo)
    configured_gate = cfg.project.gate if (has_config and cfg is not None) else None
    configured = cfg.project.profile if (has_config and cfg is not None) else None
    delivery = configured or next((n for n in _PROFILE_CANDIDATES if (repo / n).is_file()), None)
    return {"has_config": has_config, "configured_gate": configured_gate, "detected_gate": detected_gate,
            "delivery_profile": delivery, "candidate_backlogs": candidates, "needs_onboarding": (not has_config) or (bool(candidates) and not configured_gate)}


def register(sub) -> None:
    p = sub.add_parser("doctor", help="check repo readiness, orphans, and provider auth/quotas")
    p.add_argument("--fix", action="store_true", help="reclaim stale locks, mark orphan runs, remove clean stray worktrees")
    p.add_argument("--quick", action="store_true", help="skip slow live provider auth/quota/model probes")
    p.add_argument("--json", action="store_true", help="emit JSON output")


def _build_payload(repo: Path, cfg: Config, has_config: bool, findings: list, providers: list, quota_summary: dict, drift_note: str | None, container: bool = False) -> dict:
    problems = [f.line for f in findings if f.state == "problem"]
    return {
        **repo_readiness(repo, cfg, has_config), "container": {"detected": container}, "providers_ref": str(PROVIDERS_DOC), "problems": problems,
        "providers": providers, "findings": [{"state": f.state, "text": f.text} for f in findings],
        "quota": quota_summary, "model_drift": drift_note, "quota_path": str(quota_path()),
        "ok": not problems and all(p["ok"] or "no read-only login check" in p["status"] for p in providers),
    }


def run(args) -> int:
    repo = Path(args.repo)
    if not repo.is_dir(): return _fail(f"{repo}: not a directory", 2)
    has_config = (repo / CONFIG_FILENAME).is_file()
    try: cfg = load_config(repo, allow_missing=True)
    except (ConfigError, OSError, TypeError, ValueError) as exc: return _fail(f"invalid {CONFIG_FILENAME}: {exc} (see {PROVIDERS_DOC})", 2)
    findings = []
    if (repo / ".git").exists():
        try: findings = status.diagnose(repo, cfg, fix=args.fix)
        except OSError as exc: return _fail(f"doctor failed while accessing state: {exc}", 1)
        if has_config and not worktree._git(repo, "rev-parse", "--verify", "--quiet", f"{cfg.trunk}^{{commit}}", check=False):
            findings.append(status.Finding(f"[project] trunk = \"{cfg.trunk}\" in {CONFIG_FILENAME} does not resolve to a commit: set it to an existing branch"))
    skill_finding = _check_installed_skills(repo)
    if skill_finding is not None: findings.append(skill_finding)
    dual_finding = _check_dual_plugins(repo)
    if dual_finding is not None: findings.append(dual_finding)
    if has_config and cfg.project.profile and not (repo / cfg.project.profile).is_file():
        findings.append(status.Finding(f"[project] profile = \"{cfg.project.profile}\" in {CONFIG_FILENAME} does not exist: fix the path or remove it"))
    market_finding = _check_marketplace_path()
    if market_finding is not None: findings.append(market_finding)
    providers, quota_summary, drift_note = [], {}, None
    container = _in_container()
    if container: findings += _container_findings(repo)
    providers = provider_table(cfg, has_config, args.quick)
    if not args.quick:
        if container: _mark_codex_sandbox(providers)
        try:
            book, now = QuotaBook(repo, cfg.quota, readonly=True), time.time()
            quota_summary = {a: {"status": book.status(a, now), "headroom": round(book.headroom(a, now), 4)}
                             for a in sorted({*cfg.quota, *PROVIDERS})}
            if (not any(q.reserve_for_orchestrator for q in cfg.quota.values())
                    and any(book.utilization(a, now) for a in book.persisted_windows())):
                findings.append(status.Finding(
                    "Set quota.<account>.reserve_for_orchestrator to keep quota for the orchestrator.", "info"))
        except Exception: quota_summary = {}
        drift_note = status.models_note(cfg)
    findings += [status.Finding(f"{p['executor']} CLI is not installed: {p['action']}") for p in providers if p["enabled"] and not p["installed"] and not p["ok"]]
    roles = status.roles_section(cfg, down={p["executor"] for p in providers if not p["ok"]})
    findings += [status.Finding(f"no reviewer from another provider for {a}", "warn") for a in roles["review_gaps"]]
    if cfg.roles.orchestrator and cfg.roles.orchestrator in roles["workers"]:
        findings.append(status.Finding(
            f"orchestrator account {cfg.roles.orchestrator} also builds until reserve_at; "
            "list [roles] workers to keep builds off it", "info"))
    payload = {**_build_payload(repo, cfg, has_config, findings, providers, quota_summary, drift_note, container), "roles": roles}
    if args.json: print(json.dumps(payload)); return 0
    gate_label = payload["configured_gate"] or payload["detected_gate"] or "none"
    print(f"config: {'present' if has_config else 'missing'} | gate: {gate_label} | "
          f"backlogs: {', '.join(payload['candidate_backlogs']) or 'none'} | needs_onboarding: {payload['needs_onboarding']}")
    for line in [f.line for f in findings] + [f"{p['executor']}: {p['status']} — {p['action']}" for p in providers]: print(line)
    if drift_note: print(f"note: {drift_note}")
    print(f"providers guide: {PROVIDERS_DOC}")
    return 0
