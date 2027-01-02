"""CRAG gating, subquery slot decomposition, and deterministic scorecard meta answers.

Extracted from `graph_info.py` via Strangler Fig pattern; re-exported at top level of
`kaoyan_agent.graph_info` so all existing imports and monkeypatch targets stay intact.
"""
from __future__ import annotations

import os


def crag_gate_enabled() -> bool:
    return os.environ.get("KY_CRAG_GATE", "0").strip().lower() in ("1", "true", "yes", "on")


def query_decomp_enabled() -> bool:
    return os.environ.get("KY_QUERY_DECOMP", "0").strip().lower() in ("1", "true", "yes", "on")


def crag_score_min() -> float:
    try:
        return float(os.environ.get("KY_CRAG_SCORE_MIN") or "0.35")
    except ValueError:
        return 0.35


# High-risk policy concept groups (SSOT shared by CRAG gate and Rerank skip-guard).
# Ordered specific-before-generic so "不接收调剂" is NEVER satisfied by generic "调剂".
_HIGH_RISK_CONCEPTS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("stop_enroll", ("停招", "取消招生", "暂停招生", "停考", "停止招生"), ("停招", "取消招生", "暂停招生", "停考", "停止招生", "不再招生")),
    ("no_adjust", ("不接收调剂", "不接受调剂", "无调剂", "不调剂"), ("不接收调剂", "不接受调剂", "无调剂", "不调剂", "不开展调剂")),
    ("part_time_only", ("仅招非全", "只招非全", "只招收非全"), ("仅招非全", "只招非全", "仅招收非全", "只招收非全")),
    ("subject_change", ("改考", "变更科目", "科目调整", "换考", "取消自命题"), ("改考", "变更科目", "科目调整", "换考", "调整为", "统一命题")),
    ("cs_408", ("408",), ("408", "计算机学科专业基础")),
    ("adjust", ("调剂",), ("调剂",)),
    ("exempt", ("推免", "保研"), ("推免", "推荐免试", "保研")),
    ("cross_major", ("跨考", "跨专业"), ("跨考", "跨专业", "本专业")),
    ("equiv_edu", ("同等学力",), ("同等学力",)),
    ("part_time", ("非全", "非全日制"), ("非全", "非全日制")),
)


def query_high_risk_concepts(query: str) -> list[tuple[str, tuple[str, ...]]]:
    """Return all distinct high-risk policy concepts matched in `query`."""
    q = str(query or "")
    if not q:
        return []
    matched: list[tuple[str, tuple[str, ...]]] = []
    # Strip specific phrases when checking their generic parent so "不接收调剂" doesn't also require bare "调剂".
    residual = q
    for cid, triggers, evidence_terms in _HIGH_RISK_CONCEPTS:
        hit = next((t for t in triggers if t in residual), None)
        if hit:
            matched.append((cid, evidence_terms))
            if cid in ("no_adjust", "part_time_only"):
                for t in triggers:
                    residual = residual.replace(t, " ")
    return matched


def has_high_risk_policy_intent(query: str) -> bool:
    """True when the question involves high-risk enrollment/policy terms."""
    return bool(query_high_risk_concepts(query))


