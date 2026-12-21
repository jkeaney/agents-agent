"""`ap run` (alias `build`): route a prompt to an isolated worktree and spawn a supervisor."""
from __future__ import annotations

import hashlib, json, re, socket, sys, time, uuid
from contextlib import suppress
from pathlib import Path

from .. import state, supervisor, worktree
from ..config import CLASS_DEADLINES, Config, ConfigError, normalize_task_class
from ..executors import PROFILE_PREFIX, codex_sandbox, default_effort_for, spec_for
from ..scoring.log import read_log
from ..selection.catalogue import load_catalogue, model_family
from ..selection.route import NON_MODEL_CAUSES, automatic_effort, is_review_item
from ..state import (LIVENESS_STATES, AmbiguousRun, RunRecord, list_runs, resolve_run, role_fields, save_run,
                     state_dir)
from .common import _driver_errors, _fail, _load

VERB = "run"
LANES = ("routine", "deep_technical", "skills_prompts", "provider_drift")
REASON_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


def register(sub) -> None:
    p = sub.add_parser("run", aliases=["build"], help="dispatch a prompt to an isolated worktree")
    p.add_argument("prompt_pos", nargs="?", default=None, metavar="PROMPT", help="inline prompt text")
    p.add_argument("--prompt", metavar="FILE|-", help="read prompt from FILE, or '-' for stdin")
    p.add_argument("--task-class", dest="task_class", default=None, choices=("small", "medium", "large", "light", "standard", "heavy"), help="task class (small|medium|large; aliases: light|standard|heavy)")
    p.add_argument("--model", default=None, help="model key or executor/model_id (default: router recommendation)")
    p.add_argument("--effort", default=None, help="reasoning effort override")
    p.add_argument("--notes", metavar="FILE|TEXT", default=None, help="rework notes prepended at TOP of prompt")
    p.add_argument("--item", "--id", dest="item_id", default=None, help="optional item/task label")
    p.add_argument("--base", default=None, help="base git ref for worktree (default: trunk or HEAD)")
    p.add_argument("--role", choices=("worker", "reviewer"), default="worker",
                   help="worker builds (default); reviewer reviews the run named by --of")
    p.add_argument("--of", default=None, metavar="RUN_OR_ITEM", help="with --role reviewer: the builder run to review")
    p.add_argument("--lane", default=None, help="specialist lane, recorded only: " + "|".join(LANES))
    p.add_argument("--reason", default=None, help="why a model was named by hand, recorded only: code matching [a-z0-9_-]{1,32}")
    p.add_argument("--files", action="append", default=None, metavar="PATHS", help="existing repo-relative paths in scope (repeatable or comma-separated)")
    p.add_argument("--new-file", dest="new_file", action="append", default=None, metavar="PATHS", help="repo-relative paths the task may create (repeatable or comma-separated)")
    p.add_argument("--resource", action="append", default=None, metavar="NAMES", help="named [limits.resources] the run queues for before its provider starts (repeatable or comma-separated)")
    p.add_argument("--require-path", dest="require_path", action="append", default=None, metavar="PATHS", help="extra existing paths (verify scripts, fixtures) that must exist at the base (repeatable or comma-separated)")


def _read_text(raw: str, *, from_file_flag: bool = False,
               fingerprint: bool = False) -> tuple[str | None, str | None, int | None]:
    source = None
    try:
        if from_file_flag and raw == "-":
            text = sys.stdin.read()
        elif from_file_flag or Path(raw).is_file():
            text = Path(raw).read_text(encoding="utf-8")
            if fingerprint: source = Path(raw).read_bytes()
        else:
            text = raw
    except (OSError, UnicodeDecodeError) as exc:
        return None, None, _fail(f"cannot read input: {exc}", 2)
    cleaned = text.strip()
    if not cleaned:
        return None, None, _fail("input text is empty", 2)
    prompt_sha = None
    if fingerprint:
        prompt_sha = hashlib.sha256(source if source is not None else text.encode("utf-8")).hexdigest()[:12]
    return cleaned, prompt_sha, None


