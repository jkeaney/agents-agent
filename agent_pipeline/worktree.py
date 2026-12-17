"""Executor worktrees: creation, never_send filtering, diff-stat, and cleanup."""
from __future__ import annotations

import fnmatch, json, os, re, shutil, subprocess, sys, tempfile
from contextlib import ExitStack
from pathlib import Path

from .config import Config, render
from .executors import run_subprocess
from .state import state_dir

_UNSAFE, SETUP_TIMEOUT = re.compile(r"[^A-Za-z0-9._-]"), 120
_IDENT = ["-c", "user.name=agent-pipeline", "-c", "user.email=agent-pipeline@localhost", "-c", "commit.gpgsign=false"]
RUN_META_DIR = ".ap-run"
is_run_meta = lambda path: path == RUN_META_DIR or path.startswith(f"{RUN_META_DIR}/")


def ignore_run_meta(wt: Path) -> None:
    """Append `/.ap-run/` to the git exclude file the worktree reads (idempotent)."""
    rel = _git(wt, "rev-parse", "--git-path", "info/exclude")
    path = Path(rel) if Path(rel).is_absolute() else Path(wt) / rel
    line = f"/{RUN_META_DIR}/"
    try: text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError: text = ""
    if line in text.splitlines(): return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh: fh.write(("" if not text or text.endswith("\n") else "\n") + line + "\n")


class BaseMismatch(Exception): pass
class WorktreeExists(Exception): pass
class SetupFailed(Exception): pass


safe_id = lambda ident: _UNSAFE.sub("-", ident)
branch_for = lambda ident: f"task/{safe_id(ident)}"


