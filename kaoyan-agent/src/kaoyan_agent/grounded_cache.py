# -*- coding: utf-8 -*-
"""GroundedCache 语义缓存四门禁校验器（arXiv 2605.27494 + Dragonfly 2026-12）。

用于未来将 semcache 扩展至自然语言/RAG 答案复用时防止误命中：
1. query 向量相似度 >= min_sim；
2. 数字/年份/专业码集合完全一致（拦截 Dragonfly 实测 70% 改数字误命中）；
3. 极性/否定词签名一致（拦截 Dragonfly 实测 90% 否定反转误命中）；
4. evidence_stamp 源版本一致 + 召回证据重叠度 >= min_evidence_overlap。
"""
from __future__ import annotations

import re

_NUM_SIG_RE = re.compile(r"\d+(?:\.\d+)?")
_NEG_SIGN_RE = re.compile(
    r"(?:不考|不再考|不打算考|放弃|取消|不再看|排除|撤回|非全日制|非公办|民办|不考虑|不要|不含|不包括|不是|没有|无)"
)


def extract_number_signature(text: str) -> tuple[str, ...]:
    """提取有序去重数字签名（年份/专业码/分数/科目码），任一数字变动即拒绝复用。"""
    s = str(text or "")
    nums = sorted(set(_NUM_SIG_RE.findall(s)))
    return tuple(nums)


def extract_polarity_signature(text: str) -> tuple[str, ...]:
    """提取否定/排他极性词签名（特别区分「全日制」与「非全日制」、「公办」与「非公办」）。"""
    s = str(text or "")
    hits = sorted(set(_NEG_SIGN_RE.findall(s)))
    return tuple(hits)


def evidence_overlap_ratio(old_ids: list[str] | set[str], new_ids: list[str] | set[str]) -> float:
    """计算召回证据集合 Jaccard 重叠率。"""
    a = {str(x) for x in (old_ids or []) if x}
    b = {str(x) for x in (new_ids or []) if x}
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def grounded_cache_admissible(
    *,
    query: str,
    cached_query: str,
    similarity: float,
    source_stamp: str | None,
    cached_stamp: str | None,
    evidence_ids: list[str] | set[str] | None = None,
    cached_evidence_ids: list[str] | set[str] | None = None,
    min_sim: float = 0.88,
    min_evidence_overlap: float = 0.70,
) -> tuple[bool, str]:
    """四门禁联合放行判断，返回 `(admissible, reason)`。"""
    if float(similarity) < float(min_sim):
        return False, "low_similarity"
    if not source_stamp or not cached_stamp or str(source_stamp) != str(cached_stamp):
        return False, "source_stamp_mismatch"
    if extract_number_signature(query) != extract_number_signature(cached_query):
        return False, "number_signature_mismatch"
    if extract_polarity_signature(query) != extract_polarity_signature(cached_query):
        return False, "polarity_signature_mismatch"
    if evidence_ids is not None or cached_evidence_ids is not None:
        ov = evidence_overlap_ratio(cached_evidence_ids or [], evidence_ids or [])
        if ov < float(min_evidence_overlap):
            return False, "evidence_overlap_low"
    return True, "ok"