def _resolve_model(repo: Path, cfg: Config, model_arg: str | None, effort_arg: str | None, task_class: str,
                   prompt_tokens: int, exclude: set[str] | None = None, pool_exclude: set[str] | None = None,
                   none_reason: str | None = None):
    catalogue, explore, basis, rec_effort, route_reason = load_catalogue(), False, "manual", None, "explicit"
    if model_arg is None:
        from ..selection.route import recommend
        rec = recommend(repo, cfg, task_class=task_class, prompt_tokens=prompt_tokens, exclude=(exclude or set()) | (pool_exclude or set()) or None)
        if exclude and not rec.model:
            rec = recommend(repo, cfg, task_class=task_class, prompt_tokens=prompt_tokens, exclude=pool_exclude or None)
        model_arg, rec_effort, explore, route_reason = rec.model, rec.effort, rec.exploratory, rec.reason
        if not model_arg: raise ConfigError(none_reason or route_reason or "no eligible models available")
        basis = "explore" if explore else "recommended"
    if model_arg in catalogue:
        chosen = catalogue[model_arg]
    elif "/" in model_arg:
        ex, _, mid = model_arg.partition("/")
        chosen = next((m for m in catalogue.values() if m.executor == ex and mid in (m.key, m.model_id)), None)
        if chosen is None:
            spec = spec_for(ex, cfg)
            eff = effort_arg or rec_effort or default_effort_for(ex)
            if eff == "default": eff = default_effort_for(ex)
            return ex, mid, spec.account, (eff if effort_arg and effort_arg != "default" else automatic_effort(eff)), explore, basis, route_reason
    else:
        chosen = next((m for m in catalogue.values() if m.model_id == model_arg), None)
    if chosen is None: raise ConfigError(f"unknown model {model_arg!r}")
    spec = spec_for(chosen.executor, cfg)
    eff = effort_arg or rec_effort or chosen.default_effort or default_effort_for(chosen.executor)
    if spec.profile and not chosen.takes_effort_flag: eff = "none"
    if eff == "default": eff = default_effort_for(chosen.executor)
    return chosen.executor, chosen.model_id, (spec.account if spec.profile else chosen.account), (eff if effort_arg and effort_arg != "default" else automatic_effort(eff)), explore, basis, route_reason


def _declared(cfg: Config, args, attr: str, flag: str) -> list[str]:
    """Normalised, de-duplicated paths from a repeatable, comma-separated flag; ValueError names the bad one."""
    out: list[str] = []
    for value in getattr(args, attr, None) or []:
        for token in value.split(","):
            try: path = worktree.scope_path(token.strip(), cfg.never_send)
            except ValueError as exc: raise ValueError(f"{flag}: {exc}") from None
            if path not in out: out.append(path)
    return out


def _resources(cfg: Config, args) -> list[str]:
    """Sorted, de-duplicated `--resource` names; ValueError names one not in `[limits.resources]`."""
    names = {t.strip() for value in getattr(args, "resource", None) or [] for t in value.split(",") if t.strip()}
    if bad := sorted(n for n in names if n not in cfg.limits.resources):
        declared = ", ".join(sorted(cfg.limits.resources)) or "none"
        raise ValueError(f"--resource {bad[0]} is not declared in [limits.resources] (declared: {declared})")
    return sorted(names)


_nested = lambda a, b: a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _check_scope(repo: Path, cfg: Config, base_ref: str | None, base_sha: str, files: list[str], new: list[str], required: list[str]) -> str | None:
    """First reason this task package is stale or overlaps a live run, or None. Reads only; writes nothing."""
    at = f"{base_ref or cfg.trunk} ({base_sha})"
    if files or new or required:
        types = worktree.tree_types(repo, base_sha)
        for flag, paths in (("--files", files), ("--require-path", required)):
            if missing := next((p for p in paths if p not in types), None): return f"{flag} path {missing} does not exist at {at}"
        for path in new:
            if path in types and path not in files: return f"--new-file path {path} already exists at {at}"
            parts = path.split("/")
            for i in range(1, len(parts)):
                if types.get(prefix := "/".join(parts[:i]), "tree") != "tree": return f"--new-file path {path}: parent {prefix} is not a directory at {at}"
    mine = files + [p for p in new if p not in files]
    for other in state.in_flight(repo):
        theirs = [*(other.scope_files or ()), *(other.new_files or ())]
        if clash := [p if p in theirs else f"{p} (overlaps {next(t for t in theirs if _nested(p, t))})" for p in mine if any(_nested(p, t) for t in theirs)]:
            return f"{other.run_id} is in flight on overlapping path(s): {', '.join(clash)}"
    return None