def crag_grade_rows(
    rows: list[dict],
    *,
    year: int | None = None,
    major_code: str | None = None,
    query: str = "",
) -> str:
    """R2-B.1 / Wave 6 统一概念门禁 CRAG 置信分级（CORRECT / AMBIGUOUS / INCORRECT）。"""
    if not rows:
        return "INCORRECT"
    from ..tools.official_index import source_major_code

    top3 = rows[:3]
    top = top3[0]
    year_ok = year is None or any(str(r.get("year")) == str(year) for r in top3)
    mc_ok = not major_code or any(source_major_code(r) == str(major_code) for r in top3)
    blob = " ".join(f"{r.get('title') or ''} {r.get('text') or ''}" for r in top3)
    # 公共高危概念门禁：问句命中的**全部**高危概念都必须在 Top-3 证据中出现，否则强制降级 AMBIGUOUS。
    hr_concepts = query_high_risk_concepts(query)
    all_hr_hit = all(any(ev in blob for ev in ev_terms) for _, ev_terms in hr_concepts)
    thr = crag_score_min()
    rr = top.get("rerank_score")
    if rr is not None:
        sc = float(rr)
        if sc < thr * 0.55:
            return "INCORRECT"
        if sc >= thr and year_ok and mc_ok:
            return "CORRECT" if all_hr_hit else "AMBIGUOUS"
        return "AMBIGUOUS"
    kws = [
        w
        for w in (
            "复试线", "分数线", "复试", "拟录取", "简章", "调剂", "学费", "学制", "培养", "复录",
            "停招", "改考", "408", "自命题", "科目", "参考书", "推免", "跨考", "同等学力", "非全日制", "报录比",
        )
        if w in (query or "")
    ]
    if not kws:
        return "AMBIGUOUS"
    kw_hit = any(w in blob for w in kws)
    if not kw_hit:
        return "INCORRECT"
    if hr_concepts and not all_hr_hit:
        return "AMBIGUOUS"
    if year_ok and mc_ok:
        return "CORRECT"
    return "AMBIGUOUS"


def extract_subquery_slots(
    schools: list[str],
    base_q: str,
    focus_terms: list[str],
) -> list[tuple[str, str]]:
    """从 router/domain9 状态抽离的无状态子查询分解（最多 4 个任务，严守 4c8g 配额）。"""
    q_str = " ".join(dict.fromkeys(focus_terms)) if focus_terms else base_q
    if not schools:
        return []
    tasks: list[tuple[str, str]] = []
    if len(schools) > 1:
        for s in schools[:4]:
            tasks.append((s, q_str))
        return tasks[:4]
    sch = schools[0]
    try:
        from ..tools.rag_engine import decompose_comparison_query

        sub_qs = decompose_comparison_query(base_q)
    except Exception:
        sub_qs = []
    if len(sub_qs) >= 2:
        for sq in sub_qs[:3]:
            tasks.append((sch, f"{sq} {q_str}".strip() if focus_terms else sq))
        return tasks[:4]
    if len(focus_terms) >= 6:
        mid = len(focus_terms) // 2
        q1 = " ".join(dict.fromkeys(focus_terms[:mid]))
        q2 = " ".join(dict.fromkeys(focus_terms[mid:]))
        tasks.append((sch, q1))
        if q2 and q2 != q1:
            tasks.append((sch, q2))
    else:
        tasks.append((sch, q_str))
    return tasks[:4]


def scorecard_meta_answer(q: str) -> dict | None:
    """O2：系统打分卡因子权重查询（不虚构院校，直接读取 engine.py 权威常量）。"""
    from ..engine import K_BIG, K_OK, L_WEIGHTS

    q_s = q or ""
    if "打分卡" not in q_s or "权重" not in q_s:
        return None
    l2_w, l5_w = L_WEIGHTS["L2"], L_WEIGHTS["L5"]
    tot_q = l2_w + l5_w
    ans = (
        f"打分卡 v1.2 的录取层（L 维度，满分 100）共两项招生名额相关因子：\n"
        f"- **L2（统考大池，名额 ≥ {K_BIG}）**：权重 **{l2_w}**\n"
        f"- **L5（盘子充裕/扩招，名额 ≥ {K_OK} 或扩招）**：权重 **{l5_w}**\n"
        f"两项招生名额因子合计权重 **{tot_q} / 100**；风险层（B 维度）主要考察分差悬殊与改考迁移，不含名额权重。"
    )
    cits = [
        {
            "url": None,
            "quote": f"L_WEIGHTS L2={l2_w}, L5={l5_w}, total={tot_q}/100 (K_BIG={K_BIG}, K_OK={K_OK})",
            "evidence_ref": "kaoyan_agent.engine#L_WEIGHTS",
            "grade": "【系统机制】",
            "checked_at": None,
            "values": [l2_w, l5_w, K_BIG, K_OK, tot_q, 100],
        }
    ]
    return {
        "rows": [],
        "charts": [],
        "citations": cits,
        "answer": ans,
        "checks": {"deterministic": True, "pruned": "scorecard_meta"},
    }
