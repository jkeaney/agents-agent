"""`aa init`: write a minimal `.agent-pipeline.toml` for a repository."""
from __future__ import annotations

import json, os, re, shutil, subprocess, tempfile, tomllib
from dataclasses import dataclass, field
from pathlib import Path

from ._resources import resource_dir
from .config import CONFIG_NAME, ConfigError, load_config

PROVIDERS_REF = resource_dir("references") / "providers.md"
ORCHESTRATE_SKILL = resource_dir("skills") / "orchestrate" / "SKILL.md"
AGENTS_BEGIN = b"<!-- BEGIN agent-pipeline -->"
AGENTS_END = b"<!-- END agent-pipeline -->"
NPM_PLACEHOLDER = "no test specified"


class InitRefused(Exception):
    """`aa init` refused before writing anything."""


@dataclass
class Result:
    code: int; lines: list[str]; data: dict = field(default_factory=dict)


def _git_branch(repo: Path) -> str | None:
    try: out = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "--short", "-q", "HEAD"], capture_output=True, text=True)
    except OSError: return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def discover_gate(repo: Path) -> str | None:
    repo = Path(repo)
    if (repo / "tools" / "run_tests.py").is_file(): return "python3 tools/run_tests.py"
    def read(name: str) -> str | None:
        try: return (repo / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError): return None
    if (pkg := read("package.json")) is not None:
        try: script = json.loads(pkg).get("scripts", {}).get("test")
        except (ValueError, AttributeError): script = None
        if isinstance(script, str) and script.strip() and NPM_PLACEHOLDER not in script: return "npm test"
    if (pyp := read("pyproject.toml")) is not None: return "python3 -m pytest" if "pytest" in pyp else "python3 -m unittest"
    if (repo / "pytest.ini").is_file(): return "python3 -m pytest"
    if (repo / "go.mod").is_file(): return "go test ./..."
    if (repo / "Cargo.toml").is_file(): return "cargo test"
    if (repo / "CMakeLists.txt").is_file():
        return "ctest --test-dir build --output-on-failure" if (repo / "build" / "CTestTestfile.cmake").is_file() else "ctest --output-on-failure"
    if (mk := read("Makefile")) is not None and re.search(r"^test\s*:", mk, re.M): return "make test"
    return None


def render_config(trunk: str, gate: str | None = None, *, never_send: list[str] | None = None,
                  worktree_setup: str | None = None, allow_metered: bool = False,
                  disabled: list[str] | None = None, default_class: str = "medium",
                  max_parallel: int = 3, quota_backoff_s: float = 600.0) -> str:
    gate_line = f'gate = {json.dumps(gate)}' if gate else '# gate = "python3 -m pytest"'
    wt_lines = [f"worktree_setup = {json.dumps(worktree_setup)}"] if worktree_setup else ['# worktree_setup = ""']
    backoff_val = int(quota_backoff_s) if float(quota_backoff_s).is_integer() else quota_backoff_s
    return "\n".join([
        "# Minimal agent-pipeline project config (.agent-pipeline.toml)", "",
        "[accounts]", '# enabled = ["claude", "qwen", "agy"]', "",
        "[models]", f"allow_metered = {'true' if allow_metered else 'false'}",
        f"disabled = {json.dumps(list(disabled or []))}", f"default_class = {json.dumps(default_class)}", "",
        "[limits]", f"max_parallel = {max_parallel}", f"quota_backoff_s = {backoff_val}", "",
        "[project]", f"trunk = {json.dumps(trunk)}", gate_line,
        f"never_send = {json.dumps(list(never_send or []))}", '# gate_written = ["Cargo.lock"]', *wt_lines, "",
    ])


def _set_project_value(text: str, key: str, value: str) -> str:
    """Edit a simple project assignment, rejecting changes to other data."""
    expected = tomllib.loads(text)
    expected.setdefault("project", {})[key] = value
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    header = next((i for i, line in enumerate(lines)
                     if re.match(r"^\s*\[project\]\s*(?:#.*)?$", line)), None)
    replacement = f"{key} = {json.dumps(value)}{newline}"
    if header is None:
        if lines and not lines[-1].endswith("\n"): lines[-1] += newline
        lines.extend([f"[project]{newline}", replacement])
    else:
        end = next((i for i in range(header + 1, len(lines))
                    if re.match(r"^\s*\[", lines[i])), len(lines))
        target = next((i for i in range(header + 1, end)
                       if re.match(rf"^\s*{re.escape(key)}\s*=", lines[i])), None)
        if target is None:
            if not lines[header].endswith("\n"): lines[header] += newline
            lines.insert(header + 1, replacement)
        else: lines[target] = replacement
    edited = "".join(lines)
    if tomllib.loads(edited) != expected: raise ValueError("project edit changed other data")
    return edited


def _guard_inside(repo: Path, path: Path) -> None:
    if not (path.is_symlink() or path.exists()): return
    root, real = repo.resolve(), path.resolve()
    if real != root and root not in real.parents:
        raise InitRefused(f"{path.name} resolves outside {root}; refusing to write through symlink")


def _write_atomic(path: Path, data: bytes) -> None:
    target = path.resolve()
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".ap-init-")
    try:
        with os.fdopen(fd, "wb") as fh: fh.write(data)
        if target.exists(): shutil.copymode(target, tmp)
        else: umask = os.umask(0); os.umask(umask); os.chmod(tmp, 0o666 & ~umask)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True); raise