def _prior_rework(repo: Path, item_id: str | None) -> RunRecord | None:
    if not item_id: return None
    matches = [r for r in list_runs(repo) if r.item_id == item_id]
    # Newest first: skip abandoned retries and rework runs whose branch is gone; a landing ends the chain.
    for r in sorted(matches, key=lambda r: (r.started, r.run_id), reverse=True):
        if r.state == "abandoned" or r.outcome == "abandoned": continue
        if r.state == "landed" or r.outcome == "landed": return None
        if r.state == "rework" or r.outcome == "rework":
            if r.branch and worktree._branch_exists(repo, r.branch): return r
            continue
        return None
    return None


def _rework_cause(repo: Path, prior: RunRecord) -> str | None:
    if prior.cause:
        return prior.cause
    for event in reversed(read_log(repo)):
        if event["run_id"] == prior.run_id and (event["event"] == "rework" or event.get("outcome") == "rework"):
            return event.get("cause")
    return None


def _builder_run(repo: Path, ident: str | None) -> tuple[RunRecord | None, str, int | None]:
    """The finished builder run a reviewer reviews, and its account; or an exit code."""
    if not ident: return None, "", _fail("--role reviewer needs --of RUN_OR_ITEM", 2)
    try: builder = resolve_run(repo, ident)
    except AmbiguousRun as exc: return None, "", _fail(str(exc), 2)
    except (OSError, ValueError, FileNotFoundError): return None, "", _fail(f"{ident}: no such run", 2)
    if builder.state in LIVENESS_STATES:
        return None, "", _fail(f"{builder.run_id}: builder run is still live (state={builder.state})", 2)
    if not builder.branch or not worktree._branch_exists(repo, builder.branch):
        return None, "", _fail(f"{builder.run_id}: builder run has no snapshot branch", 2)
    account = builder.account or next((m.account for m in load_catalogue().values()
                                       if builder.model and builder.model in (m.key, m.model_id)), "")
    if not account: return None, "", _fail(f"{builder.run_id}: cannot tell the builder's account", 2)
    return builder, account, None


