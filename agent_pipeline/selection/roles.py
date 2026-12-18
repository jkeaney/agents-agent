"""`[roles]` rules: which models may build, which may review, and the independence filter."""
from __future__ import annotations

from ..config import ConfigError

_KEYS = {"worker": "workers", "reviewer": "reviewers"}


def _routable(cfg, catalogue) -> dict:
    off = set(cfg.disabled_models)
    return {k: m for k, m in catalogue.items()
            if m.offered and m.executor in cfg.enabled_executors and k not in off and m.model_id not in off}


def check(cfg, catalogue) -> None:
    """Raise ConfigError for an unknown orchestrator account or a bad workers/reviewers entry."""
    roles = cfg.roles
    routable = _routable(cfg, catalogue)
    accounts = {m.account for m in routable.values()}
    if roles.orchestrator is not None:
        known = {m.account for m in catalogue.values()} | set(cfg.accounts) | set(cfg.enabled_executors)
        if roles.orchestrator not in known:
            raise ConfigError(f"roles.orchestrator: unknown account {roles.orchestrator!r}")
    for key in _KEYS.values():
        entries = getattr(roles, key)
        if entries is None:
            continue
        if not entries:
            raise ConfigError(f"roles.{key} must not be empty")
        for entry in entries:
            if entry not in accounts and entry not in routable:
                raise ConfigError(f"roles.{key}: {entry!r} is not an enabled account or a model key")


def pool(cfg, catalogue, role: str) -> set[str]:
    """Model keys allowed for `role` ("worker" or "reviewer"); an unset key allows every routable model."""
    routable = _routable(cfg, catalogue)
    entries = getattr(cfg.roles, _KEYS[role])
    if entries is None:
        return set(routable)
    return {k for k, m in routable.items() if k in entries or m.account in entries}


def reviewer_exclusions(cfg, catalogue, builder_account: str, builder_family: str) -> set[str]:
    """Model keys a reviewer pick must skip: outside the reviewers pool, on the builder's account, or of its family."""
    allowed = pool(cfg, catalogue, "reviewer")
    return {k for k, m in catalogue.items()
            if k not in allowed or m.account == builder_account or m.family == builder_family}


def no_reviewer_reason(builder_account: str, builder_family: str) -> str:
    return f"no reviewer from a provider other than {builder_account} and a family other than {builder_family}"
