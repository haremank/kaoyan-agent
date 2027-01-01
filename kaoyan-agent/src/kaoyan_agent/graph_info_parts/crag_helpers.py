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


def crag_grade_rows(
    rows: list[dict],
    *,
    year: int | None = None,
    major_code: str | None = None,
    query: str = "",
) -> str:
    """R2-B.1 真 CRAG 置信分级（CORRECT / AMBIGUOUS / INCORRECT），禁用 HyDE。"""
    if not rows:
        return "INCORRECT"
    top = rows[0]
    from ..tools.official_index import source_major_code

    year_ok = year is None or str(top.get("year")) == str(year)
    mc_ok = not major_code or source_major_code(top) == str(major_code)
    blob = f"{top.get('title') or ''} {top.get('text') or ''}"
    high_risk_kws = [w for w in ("停招", "改考", "408", "调剂", "不接收调剂", "仅招非全", "推免") if w in (query or "")]
    thr = crag_score_min()
    rr = top.get("rerank_score")
    if rr is not None:
        sc = float(rr)
        if sc < thr * 0.55:
            return "INCORRECT"
        if sc >= thr and year_ok and mc_ok:
            if high_risk_kws and not any(w in blob for w in high_risk_kws):
                return "AMBIGUOUS"
            return "CORRECT"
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
        for s in schools[:3]:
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
