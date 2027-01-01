# -*- coding: utf-8 -*-
"""routers/ask_helpers: ask 与 ask_continue 共享的纯函数辅助（从 ask.py 拆分）。"""
from __future__ import annotations

from .. import limits


def clean_verifier_checks(checks: dict | None) -> dict:
    """按同步图重放前清掉初次 verifier/审核暂存字段。"""
    out = dict(checks or {})
    for k in ("audit_pending", "numeric_advisory", "numeric_corrected", "eligibility_corrected"):
        out.pop(k, None)
    return out


def reverify_final(final_state: dict, rid: str, log=None) -> dict:
    """审核/重查落定后按同步图顺序重算 verifier 终态（fail-closed）。"""
    from .. import graph as _g
    st = {**final_state, "checks": clean_verifier_checks(final_state.get("checks"))}
    try:
        return dict(_g.verifier_node(st) or {})
    except Exception as e:
        if log is not None:
            log.warning("deferred verifier failed rid=%s: %r", rid, e)
        return {"rejected": True, "reject_reason": "证据核验暂不可用，请稍后重试"}


def account_usage(
    owner: str,
    usage,
    text: str,
    *,
    runtime_target,
    prompt_est: int,
    stage: str = "compose",
) -> None:
    """Record LLM usage; estimate missing prompt/completion so partial/cancelled
    streams cannot bypass token accounting without double-charging exact fields."""
    u = usage if isinstance(usage, dict) else {}
    p, c = u.get("prompt_tokens"), u.get("completion_tokens")
    source = "exact"
    if p is None:
        p = prompt_est
        source = "estimated"
    if c is None and text:
        c = max(1, len(text))
        source = "estimated"
    if p is not None or c is not None:
        limits.bump_tokens(owner, p, c, runtime_target,
                           stage=stage, usage_source=source)
        if source == "estimated":
            try:
                from .. import slo_guard as _slo
                if _slo.COST_GUARD._usage_enabled():
                    raw_pt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
                    raw_ct = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
                    gp = 0 if raw_pt > 0 else int(p or 0)
                    gc = 0 if raw_ct > 0 else int(c or 0)
                    if gp > 0 or gc > 0:
                        _slo.COST_GUARD.record_usage("*", {"prompt_tokens": gp, "completion_tokens": gc})
            except Exception:
                pass
