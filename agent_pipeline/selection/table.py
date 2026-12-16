"""The model table: each catalogue row read as market facts and use facts."""
from __future__ import annotations

from ..config import PROFILE_PREFIX
from .catalogue import USE_ROLES, Model, plan_usd_month

OFFERED_REASON = "no provider term or missing capability rules it out"
ONE_MODEL_PER_LOGIN = "one model per login"


def _profile(model: Model, cfg):
    if cfg is None or not model.executor.startswith(PROFILE_PREFIX):
        return None
    return getattr(cfg, "profiles", {}).get(model.executor[len(PROFILE_PREFIX):])


def _market(model: Model, cfg) -> dict:
    profile = _profile(model, cfg)
    account = profile.account if profile is not None else model.account
    flat = model.cost in ("flat", "included")
    windows: list[str] = []
    qcfg = getattr(cfg, "quota", {}).get(account) if cfg is not None else None
    if qcfg is not None and getattr(qcfg, "windows", None):
        windows = list(dict.fromkeys([*qcfg.windows, *model.usage_groups]))
    limits = model.limits or {}
    return {
        "model_id": model.model_id,
        "aliases": list(model.aliases),
        "offered": model.offered,
        "provider": model.executor,
        "access": {"executor": model.executor, "account": account},
        "plan": {"kind": "metered" if model.cost == "api" else model.cost,
                 "fee_usd_month": plan_usd_month(account) if flat else None},
        "price": dict(model.price) if model.price else None,
        "windows": windows,
        "context": limits.get("context", model.context_k * 1000),
        "efforts": list(model.efforts),
    }


def _use(model: Model, cfg) -> dict:
    use = model.use or {}
    ruled_out = use.get("ruled_out", {})
    roles = {role: ({"offered": False, "reason": ruled_out[role]} if role in ruled_out
                    else {"offered": True, "reason": OFFERED_REASON})
             for role in USE_ROLES}
    limits = list(use.get("limits", ()))
    profile = _profile(model, cfg)
    if profile is not None and profile.model != model.model_id:
        limits.append(ONE_MODEL_PER_LOGIN)
    return {"roles": roles, "limits_of_use": limits}


def model_table(cat: dict[str, Model], cfg=None) -> list[dict]:
    """One row per catalogue key, in catalogue order: `{"key", "market", "use"}`."""
    return [{"key": key, "market": _market(model, cfg), "use": _use(model, cfg)}
            for key, model in cat.items()]
