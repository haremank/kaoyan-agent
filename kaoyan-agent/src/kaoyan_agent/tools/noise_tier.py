# -*- coding: utf-8 -*-
"""Query-side intent-sensitive noise tiering for L2 official RAG retrieval.

Implements Option A (zero-deletion soft demotion) reviewed by Gemini Neon:
- Replaces the weak monolithic `-0.006` penalty with scale-invariant 3-tier stable sorting:
    Tier 0: clean Master's docs, intent-matched docs, rescued mixed PDFs, legitimate 夏令营
    Tier 1: unmatched special programs (士兵/少干/强军/单考) and unguarded 同等学力申硕/单证
    Tier 2: strict non-Master's noise (phd_only, unrescued undergrad_only, hk_mo_tw_intl, non_degree_training)
- Uses per-category (doc_re, query_allow_re) pairs so matching one special intent
  does NOT disable demotion for unrelated non-Master's noise.
- Only allows full-body rescue on `undergrad_only` (NEVER on `phd_only`, avoiding
  the "已获硕士学位人员可报考" false-rescue trap).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any

RANKER_VERSION = "tier-v2"

POS_MASTER_RE = re.compile(
    r"硕士|硕博|研招|考研|专硕|学硕|复试|调剂|全国统一招生|推荐免试|推免"
)

# Master's-as-subject rescue patterns ONLY for mixed undergrad-titled PDFs/notices
MIXED_MASTER_BODY_RE = re.compile(
    r"(?:硕士|研究生).{0,8}(?:学费|住宿费|收费|培养费|奖学金|招生|复试)"
    r"|(?:学费|收费标准).{0,12}(?:硕士|研究生)"
)

_HIGH_SCHOOL_CAMP_RE = re.compile(r"中学生|高中生|青少年|小学生|初中生")


@dataclass(frozen=True)
class NoiseRule:
    name: str
    tier: int
    doc_re: re.Pattern[str]
    query_allow_re: re.Pattern[str]
    guard_title_re: re.Pattern[str] | None = None
    require_no_pos_master: bool = False
    allow_body_rescue: bool = False


NOISE_RULES: tuple[NoiseRule, ...] = (
    NoiseRule(
        name="non_degree_training",
        tier=2,
        doc_re=re.compile(r"高级?研修班|培训班|进修班|非学历|短期班|课程班|总裁班|冬令营|夏令营"),
        query_allow_re=re.compile(r"研修|培训|进修|非学历|冬令营|夏令营"),
    ),
    NoiseRule(
        name="offtopic_hr",
        tier=2,
        doc_re=re.compile(r"人才引进|公开招聘|校园招聘|招聘宣讲|招聘公告|招聘计划|招聘文职|选拔招录军官|招标|采购"),
        query_allow_re=re.compile(r"招聘|人才引进|招标|采购|军官"),
        guard_title_re=re.compile(r"招生简章|招生章程|复试|调剂|学费"),
    ),
    NoiseRule(
        name="hk_mo_tw_intl",
        tier=2,
        doc_re=re.compile(
            r"港澳台|来华留学|国际学生|留学生|foreign\s+student|international\s+student",
            re.I,
        ),
        query_allow_re=re.compile(r"港澳台|留学|国际生|国际学生|来华|外籍|英文授课"),
        guard_title_re=re.compile(r"不含港澳台|含港澳台"),
    ),
    NoiseRule(
        name="phd_only",
        tier=2,
        doc_re=re.compile(r"博士(?!后.*硕士)|直博|申请-?考核|考博|博导|博士生"),
        query_allow_re=re.compile(r"博士|读博|申博|直博|考博|硕博"),
        guard_title_re=re.compile(r"硕博连读|硕博贯通"),
        require_no_pos_master=True,
        allow_body_rescue=False,  # CRITICAL: never rescue on "已获硕士学位可报考"!
    ),
    NoiseRule(
        name="undergrad_only",
        tier=2,
        doc_re=re.compile(r"本科(?!.*硕士)|本专科|高考|专升本|高职|强基计划|艺考|体考|成人高考|自考"),
        query_allow_re=re.compile(r"本科|高考|专升本|强基"),
        require_no_pos_master=True,
        allow_body_rescue=True,
    ),
    NoiseRule(
        name="single_cert_equi",
        tier=1,
        doc_re=re.compile(r"同等学力.{0,6}申请.{0,4}硕士|在职人员.{0,6}申请.{0,4}硕士|单证"),
        query_allow_re=re.compile(r"同等学力|单证|在职申硕"),
        guard_title_re=re.compile(r"加试"),
    ),
    NoiseRule(
        name="special_program",
        tier=1,
        doc_re=re.compile(r"强军|退役大学生士兵|士兵计划|退伍军人|退伍|退役|少干|少数民族骨干|单独考试"),
        query_allow_re=re.compile(r"强军|退役大学生士兵|士兵计划|退伍军人|退伍|退役|少干|少数民族骨干|单独考试"),
    ),
)

_NON_MASTER_INTENT_RE = re.compile(
    r"博士|读博|申博|直博|考博|港澳台|留学|国际生|国际学生|来华|外籍|英文授课"
    r"|本科|高考|专升本|研修|培训|进修|非学历|冬令营|同等学力|单证|在职申硕"
    r"|招聘|人才引进|招标|采购|军官"
)


def noise_demote_enabled() -> bool:
    return (os.environ.get("KY_NOISE_DEMOTE", "1") or "1").strip() != "0"


def query_has_non_master_intent(query: str) -> bool:
    return bool(_NON_MASTER_INTENT_RE.search(query or ""))


def classify_item_tier(
    item: dict[str, Any],
    query: str,
    full_body_loader: Any | None = None,
) -> tuple[int, str | None]:
    """Return `(tier, matched_rule)` for a candidate dict.

    `tier` in `{0, 1, 2}`:
      - 0: clean Master's / intent-matched / guarded / body-rescued mixed PDF
      - 1: unmatched special program or single-cert equivalent
      - 2: unmatched strict non-Master's noise
    """
    q = query or ""
    title = str(item.get("title") or "").strip()
    head = f"{title} {str(item.get('text') or '')[:160]}"
    has_pos_master = bool(POS_MASTER_RE.search(title))

    worst_tier = 0
    worst_rule: str | None = None

    for rule in NOISE_RULES:
        # special_program inspects title + head[:160] (preserving legacy behavior);
        # all other non-master rules inspect title only to avoid footer-link false positives.
        target = head if rule.name == "special_program" else title
        if not rule.doc_re.search(target):
            continue
        if rule.query_allow_re.search(q):
            continue
        if rule.guard_title_re and rule.guard_title_re.search(title):
            continue
        if rule.require_no_pos_master and has_pos_master:
            continue
        if rule.name == "non_degree_training" and "夏令营" in title:
            # Legitimate Master's 推免 summer camps stay Tier 0 unless explicitly for high schoolers.
            if not _HIGH_SCHOOL_CAMP_RE.search(title) and not re.search(r"冬令营|高级?研修班|培训班|进修班|非学历|短期班|课程班|总裁班", title):
                continue
        if rule.allow_body_rescue:
            body_text = str(item.get("text") or "")
            if full_body_loader is not None:
                loaded = full_body_loader(item)
                if loaded:
                    body_text = loaded
            if MIXED_MASTER_BODY_RE.search(body_text):
                continue
        if rule.tier > worst_tier:
            worst_tier = rule.tier
            worst_rule = rule.name

    return worst_tier, worst_rule


def sort_key_with_tier(item: dict[str, Any], score: float, tier: int) -> tuple[int, float]:
    """Compute `(sort_tier, -score)` with a Tier-0 relevance floor.

    Prevents a low-signal `pkw_only` Tier-0 hit (no vec_rank, no lex_rank, score <= 0.005)
    from bumping a genuinely relevant Tier-1/2 candidate out of Top-K.
    """
    has_strong_signal = (
        ("vec_rank" in item)
        or ("lex_rank" in item)
        or (score > 0.005)
        or (item.get("rerank_score") is not None)
    )
    sort_tier = 0 if (tier == 0 and has_strong_signal) else (1 if tier == 0 else tier)
    return (sort_tier, -score)


# Ingestion-time bitmask (Hybrid A+B Single Source of Truth)
AUDIENCE_FLAG_BITS: dict[str, int] = {
    "non_degree_training": 1 << 0,
    "hk_mo_tw_intl": 1 << 1,
    "phd_only": 1 << 2,
    "undergrad_only": 1 << 3,
    "single_cert_equi": 1 << 4,
    "special_program": 1 << 5,
    "mixed_master_rescued": 1 << 6,
    "offtopic_hr": 1 << 7,
}


def compute_audience_flags(title: str, body_text: str = "") -> int:
    """Compute ingestion-time `audience_flags` bitmask for a `parent_chunks` row.

    Mirrors `classify_item_tier` rules with an empty query (worst-case baseline) so
    future bulk ingestion pipelines tag non-Master's docs once offline without
    re-running regexes on every request.
    """
    t = str(title or "").strip()
    head = f"{t} {str(body_text or '')[:160]}"
    has_pos_master = bool(POS_MASTER_RE.search(t))
    flags = 0

    for rule in NOISE_RULES:
        target = head if rule.name == "special_program" else t
        if not rule.doc_re.search(target):
            continue
        if rule.guard_title_re and rule.guard_title_re.search(t):
            continue
        if rule.require_no_pos_master and has_pos_master:
            continue
        if rule.name == "non_degree_training" and "夏令营" in t:
            if not _HIGH_SCHOOL_CAMP_RE.search(t) and not re.search(
                r"冬令营|高级?研修班|培训班|进修班|非学历|短期班|课程班|总裁班", t
            ):
                continue
        if rule.allow_body_rescue and MIXED_MASTER_BODY_RE.search(body_text or ""):
            flags |= AUDIENCE_FLAG_BITS["mixed_master_rescued"]
            continue
        flags |= AUDIENCE_FLAG_BITS[rule.name]
    return flags