def write_agents(repo: Path) -> tuple[str, str]:
    path = repo / "AGENTS.md"
    _guard_inside(repo, path)
    if not ORCHESTRATE_SKILL.is_file():
        return str(path), "unavailable"
    try:
        exists = path.exists()
        old = path.read_bytes() if exists else b""
        newline = b"\r\n" if b"\r\n" in old else b"\n"
        block = newline.join([
            AGENTS_BEGIN,
            b"When AP_RUN_ID is set, this process is an isolated `aa` worker in a task worktree. Execute only your assigned prompt within declared files, run the requested verification command, and report STATUS:. You must never invoke `aa`, run the `orchestrate` loop, edit the backlog, or commit, merge, or push to trunk.",
            b"When AP_RUN_ID is unset and asked to drive backlog delivery, use the installed agents-agent `orchestrate` skill (agents-agent:orchestrate). Read the project's Delivery Profile: [project] profile, docs/aa-profile.md, docs/ap-profile.md, or CLAUDE.md.",
            AGENTS_END,
        ])
        if old.count(AGENTS_BEGIN) != old.count(AGENTS_END) or old.count(AGENTS_BEGIN) > 1:
            raise InitRefused("AGENTS.md has invalid agent-pipeline markers; refusing to modify it")
        if AGENTS_BEGIN in old:
            start = old.index(AGENTS_BEGIN)
            end = old.index(AGENTS_END)
            if end < start: raise InitRefused("AGENTS.md has invalid agent-pipeline markers; refusing to modify it")
            new = old[:start] + block + old[end + len(AGENTS_END):]
            action = "unchanged" if new == old else "updated"
        else:
            new = old + (b"\n" if old and not old.endswith(b"\n") else b"") + block + b"\n"
            action = "appended" if exists else "created"
        if new != old or not exists: _write_atomic(path, new)
        return str(path), action
    except OSError as exc:
        raise InitRefused(f"cannot write {path}: {exc}") from None


def run(repo, *, trunk: str | None = None, gate: str | None = None, force: bool = False) -> Result:
    repo = Path(repo)
    if not (repo / ".git").exists(): raise InitRefused(f"{repo}: not a git repository root (no .git)")
    cfg_path = repo / CONFIG_NAME; _guard_inside(repo, cfg_path)
    if cfg_path.exists() and not force:
        try: cfg = load_config(repo)
        except ConfigError as exc: raise InitRefused(f"{CONFIG_NAME} exists but failed to load: {exc}") from None
        return Result(0, [f"{CONFIG_NAME}: kept (pass --force to overwrite)", "next: run `aa doctor --json`"],
                      {"config_path": str(cfg_path), "created": False, "trunk": cfg.project.trunk, "gate": cfg.project.gate, "next": "aa doctor --json"})
    prev_cfg, backup_path = None, None
    if cfg_path.exists() and force:
        backup_path = repo / f"{CONFIG_NAME}.bak"
        _guard_inside(repo, backup_path)
        try: prev_cfg = load_config(repo)
        except ConfigError: prev_cfg = None
    trunk_arg, gate_arg = trunk, gate
    if not (trunk := trunk or (prev_cfg.project.trunk if prev_cfg else None) or _git_branch(repo)):
        raise InitRefused("cannot detect trunk branch (detached HEAD?): pass --trunk BR")
    gate = gate if gate is not None else ((prev_cfg.project.gate if prev_cfg else None) or discover_gate(repo))
    if prev_cfg:
        text = cfg_path.read_bytes().decode("utf-8")
        try:
            if trunk_arg: text = _set_project_value(text, "trunk", trunk)
            if gate_arg is not None or (not prev_cfg.project.gate and gate):
                text = _set_project_value(text, "gate", gate)
        except (ValueError, TypeError):
            prev_cfg = None
            text = render_config(trunk, gate)
    else:
        text = render_config(trunk, gate)
    with tempfile.TemporaryDirectory(prefix="ap-init-") as td:
        (Path(td) / CONFIG_NAME).write_text(text, encoding="utf-8")
        try: load_config(Path(td))
        except ConfigError as exc: raise InitRefused(f"rendered config failed validation: {exc}") from None
    if backup_path is not None:
        try: _write_atomic(backup_path, cfg_path.read_bytes())
        except OSError as exc: raise InitRefused(f"cannot write backup {backup_path}: {exc}") from None
    try: _write_atomic(cfg_path, text.encode("utf-8"))
    except OSError as exc: raise InitRefused(f"cannot write {cfg_path}: {exc}") from None
    lines = [f"{CONFIG_NAME}: written (trunk={trunk}, gate={gate!r})" if gate else f"{CONFIG_NAME}: written (trunk={trunk}, no gate detected)"]
    if backup_path is not None:
        lines.append(f"backup: previous config saved to {backup_path.name}" +
                     (" (previous file was not carried over)" if prev_cfg is None else ""))
    lines.append("next: run `aa doctor --json` (or invoke the onboarding skill) to verify provider auth/quotas and repo setup")
    data = {"config_path": str(cfg_path), "created": True, "trunk": trunk, "gate": gate, "next": "aa doctor --json"}
    if backup_path is not None:
        data["backup"] = str(backup_path)
    return Result(0, lines, data)
