# -*- coding: utf-8 -*-
"""QUERY-IR-20261117-01 P0 + FEAT-20261125-01 P2：确定性查询意图（QueryIntent）与单一执行 funnel。

设计（与 Cortex Analyst / Genie / Wren / Self-Query 外部实践一致）：
- LLM/router 只产出**意图草案**；SQL 永远由本模块经 `tools.db` 的参数绑定编译器生成
  ——模型不碰 SQL、不碰表名/字段名。
- `normalize()` 是唯一确定性收口点：单年与区间互斥、年份/分数区间越界与倒挂纠正、
  专业码数量上限——所有过滤参数在这里一次性对齐。
- `execute()` 是唯一 DB 执行出口：既支持既有单校查询（`query_school_db`），
  也支持无强制校名的多维检索（`query_faceted_db`：分数/W值/地区/层级/大类/专业/科目）。
"""
from __future__ import annotations

import re

from dataclasses import dataclass, field
from typing import Any

from . import semcache
from .regions import (
    parse_duration_years,
    parse_province_areas,
    parse_study_modes,
)
from .tools.db import query_faceted_db, query_school_db

_MAX_CODES = 80
_MAX_PREFIXES = 80
_YEAR_MIN, _YEAR_MAX = 1900, 2100
_SOURCES = {
    "explicit", "inherited", "derived-nearN", "planner",
    "fallback", "latest-fallback", "region", "catalog", "faceted", "unknown",
}


@dataclass(frozen=True)
class QueryIntent:
    """一次结构化数据查询的全部过滤条件（LLM 只产出草案，代码 normalize 后执行）。"""
    school: str | None = None
    schools: tuple[str, ...] = ()
    major_code: str | None = None
    major_codes: tuple[str, ...] = ()
    major_prefixes: tuple[str, ...] = ()
    major_category: str | None = None
    major_keyword: str | None = None
    subject_filter: tuple[str, ...] = ()
    subject_term: str | None = None
    region: str | None = None
    province: str | None = None
    province_area: str | None = None
    tier: str | None = None
    school_type: str | None = None
    study_mode: str | None = None
    duration_years: str | None = None
    duration_min: float | None = None
    duration_max: float | None = None
    tuition_min: int | None = None
    tuition_max: int | None = None
    score_min: int | None = None
    score_max: int | None = None
    w_min: int | None = None
    w_max: int | None = None
    year: int | None = None
    year_from: int | None = None
    year_to: int | None = None
    first_year_min: int | None = None
    first_year_max: int | None = None
    latest_only: bool = True
    limit: int = 50
    sources: dict[str, str] = field(default_factory=dict)


def _as_int(v: Any) -> int | None:
    try:
        return int(v) if v is not None and str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _as_float(v: Any) -> float | None:
    try:
        return float(v) if v is not None and str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


_ZW_RE = re.compile(
    "[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u180e\u00ad]")


def _clean_str(v: Any) -> str | None:
    s = str(v).strip() if v is not None else ""
    if s:
        s = _ZW_RE.sub("", s)
    return s or None


