#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""答案完成度契约（PLAN-SSINSPIRE-K-20261129 K1-K3，Smart Search 启发）。

completion = {answer: complete|partial|failed, reason: <枚举>|None, state_line: <人话>}
reason 与运营面 miss_reason（ops_metrics 五值）并列双词汇（用户裁定 Q1）：
本枚举面向 API/UI 消费方，miss_reason 冻结既有五值面向 ops 分组查询，互不混写。
注入点：api._finish_state 对 JSON 与 SSE 双路径单点装配；信号全部来自既有
checks 结构化旗标（db_error / card.class / future_year / unpublished /
domain9_missing / web / 答案文本头），不新增轮询、不改既有字段语义。
state_line 只进 completion 对象，不改写答案正文——受保护测试断言答案原文，
prefix 会翻红（计划偏差已在 DEVLOG 记录）。

K-O1（PLAN-SSINSPIRE-KC-20261129）：completion 增 citation_coverage（有锚数字比，
分母=verifier 对账候选总数 total，分子=matched）；advisory 非阻断语义不变，
unmatched>0 不降级 answer——覆盖面是观测面，不是质量门。
"""
from __future__ import annotations

COMPLETION_ANSWERS = ("complete", "partial", "failed")

# 五类缺口（Smart Search evidence-gap 五分类的库内版）：reason → 人话状态行
REASON_STATE_LINES = {
    "school_not_in_db": "库内未收录该院校/专业",
    "year_not_published": "目标年份官方尚未发布（不跨年补位）",
    "field_missing": "库内该字段/口径缺失，已按库内实际返回",
    "rule_uncertain": "判断引擎规则不命中或弃权，未给出确定性预测",
    "retrieval_degraded": "检索降级（联网兜底/DB 故障），数字可信度低于库证",
}
_REASONS = frozenset(REASON_STATE_LINES)

# K3：证据缺口五分类标签（rule_uncertain 时随 completion 下发）
GAP_LABELS = ("direct_answer", "detail", "freshness", "authority", "corroboration")

# engine.score_card 的弃权/定性档 → rule_uncertain（K2：规则链终点=disclosures）
_UNCERTAIN_CLASSES = ("不可识别", "数据不足")


def build_completion(reason: str | None = None, *, answer: str | None = None,
                     note: str | None = None, gaps: list[str] | None = None) -> dict:
    """构造 completion；枚举封闭（未知 reason/answer/gap 直接 raise，防静默漂移）。"""
    if reason is not None and reason not in _REASONS:
        raise ValueError(f"unknown completion reason: {reason!r}")
    if answer is None:
        answer = "complete" if reason is None else "partial"
    if answer not in COMPLETION_ANSWERS:
        raise ValueError(f"unknown completion answer: {answer!r}")
    if answer == "complete":
        line = "答案完整"
    elif reason:
        line = REASON_STATE_LINES[reason]
    else:
        line = "答案未产出"
    if note:
        line = f"{line}（{note}）"
    out = {"answer": answer, "reason": reason, "state_line": line}
    if gaps:
        bad = [g for g in gaps if g not in GAP_LABELS]
        if bad:
            raise ValueError(f"unknown gap labels: {bad!r}")
        out["gaps"] = list(gaps)
    return out


def _classify_completion(final: dict) -> dict:
    """从图终态派生 completion（只读，不改状态；判据按优先级短路）。

    优先级：rejected > DB 故障 > 引擎弃权 > 联网关闭 > 年份未发布 >
    字段缺失 > 联网兜底 > 明确未收录 > complete。"""
    if final.get("rejected"):
        return build_completion(None, answer="failed",
                                note=str(final.get("reject_reason") or "已拒答")[:80])
    checks = final.get("checks") or {}
    if final.get("db_error") or checks.get("db_error"):
        return build_completion("retrieval_degraded", answer="failed", note="DB 故障拒答")
    if final.get("truncated") or checks.get("truncated"):
        return build_completion("retrieval_degraded", note="答案或证据被截断")
    if checks.get("audit_failed"):
        return build_completion("retrieval_degraded", note="结果审核或重查失败")
    broad_total = checks.get("broad_total_rows")
    broad_kept = checks.get("broad_kept_rows") or checks.get("broad_year_majors")
    broad_year_majors = checks.get("broad_year_majors")
    if isinstance(broad_total, int) and isinstance(broad_kept, int) and broad_total > broad_kept:
        return build_completion("retrieval_degraded", note="答案或证据被截断")
    if isinstance(broad_year_majors, int) and broad_year_majors > 40:
        return build_completion("retrieval_degraded", note="答案或证据被截断")
    if checks.get("web_degraded") or checks.get("web") in ("error", "degraded"):
        return build_completion("retrieval_degraded", note="联网检索降级")
    card = checks.get("card") or {}
    if card.get("class") in _UNCERTAIN_CLASSES:
        stop = "；".join(card.get("disclosures") or [])
        gaps = (["corroboration", "detail"] if card.get("class") == "数据不足"
                else ["direct_answer"])
        return build_completion("rule_uncertain", note=stop[:120] or None, gaps=gaps)
    if checks.get("web") == "off":
        return build_completion("school_not_in_db", note="联网检索已关闭")
    if checks.get("unpublished") or (
            not final.get("rows") and checks.get("future_year") is not None):
        return build_completion("year_not_published")
    if checks.get("domain9_missing"):
        return build_completion("field_missing",
                                note="缺失：" + "、".join(checks["domain9_missing"])[:60])
    ans = str(final.get("answer") or "")
    if ans.startswith("未收录"):
        if final.get("citations"):
            return build_completion("retrieval_degraded",
                                    note="库内未收录，答案来自联网检索")
        return build_completion("school_not_in_db")
    return build_completion(None)


def _citation_coverage(checks: dict) -> float | None:
    """K-O1：有锚数字比 = (total - unmatched) / total，保留 4 位小数。

    分母 total 由 verifier.evidence_check 随 numeric_advisory 持久化（graph 注入）；
    total 缺失 / 非正整数 / 零主张时返回 None（completion 不带该键——
    无数字主张的轮次覆盖面不适用）。unmatched>0 不在此降级 answer：
    数字对账 advisory 非阻断（graph「数字对账不再阻断」语义），覆盖面只做观测。"""
    adv = checks.get("numeric_advisory") or {}
    total = adv.get("total")
    if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
        return None
    unmatched = adv.get("unmatched") or []
    matched = max(0, total - len(unmatched))
    return round(matched / total, 4)


def classify_completion(final: dict) -> dict:
    """对外入口：优先级短路派生 + K-O1 citation_coverage 单点附加。

    coverage 附加在所有分支结果上（只要有数字主张）——覆盖面描述答案的
    数字锚定情况，与 reason 无关；无数字主张时键整体缺席，契约回退 K1-K4 形状。"""
    cov = _citation_coverage(final.get("checks") or {})
    out = _classify_completion(final)
    if cov is not None:
        out["citation_coverage"] = cov
    return out