def _git(repo: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and res.returncode != 0: raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {res.stderr.strip()}")
    return res.stdout.strip()


def default_root(repo: Path) -> Path:
    return Path(env) if (env := os.environ.get("AP_WORKTREE_ROOT")) else Path.home() / ".cache" / "agent-pipeline" / safe_id(Path(repo).name)


_branch_exists = lambda repo, branch: subprocess.run(["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], capture_output=True).returncode == 0
_checked_out = lambda repo, branch: f"branch refs/heads/{branch}" in _git(repo, "worktree", "list", "--porcelain", check=False).splitlines()


def _resolve_base(repo: Path, cfg: Config, base: str | None) -> str:
    if base is not None: return _git(repo, "rev-parse", "--verify", f"{base}^{{commit}}")
    try: return _git(repo, "rev-parse", "--verify", f"{cfg.trunk}^{{commit}}")
    except RuntimeError: return _git(repo, "rev-parse", "--verify", "HEAD^{commit}")


def _sparse_negation(pattern: str) -> str:
    p = pattern.strip().lstrip("!")
    while p.startswith("./"):
        p = p[2:]
    if "/" in p.rstrip("/") and not p.startswith(("/", "*")):
        p = "/" + p
    return f"!{p}"


def make_sparse(path: Path, cfg: Config) -> None:
    if cfg.never_send:
        pats = [neg for p in cfg.never_send if (neg := _sparse_negation(p)) != "!"]
        if pats:
            _git(Path(path), "sparse-checkout", "set", "--no-cone", "/*", *pats)


def _run_setup(template: str, ident: str, path: Path, repo: Path) -> None:
    common = _git(repo, "rev-parse", "--git-common-dir")
    common_dir = Path(common) if Path(common).is_absolute() else (repo / common)
    argv = render(template, id=ident, path=os.path.abspath(path), repo=os.path.abspath(repo), common_dir=str(common_dir))
    try: res = run_subprocess(argv, cwd=path, timeout=SETUP_TIMEOUT)
    except OSError as exc: raise SetupFailed(f"worktree_setup could not start: {exc}") from None
    except subprocess.TimeoutExpired: raise SetupFailed(f"worktree_setup timed out after {SETUP_TIMEOUT} s") from None
    if res.returncode != 0: raise SetupFailed(f"worktree_setup exited {res.returncode}: {res.stderr.strip()}")


def _wall_record(repo: Path, ident: str) -> Path:
    return state_dir(repo, create=False) / "wall" / safe_id(ident)


def wall_info(repo: Path, ident: str) -> tuple[str, str, bytes] | None:
    """Return the real base, filtered commit, and raw NUL-separated paths."""
    if safe_id(ident) in ("", ".", ".."): return None
    try: data = (_wall_record(repo, ident) / "base").read_bytes()
    except FileNotFoundError: return None
    base, filtered, withheld = data.split(b"\n", 2)
    return base.decode("ascii"), filtered.decode("ascii"), withheld


def _never_send_matches(patterns: list[str], names: bytes) -> bytes:
    """NUL-separated names, among `names` (NUL-separated), that match a never_send pattern.

    Runs in a throwaway, empty repository so the subject's own .gitignore (or any other
    ignore source) cannot influence the match - only `patterns` decide.
    """
    with tempfile.TemporaryDirectory() as tmp:
        excludes, matcher = (Path(tmp) / name for name in ("excludes", "matcher"))
        # Skip whitespace-only patterns. Gitignore interprets ! and #.
        excludes.write_text("\n".join(p for p in patterns if p.strip()) + "\n", encoding="utf-8")
        matcher.mkdir()
        _git(matcher, "init", "-q", "--template=")
        matches = subprocess.run(
            ["git", "-C", str(matcher), "-c", f"core.excludesFile={excludes}",
             "check-ignore", "--no-index", "-z", "--stdin"], input=names, capture_output=True,
        )
        if matches.returncode != 1: matches.check_returncode()
        return matches.stdout


def _filtered_base(repo: Path, base: str, patterns: list[str]) -> tuple[str, bytes]:
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        env = {**os.environ, "GIT_INDEX_FILE": str(index)}

        def run(*args: str, data: bytes | None = None):
            return subprocess.run(["git", "-C", str(repo), *args], input=data,
                                  capture_output=True, env=env, check=True)

        names = run("ls-tree", "-rz", "--name-only", base).stdout
        matched = _never_send_matches(patterns, names)
        run("read-tree", "--no-sparse-checkout", base)
        if matched: run("update-index", "-z", "--force-remove", "--stdin", data=matched)
        tree = run("write-tree").stdout.strip().decode("ascii")
        return _git(repo, *_IDENT, "commit-tree", tree, "-m", "ap: filtered base"), matched


def tree_types(repo: Path, base_sha: str) -> dict[str, str]:
    """Every path in the git tree at `base_sha` (directories included) mapped to its type: blob, tree or commit."""
    res = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-t", "-z", base_sha], capture_output=True)
    if res.returncode != 0: raise RuntimeError(f"git ls-tree failed in {repo}: {res.stderr.decode(errors='replace').strip()}")
    types = {}
    for entry in filter(None, res.stdout.split(b"\0")):
        meta, path = entry.split(b"\t", 1)
        types[os.fsdecode(path)] = meta.split(b" ")[1].decode("ascii")
    return types


def scope_path(raw: str, never_send: list[str] | tuple[str, ...] = ()) -> str:
    """Normalise a declared task path to repo-relative POSIX form, or raise ValueError saying why it is unsafe."""
    if not raw.strip(): raise ValueError("empty path")
    if "\\" in raw or "\0" in raw: raise ValueError(f"{raw!r}: backslashes and NUL bytes are not allowed")
    if raw.startswith("/"): raise ValueError(f"{raw}: absolute paths are not allowed")
    segments = raw.split("/")
    if ".." in segments: raise ValueError(f"{raw}: '..' segments are not allowed")
    if not (norm := "/".join(seg for seg in segments if seg not in ("", "."))): raise ValueError(f"{raw}: not a path inside the repository")
    if is_run_meta(norm): raise ValueError(f"{raw}: {RUN_META_DIR} is reserved for run metadata")
    if never_send and (_matches_any(norm, never_send) or _never_send_matches(list(never_send), norm.encode() + b"\0")):
        raise ValueError(f"{raw}: matches never_send")
    return norm


def _wall_unsupported(repo: Path, base: str) -> str | None:
    """One-line reason wall mode cannot handle this base's tree, or None."""
    result = subprocess.run(["git", "-C", str(repo), "ls-tree", "-r", "-z", base], capture_output=True, check=True)
    entries = [e for e in result.stdout.split(b"\0") if e]
    gitattributes = []
    for entry in entries:
        meta, path = entry.split(b"\t", 1)
        if meta.split(b" ", 1)[0] == b"160000":
            return f"wall mode cannot handle a submodule ({os.fsdecode(path)}); use the default (sparse) never_send mode"
        if path == b".gitmodules":
            return "wall mode cannot handle a .gitmodules file; use the default (sparse) never_send mode"
        if path.rsplit(b"/", 1)[-1] == b".gitattributes":
            gitattributes.append(os.fsdecode(path))
    for path in gitattributes:
        if "filter=lfs" in _git(repo, "show", f"{base}:{path}"):
            return f"wall mode cannot handle Git LFS ({path} sets filter=lfs); use the default (sparse) never_send mode"
    return None


def create(repo: Path, cfg: Config, ident: str, external: bool = True, root: Path | None = None, *, base: str | None = None) -> tuple[Path, str]:
    repo, root = Path(repo), Path(root) if root is not None else default_root(Path(repo))
    path, branch = root / safe_id(ident), branch_for(ident)
    conflict = f"worktree {path} or branch {branch} already exists"
    if path.exists() or _branch_exists(repo, branch): raise WorktreeExists(conflict)
    base_sha = _resolve_base(repo, cfg, base)
    if cfg.never_send and cfg.project.never_send_mode == "wall" and (cause := _wall_unsupported(repo, base_sha)) is not None:
        raise RuntimeError(cause)
    record = _wall_record(repo, ident)
    if record.exists(): raise WorktreeExists(conflict)
    root.mkdir(parents=True, exist_ok=True)
    expected = base_sha
    with ExitStack() as cleanup:
        if cfg.never_send and cfg.project.never_send_mode == "wall":
            record.parent.mkdir(parents=True, exist_ok=True)
            for directory in (path, record):
                try: directory.mkdir()
                except FileExistsError: raise WorktreeExists(conflict) from None
                cleanup.callback(shutil.rmtree, directory, ignore_errors=True)
            expected, withheld = _filtered_base(repo, base_sha, cfg.never_send)
            fmt = _git(repo, "rev-parse", "--show-object-format")
            _git(path, "init", "-q", "--template=", f"--object-format={fmt}")
            _git(repo, "push", "-q", "--no-follow-tags", str(path.resolve()), f"{expected}:refs/heads/{branch}")
            _git(path, "checkout", "-q", branch)
            (record / "base").write_bytes(f"{base_sha}\n{expected}\n".encode("ascii") + withheld)
            (record / "worker").write_bytes(os.fsencode(path.resolve()))
            (record / "patterns").write_text(json.dumps(cfg.never_send), encoding="utf-8")
        else:
            sparse = bool(external and cfg.never_send)
            _git(repo, "worktree", "add", "-q", "-b", branch, *(["--no-checkout"] if sparse else []), str(path), base_sha)
            cleanup.callback(remove, repo, path, branch)
            if sparse: make_sparse(path, cfg); _git(path, "reset", "-q", "--hard")
        if (head := _git(path, "rev-parse", "HEAD")) != expected: raise BaseMismatch(f"worktree HEAD {head} != {expected}")
        if cfg.worktree_setup: _run_setup(cfg.worktree_setup, ident, path, repo)
        cleanup.pop_all()
    return path, base_sha


def _strip_dot_slash(s: str) -> str:
    while s.startswith("./"):
        s = s[2:]
    return s


def _matches_any(rel_path: str, patterns: list[str] | tuple[str, ...]) -> bool:
    norm = _strip_dot_slash(rel_path).lstrip("/")
    if not norm:
        return False
    parts = norm.split("/")
    for raw in patterns:
        pat = _strip_dot_slash(raw.strip())
        if not pat:
            continue
        anchored = "/" in pat.rstrip("/")
        if pat.startswith("/"):
            pat = pat[1:]
        dir_only = pat.endswith("/")
        core = pat.rstrip("/")
        if not core:
            continue
        if anchored:
            if not dir_only and fnmatch.fnmatch(norm, core):
                return True
            if any(fnmatch.fnmatch("/".join(parts[:i]), core) for i in range(1, len(parts))):
                return True
        else:
            if any(fnmatch.fnmatch(comp, core) for comp in parts[:-1]):
                return True
            if not dir_only and fnmatch.fnmatch(parts[-1], core):
                return True
    return False


def _wall_match(repo: Path, wt: Path) -> tuple[str, Path] | None:
    """(ident, record dir) whose recorded worker marker points at wt, else None.

    Identity comes from the wall record kept in the main repository, never from the
    worker's branch name: the worker controls its branch and may detach or switch it.
    """
    target = os.fsencode(Path(wt).resolve())
    try: records = sorted((state_dir(repo, create=False) / "wall").iterdir())
    except OSError: return None
    for record in records:
        if not record.is_dir(): continue
        ident = record.name
        if ident != safe_id(ident) or ident in ("", ".", ".."): continue
        try:
            if (record / "worker").read_bytes() == target: return ident, record
        except OSError: continue
    return None


def _wall_patterns(repo: Path, ident: str) -> list[str]:
    try: return json.loads((_wall_record(repo, ident) / "patterns").read_text(encoding="utf-8") or "[]")
    except (OSError, UnicodeError) as exc:
        raise RuntimeError("wall mode patterns record is unreadable; recreate the wall worker") from exc


def _wall_of(repo: Path | None, wt: Path) -> tuple[str, str, str, bytes, list[str]] | None:
    """(ident, real base, filtered commit, withheld paths, never_send patterns) for repo's wall worker, else None."""
    if repo is None or not wt.is_dir(): return None
    if (match := _wall_match(repo, wt)) is None: return None
    ident, _record = match
    if (info := wall_info(repo, ident)) is None: return None
    return (ident, *info, _wall_patterns(repo, ident))


def _wall_return(repo: Path, wt: Path, wall: tuple[str, str, str, bytes, list[str]], message: str) -> str | None:
    """Bring the worker's commit back to repo as task/<ident>, restoring withheld paths from the real base.

    Any path matching a never_send pattern that is not one of the recorded withheld paths (a
    file the worker newly created there) is dropped, never restored - same for a gitlink the
    worker added, since wall mode cannot wall a submodule's own content.
    """
    ident, base, filtered, withheld, patterns = wall
    head = _git(wt, "rev-parse", "HEAD")
    if head == filtered: return None
    branch = branch_for(ident)
    # Fetch HEAD, not refs/heads/<branch>: the worker may have detached or switched branches.
    _git(repo, "-c", "fetch.fsckObjects=true", "fetch", "-q", str(wt.resolve()), "HEAD")
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}

        def run(*args: str, data: bytes | None = None):
            res = subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True, env=env)
            if res.returncode != 0:
                raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {res.stderr.decode('utf-8', 'replace').strip()}")
            return res

        run("read-tree", f"{head}^{{tree}}")
        entries = [e for e in run("ls-tree", "-r", "-z", head).stdout.split(b"\0") if e]
        meta = {p for e in entries if is_run_meta(os.fsdecode(p := e.split(b"\t", 1)[1]))}
        gitlinks = {e.split(b"\t", 1)[1] for e in entries if e.split(b" ", 1)[0] == b"160000"}
        names = b"".join(e.split(b"\t", 1)[1] + b"\0" for e in entries)
        matched = set(p for p in _never_send_matches(patterns, names).split(b"\0") if p) if patterns and names else set()
        if meta:
            run("update-index", "-z", "--force-remove", "--stdin", data=b"".join(p + b"\0" for p in meta))
        if dropped := (gitlinks | matched) - meta:
            run("update-index", "-z", "--force-remove", "--stdin", data=b"".join(p + b"\0" for p in dropped))
            shown = ", ".join(sorted(p.decode("utf-8", "replace") for p in dropped))
            print(f"ap: wall mode dropped on return (not safe to carry back): {shown}", file=sys.stderr)
        if withheld:
            names = set(withheld.split(b"\0")) - {b""}
            base_entries = run("ls-tree", "-r", "-z", base).stdout
            keep = b"".join(e + b"\0" for e in base_entries.split(b"\0") if e and e.split(b"\t", 1)[1] in names)
            if keep: run("update-index", "-z", "--index-info", data=keep)
        tree = run("write-tree").stdout.strip().decode("ascii")
    if _branch_exists(repo, branch) and _git(repo, "rev-parse", f"{branch}^{{tree}}") == tree:
        return _git(repo, "rev-parse", branch)
    if not _branch_exists(repo, branch) and _git(repo, "rev-parse", f"{base}^{{tree}}") == tree:
        return None
    task = _git(repo, *_IDENT, "commit-tree", tree, "-p", base, "-m", message)
    _git(repo, "update-ref", f"refs/heads/{branch}", task)
    return task


def snapshot(wt: Path, message: str, *, exclude: list[str] | tuple[str, ...] | None = None, repo: Path | None = None, excluded: list[str] | None = None) -> str | None:
    wt = Path(wt)
    if not wt.is_dir(): return None
    wall = _wall_of(repo, wt)
    _git(wt, "add", "-A", "--sparse")
    # Drop run metadata from the index, including any the worker committed, so the snapshot removes it.
    _git(wt, "rm", "-r", "--cached", "-q", "--ignore-unmatch", "--sparse", "--", RUN_META_DIR)
    res = subprocess.run(["git", "-C", str(wt), "diff", "--cached", "--name-only", "-z"], capture_output=True, text=True)
    staged = [p for p in res.stdout.split("\0") if p and not is_run_meta(p)] if res.returncode == 0 else []
    if exclude:
        if drop := [p for p in staged if _matches_any(p, exclude)]:
            if excluded is not None: excluded.extend(drop)
            _git(wt, "reset", "-q", "HEAD", "--", *drop, check=False)
    snap = None
    if _git(wt, "diff", "--cached", "--name-only", "-z", check=False):
        _git(wt, *_IDENT, "commit", "-q", "--no-verify", "-m", message)
        snap = _git(wt, "rev-parse", "HEAD")
    # In wall mode the wall-local commit never leaves the wall; None from _wall_return means no snapshot.
    if wall is not None: return _wall_return(repo, wt, wall, message)
    return snap


def diff_stat(wt: Path, base: str | None = None, *, repo: Path | None = None) -> dict:
    wt, empty = Path(wt), {"files": 0, "insertions": 0, "deletions": 0, "paths": []}
    if not wt.is_dir() or not base: return empty
    if (wall := _wall_of(repo, wt)) is not None:
        ident, _real, filtered, _withheld, _patterns = wall
        branch = branch_for(ident)
        if _branch_exists(repo, branch):
            cmd = ["git", "-C", str(repo), "diff", "--numstat", "-z", base, branch]
        else:
            cmd = ["git", "-C", str(wt), "diff", "--numstat", "-z", filtered, "HEAD"]
    else:
        cmd = ["git", "-C", str(wt), "diff", "--numstat", "-z", base, "HEAD"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0: return empty
    ins, dels, paths = 0, 0, []
    tokens = iter(res.stdout.split("\0"))
    for tok in tokens:
        if not tok or len(parts := tok.split("\t", 2)) != 3:
            continue
        path = parts[2]
        if not path:
            old_path = next(tokens, "")
            path = next(tokens, "") or old_path
        if not path or is_run_meta(path):
            continue
        ins += int(parts[0]) if parts[0].isdigit() else 0
        dels += int(parts[1]) if parts[1].isdigit() else 0
        paths.append(path)
    return {"files": len(paths), "insertions": ins, "deletions": dels, "paths": paths}


def _admin_dir(repo: Path, wt: Path) -> Path | None:
    if not (common := _git(repo, "rev-parse", "--git-common-dir", check=False)): return None
    base, target = (Path(common) if Path(common).is_absolute() else Path(repo) / common), Path(wt).resolve()
    for admin in sorted((base / "worktrees").glob("*")):
        try:
            if Path((admin / "gitdir").read_text().strip()).parent.resolve() == target: return admin
        except OSError: continue
    return None


def remove(repo: Path, wt: Path, branch: str) -> None:
    repo, wt = Path(repo), Path(wt)
    if (match := _wall_match(repo, wt)) is not None:
        _ident, record = match
        if wt.exists(): shutil.rmtree(wt)
        shutil.rmtree(record, ignore_errors=True)
        if branch and _branch_exists(repo, branch) and not _checked_out(repo, branch):
            _git(repo, "branch", "-D", branch, check=False)
        return
    _git(repo, "worktree", "remove", "--force", str(wt), check=False)
    if (admin := _admin_dir(repo, wt)) is not None and not wt.exists(): shutil.rmtree(admin, ignore_errors=True)
    if branch and _branch_exists(repo, branch) and not _checked_out(repo, branch): _git(repo, "branch", "-D", branch, check=False)
