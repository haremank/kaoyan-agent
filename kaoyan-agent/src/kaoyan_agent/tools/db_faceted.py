# -*- coding: utf-8 -*-
"""tools/db_faceted: 无强制校名统一多维分面检索（query_faceted_db）。"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from pathlib import Path

from .base import register
from . import panel_index
from .db_conn import (
    _CORE_SELECT,
    _catalog_caps,
    _catalog_db,
    _close_ro,
    _connect_ro,
    _format_mvp_rows,
    _mvp_latest_col,
    _plan_subject_lookup,
    _row_to_dict,
    _snapshot_checked_at,
    _split_evidence,
    _tier_tags_of,
)
from .db_catalog import (
    _like_literal,
    _resolve_major_category,
    _resolve_school_exact,
    _strip_zero_width,
    schools_by_province,
)
from ..comparability import annotate_comparability
from ..regions import (
    PROVINCES as _PROVINCES,
    REGION_PROVINCES as _REGION_PROVINCES,
    TIER_COLS as _TIER_COLS,
    parse_duration_years as _parse_duration_years,
    parse_multi_values as _parse_multi_values,
    parse_province_areas as _parse_province_areas,
    parse_study_modes as _parse_study_modes,
    parse_tiers as _parse_tiers,
)

_log = logging.getLogger("kaoyan.db")

def _major_keyword_codes(con: sqlite3.Connection, kw: str | list[str]) -> list[str] | None:
    """利用仅 1,894 行的 dim_major 将 mv_score_panel 的 %major_keyword% 转为 IN 覆盖索引点查（多词取并集）。"""
    kws = [str(t).strip().lower() for t in _parse_multi_values(kw) if str(t).strip()][:24]
    if not kws:
        return None
    pairs: list[tuple[str, str]] = []
    try:
        rows = con.execute("SELECT code, canonical_name FROM dim_major").fetchall()
        pairs = [(str(r[0]), str(r[1] or "")) for r in rows if r[0]]
    except sqlite3.Error:
        return None
    if not pairs:
        return None
    hits = [
        code for code, cname in pairs
        if any((k in cname.lower() or code.lower().startswith(k)) for k in kws)
    ]
    if len(hits) > 500:
        return None
    return hits


def _normalize_province_token(raw: str) -> str:
    p = str(raw or "").strip()
    if not p:
        return ""
    if p in _PROVINCES:
        return p
    for sfx in ("自治区", "特别行政区", "省", "市"):
        if p.endswith(sfx) and p[:-len(sfx)] in _PROVINCES:
            return p[:-len(sfx)]
    return p


def _resolve_school_list(con: sqlite3.Connection, school: str | None,
                         schools: list[str] | tuple[str, ...] | None) -> tuple[bool, list[str]]:
    """将单选 school / 多选 schools 统一解析为规范校名列表；返回 (is_single_scalar, resolved_list)。"""
    raw_list: list[str] = []
    if schools:
        raw_list.extend(_parse_multi_values(list(schools)))
    if school:
        parsed_s = _parse_multi_values(school)
        for s in parsed_s:
            if s not in raw_list:
                raw_list.append(s)
    is_single = bool(school and not schools and len(raw_list) == 1 and "," not in str(school) and "，" not in str(school) and "、" not in str(school))
    resolved: list[str] = []
    unresolved: list[str] = []
    for s in raw_list[:24]:
        r = _resolve_school_exact(con, s)
        exists = bool(r and con.execute(
            "SELECT 1 FROM dim_school WHERE name=? LIMIT 1", (r,)).fetchone())
        if exists:
            if r not in resolved:
                resolved.append(r)
        elif s not in unresolved:
            unresolved.append(s)
    if unresolved:
        raise ValueError("未知院校: " + "、".join(unresolved))
    return is_single, resolved


def _build_school_major_predicates(
    con: sqlite3.Connection,
    *,
    school: str | None = None,
    schools: list[str] | None = None,
    region: str | list[str] | None = None,
    province: str | list[str] | None = None,
    province_area: str | list[str] | None = None,
    tier: str | list[str] | None = None,
    school_type: str | list[str] | None = None,
    major_code: str | None = None,
    major_codes: list[str] | None = None,
    major_prefixes: list[str] | None = None,
    major_category: str | list[str] | None = None,
    major_keyword: str | None = None,
    major_alias: str = "e",
    mvp_mode: bool = False,
) -> tuple[list[str], list]:
    """统一校/地区/层级/大类/专业谓词构造（支持单选与多选，全参数绑定）。"""
    where: list[str] = []
    params: list = []
    s_alias = major_alias if mvp_mode else "u"
    s_name_col = f"{major_alias}.school_name" if mvp_mode else "u.name"
    l1_col = f"{major_alias}.level1_code" if mvp_mode else "m.level1_code"

    is_single_sc, resolved_schools = _resolve_school_list(con, school, schools)
    if resolved_schools:
        if is_single_sc and len(resolved_schools) == 1:
            where.append(f"{s_name_col} = ?")
            params.append(resolved_schools[0])
        else:
            where.append(f"{s_name_col} IN (" + ",".join("?" * len(resolved_schools)) + ")")
            params.extend(resolved_schools)

    provs: list[str] = []
    for raw_r in _parse_multi_values(region):
        rk = raw_r[:-2] if raw_r.endswith("地区") and raw_r[:-2] in _REGION_PROVINCES else raw_r
        if rk in _REGION_PROVINCES:
            for p in _REGION_PROVINCES[rk]:
                if p not in provs:
                    provs.append(p)
        else:
            pn = _normalize_province_token(rk)
            if pn in _PROVINCES:
                if pn not in provs:
                    provs.append(pn)
            else:
                raise ValueError(f"未知地区: {raw_r}")
    for raw_p in _parse_multi_values(province):
        pn = _normalize_province_token(raw_p)
        if pn and pn not in provs:
            provs.append(pn)
    if provs:
        where.append(f"{s_alias}.province IN (" + ",".join("?" * len(provs)) + ")")
        params.extend(provs)

    areas = _parse_province_areas(province_area)
    if areas:
        if len(areas) == 1:
            where.append(f"{s_alias}.province_area = ?")
            params.append(areas[0])
        else:
            where.append(f"{s_alias}.province_area IN (" + ",".join("?" * len(areas)) + ")")
            params.extend(areas)

    if tier:
        t_list = _parse_tiers(tier)
        if t_list:
            if "双一流" in t_list:
                cols = {r[1] for r in con.execute("PRAGMA table_info(dim_school)")}
                if "is_dycl" not in cols:
                    raise ValueError("当前库不支持双一流过滤")
            or_sql = " OR ".join(f"{s_alias}.{_TIER_COLS[t]} = 1" for t in t_list)
            where.append(f"({or_sql})" if len(t_list) > 1 else or_sql)

    stypes = _parse_multi_values(school_type)
    if stypes:
        if len(stypes) == 1:
            where.append(f"{s_alias}.school_type = ?")
            params.append(stypes[0])
        else:
            where.append(f"{s_alias}.school_type IN (" + ",".join("?" * len(stypes)) + ")")
            params.extend(stypes)

    cat_l1s: list[str] = []
    cat_prefixes: list[str] = []
    for cat_tok in _parse_multi_values(major_category):
        l1_c, c_pfx = _resolve_major_category(cat_tok)
        if l1_c and l1_c not in cat_l1s:
            cat_l1s.append(l1_c)
        for p in c_pfx:
            if p not in cat_prefixes:
                cat_prefixes.append(p)

    # 专业作用域谓词：大类 / 专业码 / 前缀 / 多细分关键词统一取并集（OR），避免同时选中大类与细分专业时交集归零
    major_or: list[str] = []
    major_params: list = []

    if major_code:
        mc = str(major_code).strip()
        if len(mc) <= 4:
            major_or.append(f"{major_alias}.major_code LIKE ? ESCAPE '\\'")
            major_params.append(_like_literal(_strip_zero_width(mc)) + "%")
        else:
            major_or.append(f"{major_alias}.major_code = ?")
            major_params.append(mc)
    elif major_codes:
        codes = [str(c).strip() for c in major_codes if str(c).strip()][:80]
        if codes:
            major_or.append(f"{major_alias}.major_code IN (" + ",".join("?" * len(codes)) + ")")
            major_params.extend(codes)

    if major_prefixes:
        pfx = [str(p).strip() for p in major_prefixes if str(p).strip()][:80]
        if pfx:
            major_or.append("(" + " OR ".join(f"{major_alias}.major_code LIKE ?" for _ in pfx) + ")")
            major_params.extend([f"{p}%" for p in pfx])

    if cat_l1s or cat_prefixes:
        for lc in cat_l1s:
            major_or.append(f"({l1_col} = ? OR {major_alias}.major_code LIKE ?)")
            major_params.extend([lc, f"{lc}%"])
        for cp in cat_prefixes[:120]:
            major_or.append(f"{major_alias}.major_code LIKE ?")
            major_params.append(f"{cp}%")

    kw_tokens = _parse_multi_values(major_keyword)[:24]
    if kw_tokens:
        kw_codes = _major_keyword_codes(con, kw_tokens) if mvp_mode else None
        if kw_codes is not None:
            if kw_codes:
                major_or.append(
                    f"{major_alias}.major_code IN (" + ",".join("?" * len(kw_codes)) + ")"
                )
                major_params.extend(kw_codes)
        else:
            if mvp_mode:
                name_col = f"{major_alias}.major_name"
            elif major_alias == "fp":
                name_col = f"COALESCE({major_alias}.major_name, m.canonical_name)"
            else:
                name_col = "m.canonical_name"
            for mk in kw_tokens:
                major_or.append(f"({name_col} LIKE ? ESCAPE '\\'"
                                f" OR {major_alias}.major_code LIKE ? ESCAPE '\\')")
                mk_l = _like_literal(_strip_zero_width(mk))
                major_params.extend(["%" + mk_l + "%", mk_l + "%"])

    if major_or:
        where.append("(" + " OR ".join(major_or) + ")" if len(major_or) > 1 else major_or[0])
        params.extend(major_params)
    elif kw_tokens:
        where.append("1 = 0")

    return where, params


_SUBJ_ALIAS_CODES = {
    "数一": "301", "数学一": "301", "数学（一）": "301", "301": "301",
    "数二": "302", "数学二": "302", "数学（二）": "302", "302": "302",
    "数三": "303", "数学三": "303", "数学（三）": "303", "303": "303",
    "英一": "201", "英语一": "201", "英语（一）": "201", "201": "201",
    "英二": "204", "英语二": "204", "英语（二）": "204", "204": "204",
    "政治": "101", "101": "101",
    "408": "408",
}


_STD_META_CODES = {"101", "201", "204", "301", "302", "303", "408", "199"}


def _subject_exists_clause_opt(
    db: Path,
    subject_term: str | None,
    subject_codes: list[str] | None = None,
    *,
    for_mvp: bool = False,
    alias: str = "p",
    has_summary: bool = False,
) -> tuple[str | None, list]:
    """索引化科目谓词：优先 dim_subject_dict_meta / dim_subject_dict_item / mv_program_subject_summary。"""
    raw_term = str(subject_term or "").strip()
    scodes = [str(c).strip() for c in (subject_codes or ()) if str(c).strip()]
    terms = [t.strip() for t in re.split(r"[,，、+/&\s]+", raw_term) if t.strip()] if raw_term else []

    clauses: list[str] = []
    params: list = []
    single_summary_col: str | None = None
    n_conditions = 0

    for term in terms:
        if term == "11408":
            clauses.append("sdm.has_11408 = 1")
            single_summary_col = "has_11408"
            n_conditions += 1
        elif term == "22408":
            clauses.append("sdm.has_22408 = 1")
            single_summary_col = "has_22408"
            n_conditions += 1
        elif term == "自命题":
            clauses.append("sdm.is_self_prop = 1")
            n_conditions += 1
        elif term in _SUBJ_ALIAS_CODES:
            c_num = _SUBJ_ALIAS_CODES[term]
            if c_num not in scodes:
                scodes.append(c_num)
        else:
            from .subject import resolve_subject
            res = resolve_subject(term, db)
            if res.get("error"):
                return "__ERROR__:" + str(res["error"]), res.get("error_names") or []
            names = [str(n) for n in (res.get("names") or []) if n][:12]
            if names:
                ph = ",".join("?" * len(names))
                clauses.append(
                    "EXISTS (SELECT 1 FROM dim_subject_dict_item sdi"
                    f" WHERE sdi.subject_dict_id = fp.subject_dict_id AND sdi.subject_name IN ({ph}))"
                )
                params.extend(names)
                n_conditions += 1

    for c in scodes[:6]:
        canon_c = _SUBJ_ALIAS_CODES.get(c, c)
        n_conditions += 1
        if canon_c in _STD_META_CODES:
            clauses.append(f"sdm.has_{canon_c} = 1")
            if canon_c in ("408", "199"):
                single_summary_col = f"has_{canon_c}"
        else:
            clauses.append(
                "EXISTS (SELECT 1 FROM dim_subject_dict_item sdi"
                " WHERE sdi.subject_dict_id = fp.subject_dict_id AND sdi.subject_code = ?)"
            )
            params.append(canon_c)

    if not clauses:
        return None, []
    if for_mvp:
        if has_summary and n_conditions == 1 and single_summary_col is not None:
            return (
                "EXISTS (SELECT 1 FROM mv_program_subject_summary mps"
                f" WHERE mps.university_id = {alias}.university_id"
                f" AND mps.major_code = {alias}.major_code AND mps.{single_summary_col} = 1)",
                [],
            )
        return (
            "EXISTS (SELECT 1 FROM fact_plan_2027 fp"
            " JOIN dim_subject_dict_meta sdm ON sdm.subject_dict_id = fp.subject_dict_id"
            f" WHERE fp.university_id = {alias}.university_id AND fp.major_code = {alias}.major_code"
            " AND " + " AND ".join(clauses) + ")",
            params,
        )
    return " AND ".join(clauses), params


def _subject_exists_clause(db: Path, subject_term: str | None,
                           subject_codes: list[str] | None = None) -> tuple[str | None, list]:
    """生成针对 fact_plan_2027 × dim_subject_dict 的科目过滤 WHERE 片段（支持多科目 AND 交集）。"""
    clauses: list[str] = []
    params: list = []
    raw_term = str(subject_term or "").strip()
    scodes = [str(c).strip() for c in (subject_codes or ()) if str(c).strip()]

    terms = [t.strip() for t in re.split(r"[,，、+/&\s]+", raw_term) if t.strip()] if raw_term else []
    for term in terms:
        if term == "11408":
            clauses.append(
                "(sd.exam_subjects_json LIKE ? AND sd.exam_subjects_json LIKE ? AND sd.exam_subjects_json LIKE ?)"
            )
            params.extend(['%"201"%', '%"301"%', '%"408"%'])
        elif term == "22408":
            clauses.append(
                "(sd.exam_subjects_json LIKE ? AND sd.exam_subjects_json LIKE ? AND sd.exam_subjects_json LIKE ?)"
            )
            params.extend(['%"204"%', '%"302"%', '%"408"%'])
        elif term == "自命题":
            clauses.append(
                "(sd.exam_subjects_json NOT LIKE ? AND sd.exam_subjects_json NOT LIKE ?)"
            )
            params.extend(['%"408"%', '%"199"%'])
        elif term in _SUBJ_ALIAS_CODES:
            c_num = _SUBJ_ALIAS_CODES[term]
            if c_num not in scodes:
                scodes.append(c_num)
        else:
            from .subject import resolve_subject
            res = resolve_subject(term, db)
            if res.get("error"):
                return "__ERROR__:" + str(res["error"]), res.get("error_names") or []
            names = res.get("names") or []
            if names:
                clauses.append("(" + " OR ".join(
                    "sd.exam_subjects_json LIKE ? ESCAPE '\\'" for _ in names[:12]) + ")")
                params.extend(["%" + _like_literal(n) + "%" for n in names[:12]])

    for c in scodes[:6]:
        canon_c = _SUBJ_ALIAS_CODES.get(c, c)
        clauses.append("sd.exam_subjects_json LIKE ? ESCAPE '\\'")
        params.append('%"' + _like_literal(canon_c) + '"%')

    if not clauses:
        return None, []
    return " AND ".join(clauses), params


def _first_seen_predicates(alias: str, fy_min: int | None, fy_max: int | None) -> tuple[list[str], list]:
    """根据 fact_score_line / fact_enrollment 联合派生 first_seen_year 过滤谓词（全部走索引）。"""
    w: list[str] = []
    p: list = []
    if fy_min is not None:
        ymin = int(fy_min)
        if not 1990 <= ymin <= 2100:
            raise ValueError(f"first_year_min 超出合理范围: {fy_min}")
        w.append(
            f"NOT EXISTS (SELECT 1 FROM fact_score_line fs0"
            f" WHERE fs0.university_id = {alias}.university_id"
            f" AND fs0.major_code = {alias}.major_code AND fs0.year < ?)"
        )
        p.append(ymin)
        w.append(
            f"NOT EXISTS (SELECT 1 FROM fact_enrollment fe0"
            f" WHERE fe0.university_id = {alias}.university_id"
            f" AND fe0.major_code = {alias}.major_code AND fe0.year < ?)"
        )
        p.append(ymin)
        if alias == "e":
            w.append("e.year >= ?")
            p.append(ymin)
        elif alias == "fp":
            w.append("2027 >= ?")
            p.append(ymin)
    if fy_max is not None:
        ymax = int(fy_max)
        if not 1990 <= ymax <= 2100:
            raise ValueError(f"first_year_max 超出合理范围: {fy_max}")
        if ymax < 2027:
            w.append(
                f"(EXISTS (SELECT 1 FROM fact_score_line fs1"
                f" WHERE fs1.university_id = {alias}.university_id"
                f" AND fs1.major_code = {alias}.major_code AND fs1.year <= ?)"
                f" OR EXISTS (SELECT 1 FROM fact_enrollment fe1"
                f" WHERE fe1.university_id = {alias}.university_id"
                f" AND fe1.major_code = {alias}.major_code AND fe1.year <= ?))"
            )
            p.extend([ymax, ymax])
    return w, p


def _lookup_first_seen_map(con: sqlite3.Connection, uids: list[int], mcodes: list[str]) -> dict[tuple[int, str], int]:
    """批量获取返回行的库内首次出现年份（优先直查物化表 dim_program_first_year，缺失时回退聚合）。"""
    out: dict[tuple[int, str], int] = {}
    if not uids or not mcodes:
        return out
    ph_u = ",".join("?" * len(uids))
    ph_m = ",".join("?" * len(mcodes))
    has_pfy = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dim_program_first_year'"
    ).fetchone() is not None
    if has_pfy:
        for r in con.execute(
            f"SELECT university_id, major_code, first_seen_year FROM dim_program_first_year"
            f" WHERE university_id IN ({ph_u}) AND major_code IN ({ph_m})",
            uids + mcodes,
        ).fetchall():
            out[(int(r["university_id"]), str(r["major_code"]))] = int(r["first_seen_year"])
        return out
    for tbl in ("fact_score_line", "fact_enrollment"):
        for r in con.execute(
            f"SELECT university_id, major_code, MIN(year) AS fy FROM {tbl}"
            f" WHERE year <= 2027 AND university_id IN ({ph_u}) AND major_code IN ({ph_m})"
            f" GROUP BY university_id, major_code",
            uids + mcodes,
        ).fetchall():
            k = (int(r["university_id"]), str(r["major_code"]))
            fy = int(r["fy"])
            if k not in out or fy < out[k]:
                out[k] = fy
    for r in con.execute(
        f"SELECT DISTINCT university_id, major_code FROM fact_plan_2027"
        f" WHERE university_id IN ({ph_u}) AND major_code IN ({ph_m})",
        uids + mcodes,
    ).fetchall():
        k = (int(r["university_id"]), str(r["major_code"]))
        if k not in out:
            out[k] = 2027
    return out


_FIRST_YEAR_NOTE = "库内无教育部官方批设年份字段；first_seen_year 为依据 2018–2027 历年分数线、招生计划与 2027 简章联合推断的库内首次招录年份（2027 新开专业准度高）"


def _fmt_duration_years(ys: list[float]) -> str | None:
    if not ys:
        return None
    s_ys = sorted({round(float(y), 1) for y in ys})
    def _f(v: float) -> str:
        return str(int(v)) if v.is_integer() else str(v)
    if len(s_ys) == 1:
        return f"{_f(s_ys[0])}年"
    return f"{_f(s_ys[0])}–{_f(s_ys[-1])}年"


def _fmt_tuition_range(amts: list[int]) -> tuple[int | None, int | None, str | None]:
    if not amts:
        return None, None, None
    lo, hi = min(amts), max(amts)
    if lo == hi:
        return lo, hi, f"{lo:,}元/年"
    return lo, hi, f"{lo:,}–{hi:,}元/年"


def _scope_sm_match_sql(tbl_alias: str, sm_table: str, sm_list: list[str]) -> tuple[str, list]:
    """生成 fact_tuition / fact_duration 的培养方式精确/兜底匹配条件（优先显式方式，无则回退'未列'）。"""
    if not sm_list:
        return "", []
    ph = ",".join("?" * len(sm_list))
    sql = (
        f"({tbl_alias}.study_mode IN ({ph})"
        f" OR ({tbl_alias}.study_mode = '未列' AND NOT EXISTS ("
        f"SELECT 1 FROM {sm_table} sm2"
        f" WHERE sm2.university_id = {tbl_alias}.university_id"
        f" AND COALESCE(sm2.major_code, '') = COALESCE({tbl_alias}.major_code, '')"
        f" AND sm2.value_status IN ('observed','derived')"
        f" AND sm2.study_mode IN ({ph}))))"
    )
    return sql, list(sm_list) + list(sm_list)


def _study_mode_exists_clause(
    uid_expr: str,
    mc_expr: str,
    sm_list: list[str],
    *,
    has_fp: bool,
    has_enr: bool,
) -> tuple[str, list]:
    ph = ",".join("?" * len(sm_list))
    branches: list[str] = []
    params: list = []
    if has_fp:
        branches.append(
            f"EXISTS (SELECT 1 FROM fact_plan_2027 fp_sm"
            f" WHERE fp_sm.university_id = {uid_expr} AND fp_sm.major_code = {mc_expr}"
            f" AND fp_sm.study_mode IN ({ph}))"
        )
        params.extend(sm_list)
    if has_enr:
        branches.append(
            f"EXISTS (SELECT 1 FROM fact_enrollment fe_sm"
            f" WHERE fe_sm.university_id = {uid_expr} AND fe_sm.major_code = {mc_expr}"
            f" AND fe_sm.study_mode IN ({ph}))"
        )
        params.extend(sm_list)
    if not branches:
        return "1 = 0", []
    return "(" + " OR ".join(branches) + ")", params


def _tuition_exists_clause(
    uid_expr: str,
    mc_expr: str,
    sm_list: list[str],
    t_min: int | None,
    t_max: int | None,
    *,
    has_tuition: bool,
) -> tuple[str, list]:
    if not has_tuition:
        return "1 = 0", []
    conds = [
        f"ft.university_id = {uid_expr}",
        "ft.value_status IN ('observed','derived')",
        f"(ft.major_code = {mc_expr}"
        f" OR (ft.major_code IS NULL AND NOT EXISTS ("
        f"SELECT 1 FROM fact_tuition ft2"
        f" WHERE ft2.university_id = {uid_expr} AND ft2.major_code = {mc_expr}"
        f" AND ft2.value_status IN ('observed','derived'))))",
    ]
    params: list = []
    sm_sql, sm_p = _scope_sm_match_sql("ft", "fact_tuition", sm_list)
    if sm_sql:
        conds.append(sm_sql)
        params.extend(sm_p)
    if t_min is not None:
        conds.append("ft.amount >= ?")
        params.append(int(t_min))
    if t_max is not None:
        conds.append("ft.amount <= ?")
        params.append(int(t_max))
    return "EXISTS (SELECT 1 FROM fact_tuition ft WHERE " + " AND ".join(conds) + ")", params


def _duration_exists_clause(
    uid_expr: str,
    mc_expr: str,
    sm_list: list[str],
    dur_list: list[float],
    dur_min: float | None,
    dur_max: float | None,
    *,
    has_fd: bool,
    has_fp_dur: bool,
) -> tuple[str, list]:
    branches: list[str] = []
    params: list = []
    if has_fd:
        conds = [
            f"fd.university_id = {uid_expr}",
            "fd.value_status IN ('observed','derived')",
            f"(fd.major_code = {mc_expr}"
            f" OR (fd.major_code IS NULL AND NOT EXISTS ("
            f"SELECT 1 FROM fact_duration fd2"
            f" WHERE fd2.university_id = {uid_expr} AND fd2.major_code = {mc_expr}"
            f" AND fd2.value_status IN ('observed','derived'))))",
        ]
        sm_sql, sm_p = _scope_sm_match_sql("fd", "fact_duration", sm_list)
        if sm_sql:
            conds.append(sm_sql)
            params.extend(sm_p)
        if dur_list:
            conds.append("fd.duration_years IN (" + ",".join("?" * len(dur_list)) + ")")
            params.extend(dur_list)
        if dur_min is not None:
            conds.append("fd.duration_years >= ?")
            params.append(float(dur_min))
        if dur_max is not None:
            conds.append("fd.duration_years <= ?")
            params.append(float(dur_max))
        branches.append("EXISTS (SELECT 1 FROM fact_duration fd WHERE " + " AND ".join(conds) + ")")
    if has_fp_dur:
        conds2 = [
            f"fp_d.university_id = {uid_expr}",
            f"fp_d.major_code = {mc_expr}",
            "fp_d.duration_years IS NOT NULL",
        ]
        if sm_list:
            conds2.append("fp_d.study_mode IN (" + ",".join("?" * len(sm_list)) + ")")
            params.extend(sm_list)
        if dur_list:
            conds2.append("fp_d.duration_years IN (" + ",".join("?" * len(dur_list)) + ")")
            params.extend(dur_list)
        if dur_min is not None:
            conds2.append("fp_d.duration_years >= ?")
            params.append(float(dur_min))
        if dur_max is not None:
            conds2.append("fp_d.duration_years <= ?")
            params.append(float(dur_max))
        branches.append("EXISTS (SELECT 1 FROM fact_plan_2027 fp_d WHERE " + " AND ".join(conds2) + ")")
    if not branches:
        return "1 = 0", []
    return "(" + " OR ".join(branches) + ")", params


def _enrich_facet_extras(
    con: sqlite3.Connection,
    items: list[dict],
    key_pairs: list[tuple[int, str]],
    caps: set[str],
    sm_list: list[str] | None = None,
) -> None:
    """为结果行批量补充 study_mode、duration_summary、tuition_summary（零 N+1）。"""
    if not items or len(items) != len(key_pairs):
        return
    uids = sorted({uid for uid, _ in key_pairs})
    if not uids:
        return
    ph_u = ",".join("?" * len(uids))
    has_fp = "fact_plan_2027" in caps
    has_enr = "fact_enrollment" in caps
    has_fd = "fact_duration" in caps
    has_ft = "fact_tuition" in caps

    # 1. study_mode 回填（针对缺失的行；兼容缺列极简测试夹具）
    need_sm = any(not d.get("study_mode") for d in items)
    sm_map: dict[tuple[int, str], list[str]] = {}
    if need_sm:
        if has_fp:
            try:
                for r in con.execute(
                    f"SELECT DISTINCT university_id, major_code, study_mode"
                    f" FROM fact_plan_2027 WHERE university_id IN ({ph_u})"
                    f" AND study_mode IN ('全日制','非全日制')",
                    uids,
                ).fetchall():
                    k = (int(r[0]), str(r[1]))
                    sm_map.setdefault(k, [])
                    if r[2] not in sm_map[k]:
                        sm_map[k].append(str(r[2]))
            except sqlite3.Error:
                pass
        if has_enr:
            try:
                for r in con.execute(
                    f"SELECT DISTINCT university_id, major_code, study_mode"
                    f" FROM fact_enrollment WHERE university_id IN ({ph_u})"
                    f" AND study_mode IN ('全日制','非全日制')",
                    uids,
                ).fetchall():
                    k = (int(r[0]), str(r[1]))
                    if k not in sm_map:
                        sm_map.setdefault(k, [])
                        if r[2] not in sm_map[k]:
                            sm_map[k].append(str(r[2]))
            except sqlite3.Error:
                pass

    # 2. 学制年制回填（fact_duration 专业级 > 校级 ∪ fact_plan_2027.duration_years）
    fd_rows_by_u: dict[int, list[tuple[str | None, str, float]]] = {}
    if has_fd:
        try:
            for r in con.execute(
                f"SELECT university_id, major_code, COALESCE(study_mode,'未列'), duration_years"
                f" FROM fact_duration"
                f" WHERE university_id IN ({ph_u}) AND value_status IN ('observed','derived')"
                f" AND duration_years IS NOT NULL",
                uids,
            ).fetchall():
                fd_rows_by_u.setdefault(int(r[0]), []).append((r[1], str(r[2]), round(float(r[3]), 1)))
        except sqlite3.Error:
            pass

    fp_dur_map: dict[tuple[int, str], list[float]] = {}
    if has_fp:
        try:
            q_fp = (
                f"SELECT university_id, major_code, COALESCE(study_mode,'未列'), duration_years"
                f" FROM fact_plan_2027 WHERE university_id IN ({ph_u}) AND duration_years IS NOT NULL"
            )
            for r in con.execute(q_fp, uids).fetchall():
                if sm_list and str(r[2]) not in sm_list:
                    continue
                k = (int(r[0]), str(r[1]))
                y = round(float(r[3]), 1)
                lst = fp_dur_map.setdefault(k, [])
                if y not in lst:
                    lst.append(y)
        except sqlite3.Error:
            pass

    # 3. 学费区间回填（fact_tuition 专业级 > 校级）
    ft_rows_by_u: dict[int, list[tuple[str | None, str, int]]] = {}
    if has_ft:
        try:
            for r in con.execute(
                f"SELECT university_id, major_code, COALESCE(study_mode,'未列'), amount"
                f" FROM fact_tuition"
                f" WHERE university_id IN ({ph_u}) AND value_status IN ('observed','derived')",
                uids,
            ).fetchall():
                ft_rows_by_u.setdefault(int(r[0]), []).append((r[1], str(r[2]), int(r[3])))
        except sqlite3.Error:
            pass

    def _pick_scoped(rows_u: list[tuple], mc: str, sm_filter: list[str] | None) -> list:
        maj = [x for x in rows_u if x[0] == mc]
        pool = maj if maj else [x for x in rows_u if x[0] is None]
        if not pool:
            return []
        if sm_filter:
            exact = [x for x in pool if x[1] in sm_filter]
            pool = exact if exact else [x for x in pool if x[1] == "未列"]
        return [x[2] for x in pool]

    for d, (uid, mc) in zip(items, key_pairs):
        if not d.get("study_mode"):
            modes = sm_map.get((uid, mc)) or []
            if sm_list:
                modes = [m for m in modes if m in sm_list] or list(sm_list)
            d["study_mode"] = "/".join(sorted(modes)) if modes else None

        dur_vals = _pick_scoped(fd_rows_by_u.get(uid, []), mc, sm_list)
        for fy in fp_dur_map.get((uid, mc), []):
            if fy not in dur_vals:
                dur_vals.append(fy)
        dur_vals = sorted(set(dur_vals))
        d["duration_years"] = dur_vals
        d["duration_summary"] = _fmt_duration_years(dur_vals)

        t_vals = _pick_scoped(ft_rows_by_u.get(uid, []), mc, sm_list)
        t_lo, t_hi, t_sum = _fmt_tuition_range(t_vals)
        d["tuition_min"] = t_lo
        d["tuition_max"] = t_hi
        d["tuition_summary"] = t_sum


@register("query_faceted_db")
def query_faceted_db(
    *,
    school: str | None = None,
    schools: list[str] | None = None,
    major_code: str | None = None,
    major_codes: list[str] | None = None,
    major_prefixes: list[str] | None = None,
    major_category: str | list[str] | None = None,
    major_keyword: str | None = None,
    region: str | list[str] | None = None,
    province: str | list[str] | None = None,
    province_area: str | list[str] | None = None,
    tier: str | list[str] | None = None,
    school_type: str | list[str] | None = None,
    study_mode: str | list[str] | None = None,
    duration_years: float | str | list[float | int | str] | None = None,
    duration_min: float | None = None,
    duration_max: float | None = None,
    tuition_min: int | None = None,
    tuition_max: int | None = None,
    score_min: int | None = None,
    score_max: int | None = None,
    w_min: int | None = None,
    w_max: int | None = None,
    subject_term: str | None = None,
    subject_codes: list[str] | None = None,
    year: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    first_year_min: int | None = None,
    first_year_max: int | None = None,
    latest_only: bool = True,
    limit: int = 50,
    offset: int = 0,
    db_path: Path | None = None,
) -> dict:
    """统一多维参数化检索（无强制校名，Count-first + Top-K，支持多选地区/学校/区域/层级/大类、培养方式/年制/学费/分数/科目/首次招录年份）。"""
    db = Path(db_path) if db_path is not None else _catalog_db()
    has_any = any([
        school, schools, major_code, major_codes, major_prefixes,
        major_category, major_keyword, region, province, province_area,
        tier, school_type, study_mode,
        duration_years is not None and duration_years != "" and duration_years != [],
        duration_min is not None, duration_max is not None,
        tuition_min is not None, tuition_max is not None,
        score_min is not None, score_max is not None,
        w_min is not None, w_max is not None, subject_term, subject_codes,
        year is not None, year_from is not None, year_to is not None,
        first_year_min is not None, first_year_max is not None,
    ])
    out: dict = {
        "rows": [], "total": 0, "n_schools": 0,
        "mode": "score", "tool": "query_faceted_db",
    }
    if not has_any:
        out["error"] = "请至少提供一个筛选条件（院校/地区/层级/专业/培养方式/年制/学费/分数/科目/年份）"
        return out

    lim = max(1, min(int(limit or 50), 200))
    off = max(0, int(offset or 0))
    if score_min is not None and score_max is not None and int(score_min) > int(score_max):
        score_min, score_max = score_max, score_min
    if w_min is not None and w_max is not None and int(w_min) > int(w_max):
        w_min, w_max = w_max, w_min
    if first_year_min is not None and first_year_max is not None and int(first_year_min) > int(first_year_max):
        first_year_min, first_year_max = first_year_max, first_year_min
    if tuition_min is not None:
        tuition_min = int(tuition_min)
    if tuition_max is not None:
        tuition_max = int(tuition_max)
    if tuition_min is not None and tuition_max is not None and tuition_min > tuition_max:
        tuition_min, tuition_max = tuition_max, tuition_min
    if duration_min is not None:
        duration_min = float(duration_min)
    if duration_max is not None:
        duration_max = float(duration_max)
    if duration_min is not None and duration_max is not None and duration_min > duration_max:
        duration_min, duration_max = duration_max, duration_min

    try:
        sm_list = _parse_study_modes(study_mode)
        dur_list = _parse_duration_years(duration_years)
    except ValueError as e:
        out["error"] = str(e)
        return out

    has_dur_filter = bool(dur_list or duration_min is not None or duration_max is not None)
    has_tuition_filter = bool(tuition_min is not None or tuition_max is not None)

    # 当按考试科目 / 2027 新开 / 培养方式检索且未限定分数或历史年份时，
    # 以 fact_plan_2027 按 (校, 专业) 归并查询并附带最新历史院线参考。
    subject_only_mode = bool(
        (subject_term or subject_codes or first_year_min is not None or first_year_max is not None or sm_list)
        and score_min is None and score_max is None
        and w_min is None and w_max is None
        and year is None and year_from is None and year_to is None
    )

    try:
        con = _connect_ro(db)
        try:
            caps = _catalog_caps(con, db)
            has_mvp = "mv_score_panel" in caps
            latest_col = _mvp_latest_col(con, db) if has_mvp else "is_latest"
            has_subj_opt = "dim_subject_dict_meta" in caps and "dim_subject_dict_item" in caps
            has_pfy = "dim_program_first_year" in caps
            has_mps = "mv_program_subject_summary" in caps
            has_fp = "fact_plan_2027" in caps
            has_enr = "fact_enrollment" in caps
            has_fd = "fact_duration" in caps
            has_ft = "fact_tuition" in caps
            has_fp_dur = False
            if has_fp:
                fp_cols = {r[1] for r in con.execute("PRAGMA table_info(fact_plan_2027)").fetchall()}
                has_fp_dur = "duration_years" in fp_cols
            checked_at = _snapshot_checked_at(db)
            is_single_sc, _ = _resolve_school_list(con, school, schools)

            if subject_only_mode:
                if has_subj_opt:
                    subj_clause, subj_params = _subject_exists_clause_opt(
                        db, subject_term, subject_codes, for_mvp=False,
                    )
                else:
                    subj_clause, subj_params = _subject_exists_clause(db, subject_term, subject_codes)
            elif has_mvp and has_subj_opt:
                subj_clause, subj_params = _subject_exists_clause_opt(
                    db, subject_term, subject_codes, for_mvp=True, alias="p", has_summary=has_mps,
                )
            else:
                subj_clause, subj_params = _subject_exists_clause(db, subject_term, subject_codes)

            if isinstance(subj_clause, str) and subj_clause.startswith("__ERROR__:"):
                err_code = subj_clause.split(":", 1)[1]
                out["error"] = err_code
                if subj_params:
                    out["error_names"] = subj_params
                if subject_term:
                    hits = con.execute(
                        "SELECT code, canonical_name FROM dim_major"
                        " WHERE canonical_name LIKE ? ESCAPE '\\' LIMIT 5",
                        ("%" + _like_literal(_strip_zero_width(subject_term)) + "%",),
                    ).fetchall()
                    if hits:
                        out["major_name_hits"] = [{"code": r[0], "name": r[1]} for r in hits]
                return out

            cols_school = {r[1] for r in con.execute("PRAGMA table_info(dim_school)")}
            dycl_sel = ", u.is_dycl" if "is_dycl" in cols_school else ""
            if first_year_min is not None or first_year_max is not None:
                out["first_year_note"] = _FIRST_YEAR_NOTE

            def _append_td_clauses(w_lst: list[str], p_lst: list, uid_expr: str, mc_expr: str) -> None:
                if has_dur_filter:
                    d_sql, d_p = _duration_exists_clause(
                        uid_expr, mc_expr, sm_list, dur_list, duration_min, duration_max,
                        has_fd=has_fd, has_fp_dur=has_fp_dur,
                    )
                    w_lst.append(d_sql)
                    p_lst.extend(d_p)
                if has_tuition_filter:
                    t_sql, t_p = _tuition_exists_clause(
                        uid_expr, mc_expr, sm_list, tuition_min, tuition_max,
                        has_tuition=has_ft,
                    )
                    w_lst.append(t_sql)
                    p_lst.extend(t_p)

            if subject_only_mode:
                out["mode"] = "subject"
                where, params = _build_school_major_predicates(
                    con, school=school, schools=schools, region=region, province=province,
                    province_area=province_area, tier=tier, school_type=school_type,
                    major_code=major_code, major_codes=major_codes,
                    major_prefixes=major_prefixes, major_category=major_category,
                    major_keyword=major_keyword, major_alias="fp",
                )
                if subj_clause:
                    where.append(subj_clause)
                    params.extend(subj_params)
                if sm_list:
                    where.append("fp.study_mode IN (" + ",".join("?" * len(sm_list)) + ")")
                    params.extend(sm_list)
                _append_td_clauses(where, params, "fp.university_id", "fp.major_code")

                if has_subj_opt and has_pfy:
                    use_fy_filter = first_year_min is not None or first_year_max is not None
                    if first_year_min is not None:
                        ymin = int(first_year_min)
                        if not 1990 <= ymin <= 2100:
                            raise ValueError(f"first_year_min 超出合理范围: {first_year_min}")
                        where.append("pfy.first_seen_year >= ?")
                        params.append(ymin)
                    if first_year_max is not None:
                        ymax = int(first_year_max)
                        if not 1990 <= ymax <= 2100:
                            raise ValueError(f"first_year_max 超出合理范围: {first_year_max}")
                        if ymax < 2027:
                            where.append("pfy.first_seen_year <= ?")
                            params.append(ymax)
                    pfy_join = "JOIN" if use_fy_filter else "LEFT JOIN"
                    base_from = (
                        " FROM fact_plan_2027 fp"
                        " JOIN dim_subject_dict sd ON sd.subject_dict_id = fp.subject_dict_id"
                        " JOIN dim_subject_dict_meta sdm ON sdm.subject_dict_id = fp.subject_dict_id"
                        " JOIN dim_school u ON u.university_id = fp.university_id"
                        " LEFT JOIN dim_major m ON m.code = fp.major_code"
                        f" {pfy_join} dim_program_first_year pfy"
                        "   ON pfy.university_id = fp.university_id AND pfy.major_code = fp.major_code"
                    )
                    fy_select = ", MIN(COALESCE(pfy.first_seen_year, 2027)) AS first_seen_year"
                else:
                    fy_w, fy_p = _first_seen_predicates("fp", first_year_min, first_year_max)
                    where.extend(fy_w)
                    params.extend(fy_p)
                    base_from = (
                        " FROM fact_plan_2027 fp"
                        " JOIN dim_subject_dict sd ON sd.subject_dict_id = fp.subject_dict_id"
                        " JOIN dim_school u ON u.university_id = fp.university_id"
                        " LEFT JOIN dim_major m ON m.code = fp.major_code"
                    )
                    fy_select = ""

                w_sql = " WHERE " + " AND ".join(where) if where else ""
                cnt = con.execute(
                    "SELECT COUNT(DISTINCT fp.university_id || '|' ||"
                    " COALESCE(fp.major_code, char(1))),"
                    " COUNT(DISTINCT fp.university_id), COUNT(*)" + base_from + w_sql,
                    params,
                ).fetchone()
                out["total"] = int(cnt[0] or 0)
                out["n_schools"] = int(cnt[1] or 0)
                out["total_directions"] = int(cnt[2] or 0)
                sql = (
                    "SELECT fp.university_id, u.name AS school, u.short_name AS school_abbr,"
                    " u.province, u.province_area, u.school_type, u.is_985, u.is_211" + dycl_sel + ","
                    " fp.major_code, MAX(COALESCE(fp.major_name, m.canonical_name)) AS major_name,"
                    " COUNT(*) AS dir_count,"
                    " GROUP_CONCAT(DISTINCT NULLIF(fp.direction_name, '')) AS dir_names,"
                    " GROUP_CONCAT(DISTINCT CASE WHEN fp.study_mode IN ('全日制','非全日制') THEN fp.study_mode END) AS study_modes,"
                    " SUM(fp.plan_count) AS plan_count,"
                    " MAX(fp.source_url) AS source_url,"
                    " MAX(fp.value_status) AS value_status,"
                    " MAX(sd.exam_subjects_json) AS exam_subjects_json"
                    + fy_select
                    + base_from + w_sql
                    + " GROUP BY fp.university_id, fp.major_code"
                    + " ORDER BY (CASE WHEN u.is_985=1 THEN 0 WHEN u.is_211=1 THEN 1 ELSE 2 END),"
                      " u.name, fp.major_code LIMIT ? OFFSET ?"
                )
                raw_rows = con.execute(sql, params + [lim, off]).fetchall()
                score_map: dict[tuple[int, str], dict] = {}
                uids = sorted({int(r["university_id"]) for r in raw_rows})
                mcodes = sorted({str(r["major_code"]) for r in raw_rows if r["major_code"]})
                plan_lookup = None if has_mps else _plan_subject_lookup(db)
                first_map = {} if fy_select else _lookup_first_seen_map(con, uids, mcodes)
                if uids and mcodes:
                    try:
                        ph_u = ",".join("?" * len(uids))
                        ph_m = ",".join("?" * len(mcodes))
                        if has_mvp:
                            srows = con.execute(
                                f"SELECT university_id, major_code, year,"
                                f" score_raw, caliber, subject_scheme, score_w, natline"
                                f" FROM mv_score_panel"
                                f" WHERE {latest_col} = 1 AND university_id IN ({ph_u}) AND major_code IN ({ph_m})"
                                f" ORDER BY year DESC",
                                uids + mcodes,
                            ).fetchall()
                        else:
                            panel = panel_index.panel_ready(db)
                            tbl = "panel.panel_effective"
                            if panel is None or not panel_index.attach(con, panel):
                                tbl = "v_score_line_effective"
                            srows = con.execute(
                                f"SELECT e.university_id, e.major_code, e.year,"
                                f" COALESCE(e.dept_line_max, e.school_line) AS score_raw,"
                                f" e.caliber, e.subject_scheme,"
                                f" COALESCE(e.dept_line_max, e.school_line) - MAX(fs.national_total_ref) AS score_w,"
                                f" MAX(fs.national_total_ref) AS natline"
                                f" FROM {tbl} e"
                                f" LEFT JOIN fact_score_line fs ON fs.university_id=e.university_id"
                                f"   AND fs.major_code=e.major_code AND fs.year=e.year"
                                f"   AND fs.value_status IN ('observed','derived')"
                                f" WHERE e.university_id IN ({ph_u}) AND e.major_code IN ({ph_m})"
                                f" GROUP BY e.university_id, e.major_code, e.year"
                                f" ORDER BY e.year DESC",
                                uids + mcodes,
                            ).fetchall()
                        for sr in srows:
                            key = (int(sr["university_id"]), str(sr["major_code"]))
                            if key not in score_map:
                                score_map[key] = dict(sr)
                    except sqlite3.Error:
                        pass
                items: list[dict] = []
                key_pairs: list[tuple[int, str]] = []
                for r in raw_rows:
                    key = (int(r["university_id"]), str(r["major_code"]))
                    key_pairs.append(key)
                    sc = score_map.get(key) or {}
                    subs = []
                    try:
                        for x in json.loads(r["exam_subjects_json"] or "[]"):
                            c2 = str(x.get("code") or "").strip()
                            n2 = str(x.get("name") or "").strip()
                            if n2 and n2 != "无":
                                subs.append({"code": c2 if c2 != "--" else "", "name": n2})
                    except ValueError:
                        pass
                    ps_str = ",".join(sorted({s["code"] for s in subs if s["code"]})) or (
                        plan_lookup.get((r["school"], r["major_code"])) if plan_lookup else None
                    )
                    dnames = [d.strip() for d in str(r["dir_names"] or "").split(",") if d.strip()]
                    dcount = int(r["dir_count"] or 1)
                    if dnames:
                        dir_summary = "、".join(dnames[:3]) + (f" 等{dcount}方向" if dcount > 3 or len(dnames) > 3 else "")
                    elif dcount > 1:
                        dir_summary = f"{dcount}个方向"
                    else:
                        dir_summary = None
                    fsy = int(r["first_seen_year"]) if fy_select else first_map.get(key, 2027)
                    sm_str = "/".join(sorted({x.strip() for x in str(r["study_modes"] or "").split(",") if x.strip()})) or None
                    items.append({
                        "school": r["school"],
                        "major_code": r["major_code"],
                        "major_name": r["major_name"],
                        "direction_name": dir_summary,
                        "direction_count": dcount,
                        "study_mode": sm_str,
                        "raw_key": r["major_code"],
                        "year": sc.get("year") or 2027,
                        "score_w": sc.get("score_w"),
                        "score_raw": sc.get("score_raw"),
                        "natline": sc.get("natline"),
                        "yuanxian": sc.get("score_raw"),
                        "yuanxian_derived": sc.get("caliber") == "school_line_only" if sc else False,
                        "quota": r["plan_count"],
                        "subject_combo": sc.get("subject_scheme") or "2027计划",
                        "plan_subjects": ps_str,
                        "subjects": subs,
                        "province": r["province"],
                        "province_area": r["province_area"],
                        "school_type": r["school_type"],
                        "tier_tags": _tier_tags_of(r),
                        "first_seen_year": fsy,
                        "is_new_2027": fsy == 2027,
                        "value_status": r["value_status"],
                        "citation": {
                            "url": r["source_url"],
                            "quote": f"2027招生计划（{dir_summary or r['major_name']}）",
                            "evidence_ref": "fact_plan_2027",
                            "grade": r["value_status"] or "observed",
                            "checked_at": checked_at,
                        },
                    })
                _enrich_facet_extras(con, items, key_pairs, caps, sm_list=sm_list or None)
                annotate_comparability(items)
                out["rows"] = items
                return out

            # Score-line faceted mode
            if has_mvp:
                where, params = _build_school_major_predicates(
                    con, school=school, schools=schools, region=region, province=province,
                    province_area=province_area, tier=tier, school_type=school_type,
                    major_code=major_code, major_codes=major_codes,
                    major_prefixes=major_prefixes, major_category=major_category,
                    major_keyword=major_keyword, major_alias="p", mvp_mode=True,
                )
                where.insert(0, "p.has_nref = 1")
                if year is not None:
                    y = int(year)
                    if not 1990 <= y <= 2100:
                        raise ValueError(f"year 超出合理范围: {year}")
                    where.append("p.year = ?")
                    params.append(y)
                else:
                    if year_from is not None:
                        yf = int(year_from)
                        if not 1990 <= yf <= 2100:
                            raise ValueError(f"year_from 超出合理范围: {year_from}")
                        where.append("p.year >= ?")
                        params.append(yf)
                    if year_to is not None:
                        yt = int(year_to)
                        if not 1990 <= yt <= 2100:
                            raise ValueError(f"year_to 超出合理范围: {year_to}")
                        where.append("p.year <= ?")
                        params.append(yt)
                if score_min is not None:
                    where.append("p.score_raw >= ?")
                    params.append(int(score_min))
                if score_max is not None:
                    where.append("p.score_raw <= ?")
                    params.append(int(score_max))
                if w_min is not None:
                    where.append("p.score_w >= ?")
                    params.append(int(w_min))
                if w_max is not None:
                    where.append("p.score_w <= ?")
                    params.append(int(w_max))
                if subj_clause:
                    if has_subj_opt:
                        where.append(subj_clause)
                    else:
                        where.append(
                            "EXISTS (SELECT 1 FROM fact_plan_2027 fp"
                            " JOIN dim_subject_dict sd ON sd.subject_dict_id = fp.subject_dict_id"
                            " WHERE fp.university_id = p.university_id AND fp.major_code = p.major_code"
                            " AND " + subj_clause + ")"
                        )
                    params.extend(subj_params)
                if sm_list:
                    sm_sql, sm_p = _study_mode_exists_clause(
                        "p.university_id", "p.major_code", sm_list, has_fp=has_fp, has_enr=has_enr,
                    )
                    where.append(sm_sql)
                    params.extend(sm_p)
                _append_td_clauses(where, params, "p.university_id", "p.major_code")
                if first_year_min is not None:
                    ymin = int(first_year_min)
                    if not 1990 <= ymin <= 2100:
                        raise ValueError(f"first_year_min 超出合理范围: {first_year_min}")
                    where.append("p.first_seen_year >= ?")
                    params.append(ymin)
                if first_year_max is not None:
                    ymax = int(first_year_max)
                    if not 1990 <= ymax <= 2100:
                        raise ValueError(f"first_year_max 超出合理范围: {first_year_max}")
                    if ymax < 2027:
                        where.append("p.first_seen_year <= ?")
                        params.append(ymax)
                if latest_only and year is None and year_from is None and year_to is None and not is_single_sc:
                    where.append(f"p.{latest_col} = 1")

                w_sql = " WHERE " + " AND ".join(where)
                cnt = con.execute(
                    "SELECT COUNT(*), COUNT(DISTINCT p.university_id) FROM mv_score_panel p" + w_sql,
                    params,
                ).fetchone()
                out["total"] = int(cnt[0] or 0)
                out["n_schools"] = int(cnt[1] or 0)
                sql = (
                    "SELECT p.university_id, p.school_name, p.province, p.province_area,"
                    " p.school_type, p.is_985, p.is_211, p.is_dycl, p.major_code,"
                    " p.major_name, p.year, p.score_raw, p.score_w, p.natline,"
                    " p.caliber, p.subject_scheme, p.n_ambiguous, p.n_raw_rows,"
                    " p.dept_line_min, p.dept_line_max, p.n_dept_lines,"
                    " p.is_site, p.quota, p.first_seen_year, p.plan_subject_codes"
                    " FROM mv_score_panel p"
                    + w_sql
                    + " ORDER BY p.year DESC, p.score_w DESC, p.school_name, p.major_code"
                    " LIMIT ? OFFSET ?"
                )
                rows = con.execute(sql, params + [lim, off]).fetchall()
                items = _format_mvp_rows(con, rows, checked_at, with_meta=True)
                key_pairs = [(int(r["university_id"]), str(r["major_code"])) for r in rows]
                _enrich_facet_extras(con, items, key_pairs, caps, sm_list=sm_list or None)
                annotate_comparability(items)
                out["rows"] = items
                return out

            plan_lookup = _plan_subject_lookup(db)
            try:
                panel = panel_index.panel_ready(db)
                if panel is not None and not panel_index.attach(con, panel):
                    panel = None
            except Exception:
                panel = None

            where, params = _build_school_major_predicates(
                con, school=school, schools=schools, region=region, province=province,
                province_area=province_area, tier=tier, school_type=school_type,
                major_code=major_code, major_codes=major_codes,
                major_prefixes=major_prefixes, major_category=major_category,
                major_keyword=major_keyword, major_alias="e",
            )
            fs_extra = []
            fs_params: list = []
            if year is not None:
                y = int(year)
                if not 1990 <= y <= 2100:
                    raise ValueError(f"year 超出合理范围: {year}")
                where.append("e.year = ?")
                params.append(y)
                fs_extra.append("fs.year = ?")
                fs_params.append(y)
            else:
                if year_from is not None:
                    yf = int(year_from)
                    if not 1990 <= yf <= 2100:
                        raise ValueError(f"year_from 超出合理范围: {year_from}")
                    where.append("e.year >= ?")
                    params.append(yf)
                    fs_extra.append("fs.year >= ?")
                    fs_params.append(yf)
                if year_to is not None:
                    yt = int(year_to)
                    if not 1990 <= yt <= 2100:
                        raise ValueError(f"year_to 超出合理范围: {year_to}")
                    where.append("e.year <= ?")
                    params.append(yt)
                    fs_extra.append("fs.year <= ?")
                    fs_params.append(yt)

            if score_min is not None:
                where.append("COALESCE(e.dept_line_max, e.school_line) >= ?")
                params.append(int(score_min))
            if score_max is not None:
                where.append("COALESCE(e.dept_line_max, e.school_line) <= ?")
                params.append(int(score_max))
            if w_min is not None:
                where.append("(COALESCE(e.dept_line_max, e.school_line) - f.nref) >= ?")
                params.append(int(w_min))
            if w_max is not None:
                where.append("(COALESCE(e.dept_line_max, e.school_line) - f.nref) <= ?")
                params.append(int(w_max))

            if subj_clause:
                where.append(
                    "EXISTS (SELECT 1 FROM fact_plan_2027 fp"
                    " JOIN dim_subject_dict sd ON sd.subject_dict_id = fp.subject_dict_id"
                    " WHERE fp.university_id = e.university_id AND fp.major_code = e.major_code"
                    " AND " + subj_clause + ")"
                )
                params.extend(subj_params)
            if sm_list:
                sm_sql, sm_p = _study_mode_exists_clause(
                    "e.university_id", "e.major_code", sm_list, has_fp=has_fp, has_enr=has_enr,
                )
                where.append(sm_sql)
                params.extend(sm_p)
            _append_td_clauses(where, params, "e.university_id", "e.major_code")

            fy_w2, fy_p2 = _first_seen_predicates("e", first_year_min, first_year_max)
            where.extend(fy_w2)
            params.extend(fy_p2)

            src_tbl = "panel.panel_effective" if panel is not None else "v_score_line_effective"
            if latest_only and year is None and year_from is None and year_to is None and not is_single_sc:
                where.append(
                    f"e.year = (SELECT MAX(e2.year) FROM {src_tbl} e2"
                    " WHERE e2.university_id = e.university_id AND e2.major_code = e.major_code)"
                )

            if is_single_sc and school:
                resolved_s = _resolve_school_exact(con, school)
                sub_pred = "(SELECT university_id FROM dim_school WHERE name = ?)"
                fs_pred = " AND ".join(["fs.university_id = " + sub_pred, *fs_extra])
                fe_pred = "fe.university_id = " + sub_pred
                pe_pred = "pe.university_id = " + sub_pred
                head_params = [resolved_s] + fs_params + [resolved_s, resolved_s]
            else:
                fs_pred = " AND ".join(fs_extra) if fs_extra else "1=1"
                fe_pred = "1=1"
                pe_pred = "1=1"
                head_params = list(fs_params)

            core_sql = (
                _CORE_SELECT
                .replace("SELECT u.name AS school,", "SELECT u.university_id, u.province, u.province_area, u.school_type, u.is_985, u.is_211" + dycl_sel + ", u.name AS school,")
                .replace(" FROM v_score_line_effective e", f" FROM {src_tbl} e")
                .replace("{FS_PRED}", fs_pred)
                .replace("{FE_PRED}", fe_pred)
                .replace("{PE_PRED}", pe_pred)
            )
            w_sql = " WHERE " + " AND ".join(where) if where else ""
            if w_min is not None or w_max is not None:
                cnt_sql = f"SELECT COUNT(*), COUNT(DISTINCT school) FROM ({core_sql}{w_sql})"
                cnt = con.execute(cnt_sql, head_params + params).fetchone()
            else:
                # A-03（agy F1）：与列表同源——包 core_sql 计数，保证
                # national_total_ref 等内连接语义一致（原裸计数把无有效
                # nref 组的行也计入，total 与整页 rows 差一）。
                cnt_sql = (
                    "SELECT COUNT(*), COUNT(DISTINCT school)"
                    f" FROM ({core_sql}{w_sql})"
                )
                cnt = con.execute(cnt_sql, head_params + params).fetchone()

            out["total"] = int(cnt[0] or 0)
            out["n_schools"] = int(cnt[1] or 0)

            order_sql = " ORDER BY e.year DESC, COALESCE(score_w, -999) DESC, u.name, e.major_code LIMIT ? OFFSET ?"
            rows = con.execute(core_sql + w_sql + order_sql, head_params + params + [lim, off]).fetchall()
            uids2 = sorted({int(r["university_id"]) for r in rows if "university_id" in r.keys()})
            mcodes2 = sorted({str(r["major_code"]) for r in rows if r["major_code"]})
            first_map2 = _lookup_first_seen_map(con, uids2, mcodes2) if (uids2 and mcodes2) else {}
            items = []
            key_pairs2 = []
            for r in rows:
                d = _row_to_dict(r, checked_at, plan_lookup)
                d["province"] = r["province"]
                d["province_area"] = r["province_area"]
                d["school_type"] = r["school_type"]
                d["tier_tags"] = _tier_tags_of(r)
                if "university_id" in r.keys():
                    uid_i = int(r["university_id"])
                    key_pairs2.append((uid_i, str(r["major_code"])))
                    fsy2 = first_map2.get((uid_i, str(r["major_code"])))
                    if fsy2 is not None:
                        d["first_seen_year"] = fsy2
                        d["is_new_2027"] = fsy2 == 2027
                items.append(d)
            _enrich_facet_extras(con, items, key_pairs2, caps, sm_list=sm_list or None)
            annotate_comparability(items)
            out["rows"] = items
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_faceted_db failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