def normalize(intent: QueryIntent) -> QueryIntent:
    """确定性收口：校验 + 裁剪 + 单年/区间互斥 + 分数区间纠正。纯函数，无 IO。"""
    src = dict(intent.sources or {})
    for k in src:
        if src[k] not in _SOURCES:
            src[k] = "unknown"

    school = _clean_str(intent.school)
    schools = tuple(str(s).strip() for s in (intent.schools or ()) if str(s).strip())[:24]
    major_code = _clean_str(intent.major_code)
    codes = tuple(str(c).strip() for c in (intent.major_codes or ()) if str(c).strip())[:_MAX_CODES]
    prefixes = tuple(str(p).strip() for p in (intent.major_prefixes or ()) if str(p).strip())[:_MAX_PREFIXES]
    major_category = _clean_str(intent.major_category)
    major_keyword = _clean_str(intent.major_keyword)
    if major_code and len(major_code) == 6 and major_code[:2].isdigit():
        # 6 位专业代码已唯一确定专业，避免口语词（如「数据科学分析」vs 库内「数据科学」）二次 AND 过滤误杀
        major_keyword = None
    subjects = tuple(str(s).strip() for s in (intent.subject_filter or ()) if str(s).strip())[:4]
    subject_term = _clean_str(intent.subject_term)

    region = _clean_str(intent.region)
    province = _clean_str(intent.province)
    province_area = _clean_str(intent.province_area)
    if province_area:
        try:
            pa_list = parse_province_areas(province_area)
            province_area = ",".join(pa_list) if pa_list else None
        except ValueError:
            province_area = None
    tier = _clean_str(intent.tier)
    school_type = _clean_str(intent.school_type)

    study_mode = _clean_str(intent.study_mode)
    if study_mode:
        try:
            sm_list = parse_study_modes(study_mode)
            study_mode = ",".join(sm_list) if sm_list else None
        except ValueError:
            study_mode = None

    duration_years = _clean_str(intent.duration_years)
    if duration_years:
        try:
            dl = parse_duration_years(duration_years)
            duration_years = ",".join(str(int(x) if x.is_integer() else x) for x in dl) if dl else None
        except ValueError:
            duration_years = None
    dmin = _as_float(intent.duration_min)
    dmax = _as_float(intent.duration_max)
    if dmin is not None and dmax is not None and dmin > dmax:
        dmin, dmax = dmax, dmin

    tmin = _as_int(intent.tuition_min)
    tmax = _as_int(intent.tuition_max)
    if tmin is not None and tmax is not None and tmin > tmax:
        tmin, tmax = tmax, tmin

    smin = _as_int(intent.score_min)
    smax = _as_int(intent.score_max)
    if smin is not None and smax is not None and smin > smax:
        smin, smax = smax, smin
    wmin = _as_int(intent.w_min)
    wmax = _as_int(intent.w_max)
    if wmin is not None and wmax is not None and wmin > wmax:
        wmin, wmax = wmax, wmin

    year = _as_int(intent.year)
    yf = _as_int(intent.year_from)
    yt = _as_int(intent.year_to)
    fymin = _as_int(intent.first_year_min)
    fymax = _as_int(intent.first_year_max)
    for label, val in (("year", year), ("year_from", yf), ("year_to", yt),
                       ("first_year_min", fymin), ("first_year_max", fymax)):
        if val is not None and not _YEAR_MIN <= val <= _YEAR_MAX:
            raise ValueError(f"{label} 超出合理范围: {val}")
    if fymin is not None and fymax is not None and fymin > fymax:
        fymin, fymax = fymax, fymin
    if yf is not None and yt is not None and yf > yt:
        yf, yt = yt, yf
    if yf is not None or yt is not None:
        year = None
        src["year"] = "fallback"
    elif year is not None:
        yf = yt = None
        src["year_from"] = src["year_to"] = "fallback"

    lim = max(1, min(int(intent.limit or 50), 200))

    return QueryIntent(
        school=school, schools=schools,
        major_code=major_code, major_codes=codes, major_prefixes=prefixes,
        major_category=major_category, major_keyword=major_keyword,
        subject_filter=subjects, subject_term=subject_term,
        region=region, province=province, province_area=province_area,
        tier=tier, school_type=school_type,
        study_mode=study_mode, duration_years=duration_years,
        duration_min=dmin, duration_max=dmax,
        tuition_min=tmin, tuition_max=tmax,
        score_min=smin, score_max=smax, w_min=wmin, w_max=wmax,
        year=year, year_from=yf, year_to=yt,
        first_year_min=fymin, first_year_max=fymax,
        latest_only=bool(intent.latest_only), limit=lim,
        sources=src,
    )


def provenance(intent: QueryIntent) -> dict[str, str]:
    """返回本次实际生效的过滤条件来源（不含空值）。"""
    active = {
        "school": intent.school,
        "schools": list(intent.schools) or None,
        "major_code": intent.major_code,
        "major_codes": list(intent.major_codes) or None,
        "major_prefixes": list(intent.major_prefixes) or None,
        "major_category": intent.major_category,
        "major_keyword": intent.major_keyword,
        "subject_term": intent.subject_term,
        "region": intent.region,
        "province": intent.province,
        "province_area": intent.province_area,
        "tier": intent.tier,
        "school_type": intent.school_type,
        "study_mode": intent.study_mode,
        "duration_years": intent.duration_years,
        "duration_min": intent.duration_min,
        "duration_max": intent.duration_max,
        "tuition_min": intent.tuition_min,
        "tuition_max": intent.tuition_max,
        "score_min": intent.score_min,
        "score_max": intent.score_max,
        "w_min": intent.w_min,
        "w_max": intent.w_max,
        "year": intent.year,
        "year_from": intent.year_from,
        "year_to": intent.year_to,
        "first_year_min": intent.first_year_min,
        "first_year_max": intent.first_year_max,
    }
    return {
        k: intent.sources.get(k, "unknown")
        for k, v in active.items()
        if v not in (None, "", [])
    }