@_driver_errors
def run(args) -> int:
    if args.prompt is not None: prompt, prompt_sha, err = _read_text(args.prompt, from_file_flag=True, fingerprint=True)
    elif args.prompt_pos is not None: prompt, prompt_sha, err = _read_text(args.prompt_pos, fingerprint=True)
    else: return _fail("a prompt is required (positional PROMPT or --prompt FILE|-)", 2)
    if err is not None: return err

    lane, reason = getattr(args, "lane", None), getattr(args, "reason", None)
    if lane is not None and lane not in LANES: return _fail(f"--lane must be one of: {', '.join(LANES)}", 2)
    if reason is not None and not REASON_RE.fullmatch(reason): return _fail("--reason must match [a-z0-9_-]{1,32} (lowercase letters, digits, '_' or '-', 1-32 chars)", 2)

    try: codex_sandbox()
    except ValueError as exc: return _fail(str(exc), 2)
    repo, cfg = _load(args)
    from ..selection import roles
    role, builder, builder_account, builder_family, item_id = getattr(args, "role", None) or "worker", None, "", "", args.item_id
    if role == "reviewer":
        builder, builder_account, err = _builder_run(repo, args.of)
        if err is not None: return err
        item_id = item_id if is_review_item(item_id) else f"{item_id or builder.item_id or builder.run_id}-review"
        cat = load_catalogue()
        builder_family = model_family(cat, builder.executor, builder.model, builder_account)
        pool_exclude = roles.reviewer_exclusions(cfg, cat, builder_account, builder_family)
    elif getattr(args, "of", None) is not None:
        return _fail("--of needs --role reviewer", 2)
    else:
        pool_exclude = (set(cat := load_catalogue()) - roles.pool(cfg, cat, "worker")) if cfg.roles.workers is not None else None
    prior = _prior_rework(repo, item_id) if builder is None else None
    prior_cause = _rework_cause(repo, prior) if prior is not None else None
    notes_inherited = False
    if args.notes is not None:
        notes, _, err = _read_text(args.notes)
        if err is not None: return err
    elif prior is not None and prior.notes:
        notes, notes_inherited = prior.notes[-1], True
    else:
        notes = None
    if notes: prompt = f"## Rework Notes\n{notes}\n\n---\n\n{prompt}"

    try: files, new, required = (_declared(cfg, args, attr, flag) for attr, flag in (("files", "--files"), ("new_file", "--new-file"), ("require_path", "--require-path")))
    except ValueError as exc: return _fail(str(exc), 2)
    if role == "worker" and cfg.project.require_scope and not (files or new):
        return _fail("project.require_scope is set: pass at least one --files or --new-file path", 2)
    try: resources = _resources(cfg, args)
    except ValueError as exc: return _fail(str(exc), 2)
    # in_flight counts a dispatch only after spawn publishes the supervisor PID.
    with state.admission_lock(repo):
        if (live := len(state.in_flight(repo))) >= cfg.limits.max_parallel:
            return _fail(f"max_parallel reached: {live}/{cfg.limits.max_parallel} runs in flight; wait for one to finish or raise [limits] max_parallel", 3)
        base_ref = args.base if args.base is not None else (builder.branch if builder is not None else prior.branch if prior is not None else None)
        try: base_sha = worktree._resolve_base(repo, cfg, base_ref)
        except (RuntimeError, OSError) as exc: return _fail(str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__, 2)
        try: refusal = _check_scope(repo, cfg, base_ref, base_sha, files, new, required)
        except (RuntimeError, OSError) as exc: return _fail(str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__, 2)
        if refusal is not None: return _fail(refusal, 2)

        task_class = normalize_task_class(args.task_class or (builder.cls if builder else None) or cfg.models.default_class or "medium")
        prompt_tokens_est = max(1, len(prompt) // 4)
        exclude, route_prefix, inherit_model, inherit_effort = None, "", None, None
        if prior and prior.model:
            if args.model == "auto":
                if prior.basis in ("manual", "inherited"):
                    route_prefix = f"prior pin {prior.model} released by --model auto; "
            elif args.model is None:
                if prior_cause not in NON_MODEL_CAUSES:
                    exclude = {prior.model}
                    route_prefix = f"excluded prior {prior.model} after model rework; "
                elif prior.basis in ("manual", "inherited"):
                    inherit_model, inherit_effort = prior.model, prior.effort
                else:
                    route_prefix = f"prior {prior.model} was routed; "
        none_reason = roles.no_reviewer_reason(builder_account, builder_family) if builder is not None else None
        try:
            if inherit_model is not None:
                executor, model_id, account, effort, explore, basis, route_reason = _resolve_model(repo, cfg, inherit_model, args.effort or inherit_effort, task_class, prompt_tokens_est, pool_exclude=pool_exclude, none_reason=none_reason)
                basis, route_reason = "inherited", f"kept prior pin {prior.model} after {prior_cause} rework"
            else:
                executor, model_id, account, effort, explore, basis, route_reason = _resolve_model(repo, cfg, None if args.model == "auto" else args.model, args.effort, task_class, prompt_tokens_est, exclude=exclude, pool_exclude=pool_exclude, none_reason=none_reason)
                if exclude and (executor, model_id) == (prior.executor, prior.model):
                    route_reason = f"prior {prior.model} after model rework; no alternative, reselected"
                else:
                    route_reason = route_prefix + (route_reason or "")
        except (KeyError, ConfigError, ValueError) as exc: return _fail(str(exc), 2)

        profile = cfg.profiles.get(executor[len(PROFILE_PREFIX):]) if executor.startswith(PROFILE_PREFIX) else None
        if profile and profile.models and model_id not in profile.models:
            return _fail(f"{model_id} is not allowed by [profiles.{profile.name}].models", 2)

        run_id = f"run-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        brief_path = state_dir(repo, create=False) / "briefs" / f"{run_id}.md"
        now = time.time()
        rec = RunRecord(
            run_id=run_id, item_id=item_id or run_id, executor=executor, model=model_id, account=account,
            cls=task_class, branch=worktree.branch_for(run_id), base_sha=base_sha,
            brief_path=str(brief_path), started=now, deadline=now + CLASS_DEADLINES.get(task_class, 2700),
            state="starting", effort=effort, explore=explore, basis=basis, prompt_tokens_est=prompt_tokens_est,
            attempt=(prior.attempt + 1) if prior is not None else 1,
            prev_run=prior.run_id if prior is not None else None, prompt_sha=prompt_sha, role=role,
            reviews=builder.run_id if builder is not None else None,
            independent=(account != builder_account and model_family(cat, executor, model_id, account) != builder_family)
                        if builder is not None else None,
            lane=lane, reason=reason, host=socket.gethostname(), scope_files=files, new_files=new, resources=resources,
        )
        try:
            wt_path, base_sha = worktree.create(repo, cfg, run_id, external=True, base=base_sha)
        except (RuntimeError, OSError, worktree.WorktreeExists, worktree.SetupFailed, worktree.BaseMismatch) as exc:
            return _fail(str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__, 2)
        try:
            rec.worktree, rec.base_sha = str(wt_path), base_sha
            brief_path.parent.mkdir(parents=True, exist_ok=True)
            brief_path.write_text(prompt, encoding="utf-8")
            save_run(repo, rec)
            supervisor.spawn(repo, rec)
        except BaseException as exc:
            # No supervisor owns this run: drop its worktree, branch, record, log and brief so
            # `ap status` never shows an orphaned `starting` run. A supervisor that did start (its pid was
            # set before the failing write) is killed first, so nothing runs against the removed worktree.
            child = supervisor._CHILDREN.pop(rec.supervisor_pid, None)
            if child is not None and child.poll() is None:
                with suppress(OSError): supervisor._kill_group(child, child.pid)
            with suppress(OSError, RuntimeError): worktree.remove(repo, wt_path, rec.branch)
            with suppress(OSError, RuntimeError):
                if worktree._branch_exists(repo, rec.branch):
                    worktree._git(repo, "branch", "-D", rec.branch, check=False)
            runs_dir = brief_path.parent.parent / "runs"
            for leftover in (runs_dir / f"{run_id}.json", runs_dir / f"{run_id}.log", brief_path):
                with suppress(OSError): leftover.unlink(missing_ok=True)
            if not isinstance(exc, (RuntimeError, OSError)):
                raise
            return _fail(str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__, 2)
    payload = {"run_id": rec.run_id, "model": f"{rec.executor}/{rec.model}", "effort": rec.effort,
               "effort_source": "explicit" if args.effort is not None else "automatic",
               "task_class": rec.cls, "base": base_ref or cfg.trunk, "attempt": rec.attempt,
               "worktree_path": rec.worktree, "prompt_tokens_est": rec.prompt_tokens_est, "pid": rec.supervisor_pid, **role_fields(rec)}
    if rec.resources:
        payload["resources"] = rec.resources
    if route_reason:
        payload["route_reason"] = route_reason
    if prior is not None:
        payload["prior"] = {"run_id": prior.run_id, "model": f"{prior.executor}/{prior.model}",
                            "basis": prior.basis, "cause": prior_cause}
    if notes_inherited:
        payload["notes_inherited"] = True
    print(json.dumps(payload))
    return 0