def _has_faceted_only(q: QueryIntent) -> bool:
    return any([
        q.schools, q.major_category, q.major_keyword, q.subject_filter, q.subject_term,
        q.region, q.province, q.province_area, q.tier, q.school_type,
        q.study_mode, q.duration_years,
        q.duration_min is not None, q.duration_max is not None,
        q.tuition_min is not None, q.tuition_max is not None,
        q.score_min is not None, q.score_max is not None,
        q.w_min is not None, q.w_max is not None,
        q.first_year_min is not None, q.first_year_max is not None,
    ])


def execute(intent: QueryIntent) -> tuple[dict, dict]:
    """唯一 DB 执行出口：单校老路径走 query_school_db（保 semcache 与补丁面），
    无校名且含非年份领域条件或多维组合筛选走 query_faceted_db。"""
    q = normalize(intent)
    prov = provenance(q)
    has_domain = bool(
        q.major_code or q.major_codes or q.major_prefixes or q.subject_filter
    )
    use_faceted = _has_faceted_only(q) or (not q.school and has_domain)

    if not use_faceted:
        ck = semcache.key(q)
        cached = semcache.get(ck)
        if cached is not None:
            out = dict(cached)
            out["provenance"] = prov
            out["semcache"] = "hit"
            return out, prov
        out = query_school_db(
            q.school, q.major_code, q.year,
            major_codes=list(q.major_codes) or None,
            major_prefixes=list(q.major_prefixes) or None,
            year_from=q.year_from, year_to=q.year_to,
        )
        out["provenance"] = prov
        if not out.get("error"):
            semcache.put(ck, out)
        return out, prov

    has_any = any([
        q.school, q.schools, q.major_code, q.major_codes, q.major_prefixes,
        q.major_category, q.major_keyword, q.subject_filter, q.subject_term,
        q.region, q.province, q.province_area, q.tier, q.school_type,
        q.study_mode, q.duration_years,
        q.duration_min is not None, q.duration_max is not None,
        q.tuition_min is not None, q.tuition_max is not None,
        q.score_min is not None, q.score_max is not None,
        q.w_min is not None, q.w_max is not None,
        q.year is not None, q.year_from is not None, q.year_to is not None,
        q.first_year_min is not None, q.first_year_max is not None,
    ])
    if not has_any:
        return {"rows": [], "error": "请至少提供一个筛选条件（院校/地区/层级/专业/培养方式/年制/学费/分数/科目）"}, prov

    out = query_faceted_db(
        school=q.school,
        schools=list(q.schools) or None,
        major_code=q.major_code,
        major_codes=list(q.major_codes) or None,
        major_prefixes=list(q.major_prefixes) or None,
        major_category=q.major_category,
        major_keyword=q.major_keyword,
        region=q.region,
        province=q.province,
        province_area=q.province_area,
        tier=q.tier,
        school_type=q.school_type,
        study_mode=q.study_mode,
        duration_years=q.duration_years,
        duration_min=q.duration_min,
        duration_max=q.duration_max,
        tuition_min=q.tuition_min,
        tuition_max=q.tuition_max,
        score_min=q.score_min,
        score_max=q.score_max,
        w_min=q.w_min,
        w_max=q.w_max,
        subject_term=q.subject_term,
        subject_codes=list(q.subject_filter) or None,
        year=q.year,
        year_from=q.year_from,
        year_to=q.year_to,
        first_year_min=q.first_year_min,
        first_year_max=q.first_year_max,
        latest_only=q.latest_only,
        limit=q.limit,
    )
    out["provenance"] = prov
    return out, prov
