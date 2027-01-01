# -*- coding: utf-8 -*-
"""tools/db_compare: 校际项目对比、科目明细、学费学制及血缘/调剂专项工具。"""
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
    _resolve_school_flex,
    _strip_zero_width,
)
from .db_faceted import (
    _FIRST_YEAR_NOTE,
    _fmt_duration_years,
    _fmt_tuition_range,
    _lookup_first_seen_map,
    query_faceted_db,
)
from .. import lineage as _lineage
from ..comparability import annotate_comparability
from ..regions import parse_multi_values as _parse_multi_values

_log = logging.getLogger("kaoyan.db")

def _parse_subjects_json(raw_json: str | None) -> tuple[list[dict], str]:
    subs: list[dict] = []
    codes: list[str] = []
    if not raw_json:
        return subs, ""
    try:
        arr = json.loads(raw_json)
    except (TypeError, ValueError):
        return subs, ""
    if not isinstance(arr, list):
        return subs, ""
    for x in arr:
        if not isinstance(x, dict):
            continue
        c2 = str(x.get("code") or "").strip()
        n2 = str(x.get("name") or "").strip()
        code_clean = "" if c2 in ("", "--") else c2
        if code_clean and code_clean not in codes:
            codes.append(code_clean)
        if n2 and n2 != "无":
            subs.append({"code": code_clean, "name": n2})
    return subs, ",".join(sorted(codes))


def query_program_subjects(
    pairs: list[tuple[str, str]],
    db_path: Path | None = None,
) -> list[dict]:
    """批量查询指定 (院校, 专业码) 在 2027 招生计划中的分学院/方向考试科目中文明细。"""
    clean_pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for sc, mc in pairs or ():
        s = str(sc or "").strip()
        m = str(mc or "").strip()
        if s and m and (s, m) not in seen:
            seen.add((s, m))
            clean_pairs.append((s, m))
    if not clean_pairs:
        return []
    db = Path(db_path) if db_path is not None else _catalog_db()
    out: list[dict] = []
    try:
        con = _connect_ro(db)
        try:
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_plan_2027'"
            ).fetchone():
                return []
            has_sd = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dim_subject_dict'"
            ).fetchone() is not None
            resolved: list[tuple[str, str]] = []
            for sc, mc in clean_pairs[:24]:
                resolved.append((_resolve_school_exact(con, sc), mc))
            schools = sorted({s for s, _ in resolved})
            mcodes = sorted({m for _, m in resolved})
            ph_s = ",".join("?" * len(schools))
            ph_m = ",".join("?" * len(mcodes))
            sd_sel = ", sd.exam_subjects_json" if has_sd else ", NULL AS exam_subjects_json"
            sd_join = " LEFT JOIN dim_subject_dict sd ON sd.subject_dict_id = fp.subject_dict_id" if has_sd else ""
            rows = con.execute(
                "SELECT u.name AS school, fp.major_code,"
                " COALESCE(fp.major_name, m.canonical_name) AS major_name,"
                " fp.department_name, fp.direction_name, fp.plan_count,"
                " fp.study_mode, fp.value_status, fp.source_url"
                + sd_sel
                + " FROM fact_plan_2027 fp"
                " JOIN dim_school u ON u.university_id = fp.university_id"
                " LEFT JOIN dim_major m ON m.code = fp.major_code"
                + sd_join
                + f" WHERE u.name IN ({ph_s}) AND fp.major_code IN ({ph_m})"
                " ORDER BY u.name, fp.major_code, fp.department_name, fp.direction_name",
                schools + mcodes,
            ).fetchall()
            wanted = set(resolved)
            seen_combo: set[tuple[str, str, str, str]] = set()
            for r in rows:
                key = (str(r["school"]), str(r["major_code"]))
                if key not in wanted:
                    continue
                subs, ps_csv = _parse_subjects_json(r["exam_subjects_json"])
                ckey = (
                    key[0],
                    key[1],
                    str(r["department_name"] or ""),
                    ps_csv,
                )
                if ckey in seen_combo:
                    continue
                seen_combo.add(ckey)
                out.append({
                    "school": key[0],
                    "major_code": key[1],
                    "major_name": r["major_name"],
                    "department_name": r["department_name"],
                    "direction_name": r["direction_name"],
                    "study_mode": r["study_mode"],
                    "plan_count": r["plan_count"],
                    "plan_subjects": ps_csv,
                    "subjects": subs,
                    "value_status": r["value_status"],
                    "source_url": r["source_url"],
                })
        finally:
            _close_ro(con, db)
    except sqlite3.Error as e:
        _log.warning("query_program_subjects failed: %r", e)
    return out


def _compare_plan2027_fill(
    con: sqlite3.Connection,
    missing_reqs: list[tuple[dict, str, str | None]],
    checked_at: str | None,
) -> dict[tuple[str, str], list[dict]]:
    """为缺失历史院线的 (school, major_code) 回退补齐 fact_plan_2027 计划与科目行。"""
    targets = [(sc, mc) for _, sc, mc in missing_reqs if sc and mc]
    if not targets:
        return {}
    has_fp = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_plan_2027'"
    ).fetchone() is not None
    has_sd = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dim_subject_dict'"
    ).fetchone() is not None
    schools = sorted({sc for sc, _ in targets})
    mcodes = sorted({mc for _, mc in targets})
    ph_s = ",".join("?" * len(schools))
    ph_m = ",".join("?" * len(mcodes))
    school_meta: dict[str, sqlite3.Row] = {}
    for r in con.execute(
        f"SELECT university_id, name, province, province_area, school_type, is_985, is_211"
        f" FROM dim_school WHERE name IN ({ph_s})",
        schools,
    ).fetchall():
        school_meta[str(r["name"])] = r
    major_meta: dict[str, str] = {}
    for r in con.execute(
        f"SELECT code, canonical_name FROM dim_major WHERE code IN ({ph_m})",
        mcodes,
    ).fetchall():
        major_meta[str(r["code"])] = str(r["canonical_name"] or "")

    filled: dict[tuple[str, str], list[dict]] = {}
    if has_fp:
        sd_sel = ", sd.exam_subjects_json" if has_sd else ", NULL AS exam_subjects_json"
        sd_join = " LEFT JOIN dim_subject_dict sd ON sd.subject_dict_id = fp.subject_dict_id" if has_sd else ""
        prows = con.execute(
            "SELECT u.name AS school, u.province, u.province_area, u.school_type, u.is_985, u.is_211,"
            " fp.major_code, COALESCE(fp.major_name, m.canonical_name) AS major_name,"
            " fp.department_name, fp.direction_name, fp.study_mode, fp.plan_count,"
            " fp.value_status, fp.source_url"
            + sd_sel
            + " FROM fact_plan_2027 fp"
            " JOIN dim_school u ON u.university_id = fp.university_id"
            " LEFT JOIN dim_major m ON m.code = fp.major_code"
            + sd_join
            + f" WHERE u.name IN ({ph_s}) AND fp.major_code IN ({ph_m})"
            " ORDER BY (CASE WHEN fp.value_status='observed' THEN 0 ELSE 1 END), fp.plan_count DESC",
            schools + mcodes,
        ).fetchall()
        grouped: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for r in prows:
            grouped.setdefault((str(r["school"]), str(r["major_code"])), []).append(r)
        for (sc, mc), rs in grouped.items():
            # 按不同科目组合去重归并（若存在多种考试科目如 11408 vs 22408 各保留一条代表，避免混淆）
            by_combo: dict[str, dict] = {}
            for r in rs:
                subs, ps_csv = _parse_subjects_json(r["exam_subjects_json"])
                ckey = ps_csv or str(r["value_status"] or "")
                cur = by_combo.get(ckey)
                pc = int(r["plan_count"]) if isinstance(r["plan_count"], int) else None
                if cur is None:
                    by_combo[ckey] = {
                        "row": r,
                        "subs": subs,
                        "ps_csv": ps_csv,
                        "quota": pc,
                        "dirs": [str(r["direction_name"]).strip()] if r["direction_name"] else [],
                    }
                else:
                    if pc is not None:
                        cur["quota"] = (cur["quota"] or 0) + pc
                    dn = str(r["direction_name"] or "").strip()
                    if dn and dn not in cur["dirs"]:
                        cur["dirs"].append(dn)
            items_out: list[dict] = []
            for ckey, info in by_combo.items():
                r0 = info["row"]
                is_obs = bool(info["subs"]) or r0["value_status"] == "observed"
                dir_summary = "、".join(info["dirs"][:3]) if info["dirs"] else None
                items_out.append({
                    "school": sc,
                    "major_code": mc,
                    "major_name": r0["major_name"] or major_meta.get(mc) or "",
                    "direction_name": dir_summary,
                    "study_mode": r0["study_mode"],
                    "raw_key": mc,
                    "year": 2027,
                    "score_w": None,
                    "score_raw": None,
                    "natline": None,
                    "yuanxian": None,
                    "yuanxian_derived": False,
                    "quota": info["quota"],
                    "subject_combo": "2027计划" if is_obs else "2027计划(待采集)",
                    "plan_subjects": info["ps_csv"] or None,
                    "subjects": info["subs"],
                    "province": r0["province"],
                    "province_area": r0["province_area"],
                    "school_type": r0["school_type"],
                    "tier_tags": _tier_tags_of(r0),
                    "value_status": r0["value_status"] or ("observed" if is_obs else "not_collected"),
                    "citation": {
                        "url": r0["source_url"],
                        "quote": f"2027招生计划（{dir_summary or r0['major_name'] or mc}）",
                        "evidence_ref": "fact_plan_2027",
                        "grade": r0["value_status"] or "observed",
                        "checked_at": checked_at,
                    },
                })
            filled[(sc, mc)] = items_out

    for _, sc, mc in missing_reqs:
        if (sc, mc) not in filled and sc in school_meta and mc:
            sm = school_meta[sc]
            filled[(sc, mc)] = [{
                "school": sc,
                "major_code": mc,
                "major_name": major_meta.get(mc) or "",
                "raw_key": mc,
                "year": None,
                "score_w": None,
                "score_raw": None,
                "natline": None,
                "yuanxian": None,
                "yuanxian_derived": False,
                "quota": None,
                "subject_combo": "暂无数据",
                "plan_subjects": None,
                "subjects": [],
                "province": sm["province"],
                "province_area": sm["province_area"],
                "school_type": sm["school_type"],
                "tier_tags": _tier_tags_of(sm),
                "value_status": "not_collected",
                "citation": {
                    "url": None,
                    "quote": None,
                    "evidence_ref": "dim_school",
                    "grade": None,
                    "checked_at": checked_at,
                },
            }]
    return filled


def _sanitize_user_compare_item(it: dict, sc: str, mc: str | None) -> dict:
    """Bound untrusted client fallback compare rows (prevent spoofed scores/payload injection)."""
    yx_raw = it.get("yuanxian")
    yx_ok = (
        float(yx_raw)
        if isinstance(yx_raw, (int, float)) and not isinstance(yx_raw, bool) and 0 <= float(yx_raw) <= 500
        else None
    )
    yr_raw = it.get("year")
    yr_ok = int(yr_raw) if yr_raw is not None and str(yr_raw).isdigit() and 1990 <= int(yr_raw) <= 2100 else None
    subj_clean = []
    if isinstance(it.get("subjects"), list):
        for s_it in it["subjects"][:6]:
            if isinstance(s_it, dict) and s_it.get("code"):
                subj_clean.append({"code": str(s_it["code"])[:12], "name": str(s_it.get("name") or "")[:40]})
    return {
        "school": str(sc or "")[:60],
        "major_code": str(mc)[:12] if mc else None,
        "year": yr_ok,
        "yuanxian": yx_ok,
        "subjects": subj_clean,
        "subject_combo": str(it.get("subject_combo") or "")[:60],
        "user_supplied": True,
    }


def compare_programs_db(
    items: list[dict],
    limit_per_item: int = 10,
    db_path: Path | None = None,
) -> list[dict]:
    """/api/compare 与对话多专业对比批量查询：优先 mv_score_panel（含无国家线行），
    对无历史院线的 (校, 专业码) 自动回退 fact_plan_2027 补齐科目与计划。"""
    if not items:
        return []
    db = Path(db_path) if db_path is not None else _catalog_db()
    lim = max(1, min(int(limit_per_item or 10), 50))
    try:
        con = _connect_ro(db)
        try:
            has_mvp = "mv_score_panel" in _catalog_caps(con, db)
            reqs: list[tuple[dict, str, str | None, int | None]] = []
            resolved_schools: list[str] = []
            exact_codes: list[str] = []
            all_exact = True
            for it in items[:20]:
                sc = str(it.get("school") or "").strip()
                if not sc:
                    continue
                mc = str(it.get("major_code") or "").strip() or None
                yr_raw = it.get("year")
                yr = int(yr_raw) if yr_raw is not None and str(yr_raw).isdigit() else None
                res_sc = _resolve_school_exact(con, sc)
                reqs.append((it, res_sc, mc, yr))
                if res_sc not in resolved_schools:
                    resolved_schools.append(res_sc)
                if mc and len(mc) > 4:
                    if mc not in exact_codes:
                        exact_codes.append(mc)
                else:
                    all_exact = False
            if not reqs:
                return []
            checked_at = _snapshot_checked_at(db)
            ph_s = ",".join("?" * len(resolved_schools))
            params: list = list(resolved_schools)
            extra = ""
            if all_exact and exact_codes:
                ph_m = ",".join("?" * len(exact_codes))
                extra = f" AND {{ALIAS}}.major_code IN ({ph_m})"
                params.extend(exact_codes)

            if has_mvp:
                raw_rows = con.execute(
                    "SELECT p.university_id, p.school_name, p.province, p.province_area,"
                    " p.school_type, p.is_985, p.is_211, p.is_dycl, p.major_code,"
                    " p.major_name, p.year, p.score_raw, p.score_w, p.natline,"
                    " p.caliber, p.subject_scheme, p.n_ambiguous, p.n_raw_rows,"
                    " p.dept_line_min, p.dept_line_max, p.n_dept_lines,"
                    " p.is_site, p.quota, p.first_seen_year, p.plan_subject_codes"
                    f" FROM mv_score_panel p WHERE p.score_raw IS NOT NULL AND p.school_name IN ({ph_s})"
                    + extra.replace("{ALIAS}", "p")
                    + " ORDER BY p.year DESC, COALESCE(p.score_w, -999) DESC, p.school_name, p.major_code",
                    params,
                ).fetchall()

                picked_buckets: list[tuple[dict, str, str | None, list[sqlite3.Row]]] = []
                to_format: list[sqlite3.Row] = []
                seen_row_ids: set[int] = set()
                for it, res_sc, mc, yr in reqs:
                    matched_r: list[sqlite3.Row] = []
                    for r in raw_rows:
                        if r["school_name"] != res_sc:
                            continue
                        if mc:
                            if len(mc) <= 4:
                                if not str(r["major_code"]).startswith(mc):
                                    continue
                            elif r["major_code"] != mc:
                                continue
                        if yr is not None and int(r["year"]) != yr:
                            continue
                        matched_r.append(r)
                        if len(matched_r) >= lim:
                            break
                    picked_buckets.append((it, res_sc, mc, matched_r))
                    for r in matched_r:
                        rid = id(r)
                        if rid not in seen_row_ids:
                            seen_row_ids.add(rid)
                            to_format.append(r)

                formatted_list = _format_mvp_rows(con, to_format, checked_at, with_meta=True) if to_format else []
                fmt_by_id = {id(r): d for r, d in zip(to_format, formatted_list)}
                missing_reqs = [(it, res_sc, mc) for it, res_sc, mc, br in picked_buckets if not br]
                plan_fill = _compare_plan2027_fill(con, missing_reqs, checked_at) if missing_reqs else {}

                out_rows: list[dict] = []
                for it, res_sc, mc, bucket_r in picked_buckets:
                    if bucket_r:
                        bucket_dicts = [dict(fmt_by_id[id(r)]) for r in bucket_r]
                        annotate_comparability(bucket_dicts)
                        out_rows.extend(bucket_dicts)
                    elif mc and (res_sc, mc) in plan_fill:
                        pdicts = [dict(x) for x in plan_fill[(res_sc, mc)]]
                        annotate_comparability(pdicts)
                        out_rows.extend(pdicts)
                    elif isinstance(it.get("yuanxian"), (int, float)) or it.get("subjects"):
                        out_rows.append(_sanitize_user_compare_item(it, res_sc, mc))
                return out_rows

            # 无 mv_score_panel 的原库路径：v_score_line_effective + LEFT JOIN 国家线，再补 fact_plan_2027
            cols_school = {r[1] for r in con.execute("PRAGMA table_info(dim_school)")}
            dycl_sel = ", u.is_dycl" if "is_dycl" in cols_school else ""
            sub_u = f"SELECT university_id FROM dim_school WHERE name IN ({ph_s})"
            core_sql = (
                _CORE_SELECT
                .replace("SELECT u.name AS school,", "SELECT u.province, u.province_area, u.school_type, u.is_985, u.is_211" + dycl_sel + ", u.name AS school,")
                .replace(" JOIN (SELECT fs.university_id", " LEFT JOIN (SELECT fs.university_id")
                .replace("{FS_PRED}", f"fs.university_id IN ({sub_u})")
                .replace("{FE_PRED}", f"fe.university_id IN ({sub_u})")
                .replace("{PE_PRED}", f"pe.university_id IN ({sub_u})")
            )
            sql = (
                core_sql
                + f" WHERE u.name IN ({ph_s})"
                + extra.replace("{ALIAS}", "e")
                + " ORDER BY e.year DESC, COALESCE(score_w, -999) DESC, u.name, e.major_code"
            )
            bind_params = resolved_schools * 3 + params
            raw_rows = con.execute(sql, bind_params).fetchall()
            plan_lookup = _plan_subject_lookup(db)

            picked_buckets2: list[tuple[dict, str, str | None, list[sqlite3.Row]]] = []
            for it, res_sc, mc, yr in reqs:
                matched_r = []
                for r in raw_rows:
                    if r["school"] != res_sc:
                        continue
                    if mc:
                        if len(mc) <= 4:
                            if not str(r["major_code"]).startswith(mc):
                                continue
                        elif r["major_code"] != mc:
                            continue
                    if yr is not None and int(r["year"]) != yr:
                        continue
                    matched_r.append(r)
                    if len(matched_r) >= lim:
                        break
                picked_buckets2.append((it, res_sc, mc, matched_r))

            missing_reqs2 = [(it, res_sc, mc) for it, res_sc, mc, br in picked_buckets2 if not br]
            plan_fill2 = _compare_plan2027_fill(con, missing_reqs2, checked_at) if missing_reqs2 else {}
            out_rows = []
            for it, res_sc, mc, bucket_r in picked_buckets2:
                if bucket_r:
                    bdicts = []
                    for r in bucket_r:
                        d = _row_to_dict(r, checked_at, plan_lookup)
                        d["province"] = r["province"]
                        d["province_area"] = r["province_area"]
                        d["school_type"] = r["school_type"]
                        d["tier_tags"] = _tier_tags_of(r)
                        bdicts.append(d)
                    annotate_comparability(bdicts)
                    out_rows.extend(bdicts)
                elif mc and (res_sc, mc) in plan_fill2:
                    pdicts = [dict(x) for x in plan_fill2[(res_sc, mc)]]
                    annotate_comparability(pdicts)
                    out_rows.extend(pdicts)
                elif isinstance(it.get("yuanxian"), (int, float)) or it.get("subjects"):
                    out_rows.append(_sanitize_user_compare_item(it, res_sc, mc))
            return out_rows
        finally:
            _close_ro(con, db)
    except (KeyError, sqlite3.Error, ValueError, OverflowError):
        pass

    out_rows = []
    for it in items[:20]:
        sc = str(it.get("school") or "").strip()
        mc = str(it.get("major_code") or "").strip() or None
        yr = it.get("year")
        if not sc:
            continue
        res = query_faceted_db(
            school=sc,
            major_code=mc,
            year=int(yr) if yr is not None and str(yr).isdigit() else None,
            latest_only=True,
            limit=lim,
            db_path=db_path,
        )
        rs = res.get("rows") or []
        if rs:
            out_rows.extend(rs)
        elif isinstance(it.get("yuanxian"), (int, float)) or it.get("subjects"):
            out_rows.append(_sanitize_user_compare_item(it, sc, mc))
    return out_rows


@register("query_program_tuition")
def query_program_tuition(
    school: str,
    major_code: str | None = None,
    year: int | None = None,
    limit: int = 40,
    db_path: Path | None = None,
) -> dict:
    """学费标准直查（fact_tuition；兼容旧库快照，缺表平滑降级为空）。"""
    out: dict = {"rows": [], "tool": "query_program_tuition", "school": school}
    name = (school or "").strip()
    if not name:
        out["error"] = "school 必填"
        return out
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_tuition'"
            ).fetchone():
                out["note"] = "fact_tuition 表不存在（旧库快照）"
                return out
            full = _resolve_school_flex(con, name)
            if not full:
                out["error"] = f"未知院校: {school}"
                return out
            base_sql = (
                "SELECT u.name AS school, t.year, t.major_code,"
                " d.name AS department_name, t.degree_type, t.study_mode,"
                " t.amount, t.currency, t.unit, t.scope, t.includes,"
                " t.value_status, t.source_url, t.evidence, t.page_ref"
                " FROM fact_tuition t"
                " JOIN dim_school u ON u.university_id = t.university_id"
                " LEFT JOIN dim_department d ON d.department_key = t.department_key"
                " WHERE u.name = ? AND t.value_status IN ('observed','derived')"
            )
            params: list = [full]
            if major_code:
                mc = str(major_code).strip()
                if len(mc) <= 4:
                    base_sql += (" AND (t.major_code LIKE ? ESCAPE '\\'"
                                 " OR t.major_code IS NULL)")
                    params.append(_like_literal(_strip_zero_width(mc)) + "%")
                else:
                    base_sql += " AND (t.major_code = ? OR t.major_code IS NULL)"
                    params.append(mc)
            order_tail = (
                " ORDER BY CASE WHEN t.major_code IS NOT NULL THEN 0 ELSE 1 END,"
                " t.year DESC, t.scope, t.degree_type, t.study_mode LIMIT ?"
            )
            lim = max(1, min(int(limit), 100))
            found = []
            if year is not None:
                found = con.execute(
                    base_sql + " AND t.year = ?" + order_tail,
                    params + [int(year), lim],
                ).fetchall()
            if not found:
                found = con.execute(
                    base_sql + order_tail,
                    params + [lim],
                ).fetchall()
            rows = [dict(r) for r in found]
            for r in rows:      # W4：fact_tuition 无日期列 → 底座批次日
                r["checked_at"] = _snapshot_checked_at(db)
            out["rows"] = rows
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_program_tuition failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


@register("query_program_duration")
def query_program_duration(
    school: str,
    major_code: str | None = None,
    year: int | None = None,
    limit: int = 40,
    db_path: Path | None = None,
) -> dict:
    """学制/年制直查（优先 fact_duration，并补充 fact_plan_2027.duration_years）。"""
    out: dict = {"rows": [], "tool": "query_program_duration", "school": school}
    name = (school or "").strip()
    if not name:
        out["error"] = "school 必填"
        return out
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            full = _resolve_school_flex(con, name)
            if not full:
                out["error"] = f"未知院校: {school}"
                return out
            rows: list[dict] = []
            seen: set[tuple] = set()
            has_fd = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_duration'"
            ).fetchone() is not None
            if has_fd:
                base_fd = (
                    "SELECT u.name AS school, d0.year, d0.major_code,"
                    " dp.name AS department_name, d0.degree_type, d0.study_mode,"
                    " d0.duration_years, d0.duration_text, d0.scope,"
                    " d0.value_status, d0.source_url, d0.evidence, d0.page_ref,"
                    " 'fact_duration' AS source_table"
                    " FROM fact_duration d0"
                    " JOIN dim_school u ON u.university_id = d0.university_id"
                    " LEFT JOIN dim_department dp ON dp.department_key = d0.department_key"
                    " WHERE u.name = ? AND d0.value_status IN ('observed','derived')"
                )
                params: list = [full]
                if major_code:
                    mc = str(major_code).strip()
                    if len(mc) <= 4:
                        base_fd += (" AND (d0.major_code LIKE ? ESCAPE '\\'"
                                    " OR d0.major_code IS NULL)")
                        params.append(_like_literal(_strip_zero_width(mc)) + "%")
                    else:
                        base_fd += " AND (d0.major_code = ? OR d0.major_code IS NULL)"
                        params.append(mc)
                tail_fd = (
                    " ORDER BY CASE WHEN d0.major_code IS NOT NULL THEN 0 ELSE 1 END,"
                    " d0.year DESC, d0.degree_type, d0.study_mode LIMIT ?"
                )
                lim = max(1, min(int(limit), 100))
                fd_rows = []
                if year is not None:
                    fd_rows = con.execute(base_fd + " AND d0.year = ?" + tail_fd, params + [int(year), lim]).fetchall()
                if not fd_rows:
                    fd_rows = con.execute(base_fd + tail_fd, params + [lim]).fetchall()
                for r in fd_rows:
                    d = dict(r)
                    k = (d.get("major_code"), d.get("degree_type"), d.get("study_mode"), d.get("duration_years"))
                    if k not in seen:
                        seen.add(k)
                        rows.append(d)

            has_fp = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_plan_2027'"
            ).fetchone() is not None
            if has_fp and len(rows) < limit:
                fp_cols = {r[1] for r in con.execute("PRAGMA table_info(fact_plan_2027)").fetchall()}
                sm_expr = "fp.study_mode" if "study_mode" in fp_cols else "'未列'"
                dt_expr = "fp.duration_text" if "duration_text" in fp_cols else "NULL"
                fa_expr = "fp.fetched_at" if "fetched_at" in fp_cols else "NULL"
                sql2 = (
                    f"SELECT u.name AS school, 2027 AS year, fp.major_code,"
                    f" fp.department_name, '未列' AS degree_type,"
                    f" COALESCE({sm_expr}, '未列') AS study_mode,"
                    f" fp.duration_years, {dt_expr} AS duration_text,"
                    f" 'major' AS scope, fp.value_status, fp.source_url,"
                    f" {fa_expr} AS fetched_at,"
                    f" COALESCE({dt_expr}, '2027招生计划学制') AS evidence,"
                    f" '2027招生计划' AS page_ref, 'fact_plan_2027' AS source_table"
                    f" FROM fact_plan_2027 fp"
                    f" JOIN dim_school u ON u.university_id = fp.university_id"
                    f" WHERE u.name = ? AND fp.duration_years IS NOT NULL"
                )
                p2: list = [full]
                if major_code:
                    mc = str(major_code).strip()
                    if len(mc) <= 4:
                        sql2 += " AND fp.major_code LIKE ? ESCAPE '\\'"
                        p2.append(_like_literal(_strip_zero_width(mc)) + "%")
                    else:
                        sql2 += " AND fp.major_code = ?"
                        p2.append(mc)
                sql2 += " ORDER BY fp.major_code LIMIT ?"
                p2.append(max(1, min(int(limit), 100)))
                for r in con.execute(sql2, p2).fetchall():
                    d = dict(r)
                    k = (d.get("major_code"), d.get("degree_type"), d.get("study_mode"), d.get("duration_years"))
                    if k not in seen:
                        seen.add(k)
                        rows.append(d)
            # W4 分层：fact_plan_2027 来源行用真实 fetched_at；其余批次日
            snap = _snapshot_checked_at(db)
            for r in rows:
                r["checked_at"] = (str(r.get("fetched_at"))[:10]
                                   if r.get("fetched_at") else snap)
            out["rows"] = rows[:limit]
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_program_duration failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


@register("query_entity_lineage")
def query_entity_lineage(
    school: str | None = None,
    major_code: str | None = None,
    limit: int = 40,
    db_path: Path | None = None,
) -> dict:
    """R2-C.1 轻量沿革多跳只读直查（fact_entity_lineage，缺表平滑降级空）。"""
    out: dict = {"rows": [], "available": False, "tool": "query_entity_lineage"}
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            has_tbl = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_entity_lineage'"
            ).fetchone() is not None
            if not has_tbl:
                return out
            out["available"] = True
            where: list[str] = []
            params: list = []
            if school and str(school).strip():
                full = _resolve_school_flex(con, str(school).strip())
                if not full:
                    out["error"] = f"未知院校: {school}"
                    return out
                where.append("school_name = ?")
                params.append(full)
            if major_code and str(major_code).strip():
                mc = _like_literal(_strip_zero_width(str(major_code).strip()))
                where.append("(src_code LIKE ? ESCAPE '\\' OR dst_code LIKE ? ESCAPE '\\')")
                params.extend([mc + "%", mc + "%"])
            w_sql = (" WHERE " + " AND ".join(where)) if where else ""
            sql = (
                "SELECT lineage_id, university_id, school_name AS school, relation_type,"
                " src_entity, src_code, dst_entity, dst_code, effective_year,"
                " direction_note, evidence_url, confidence"
                " FROM fact_entity_lineage" + w_sql +
                " ORDER BY effective_year DESC, school_name LIMIT ?"
            )
            params.append(max(1, min(int(limit), 150)))
            out["rows"] = [dict(r) for r in con.execute(sql, params).fetchall()]
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_entity_lineage failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


@register("query_eligibility_rules")
def query_eligibility_rules(
    school: str | None = None,
    major_code: str | None = None,
    year: int | None = None,
    equivalent_ok: bool | None = None,
    cross_major_ok: bool | None = None,
    limit: int = 60,
    db_path: Path | None = None,
) -> dict:
    """R2-C.2 报考资格限制直查（fact_eligibility_rule，缺表平滑降级 available=False）。"""
    out: dict = {"rows": [], "available": False, "tool": "query_eligibility_rules"}
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            has_tbl = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_eligibility_rule'"
            ).fetchone() is not None
            if not has_tbl:
                return out
            out["available"] = True
            where: list[str] = []
            params: list = []
            if school and str(school).strip():
                full = _resolve_school_flex(con, str(school).strip())
                if not full:
                    out["error"] = f"未知院校: {school}"
                    return out
                where.append("school_name = ?")
                params.append(full)
            if major_code and str(major_code).strip():
                mc = _like_literal(_strip_zero_width(str(major_code).strip()))
                where.append("(major_code = '*' OR major_code LIKE ? ESCAPE '\\')")
                params.append(mc + "%")
            if year is not None:
                where.append("year = ?")
                params.append(int(year))
            if equivalent_ok is True:
                where.append("(allows_equivalent = 1 OR allows_equivalent IS NULL)")
            elif equivalent_ok is False:
                where.append("allows_equivalent = 0")
            if cross_major_ok is True:
                where.append("(allows_cross_major = 1 OR allows_cross_major IS NULL)")
            elif cross_major_ok is False:
                where.append("allows_cross_major = 0")
            w_sql = (" WHERE " + " AND ".join(where)) if where else ""
            sql = (
                "SELECT rule_id, university_id, school_name AS school, year, major_code,"
                " study_mode, allows_equivalent, allows_cross_major, english_req,"
                " degree_req, rule_summary, evidence_url"
                " FROM fact_eligibility_rule" + w_sql +
                " ORDER BY year DESC, school_name, major_code LIMIT ?"
            )
            params.append(max(1, min(int(limit), 150)))
            out["rows"] = [dict(r) for r in con.execute(sql, params).fetchall()]
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_eligibility_rules failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


def query_adjust_radar(
    school: str | None = None,
    major_code: str | None = None,
    subject_scheme: str | None = None,
    limit: int = 60,
    db_path: Path | None = None,
) -> dict:
    """R2-F.5 调剂风向与一志愿保护只读聚合（缺列诚实标 unknown，绝不猜测）。"""
    out: dict = {"rows": [], "available": False, "tool": "query_adjust_radar",
                 "subject_scheme": subject_scheme}
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            has_au = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_admission_unit'"
            ).fetchone() is not None
            if not has_au:
                return out
            au_cols = {str(r[1]) for r in con.execute("PRAGMA table_info(fact_admission_unit)").fetchall()}
            has_scheme = "subject_scheme" in au_cols
            scheme_filter = (subject_scheme or "").strip()
            out["subject_scheme_supported"] = bool(has_scheme)
            if scheme_filter and not has_scheme:
                # F4：旧表无分制列时，不能用 major_code LIKE 冒充分制过滤。
                out.update({
                    "available": True,
                    "observation_status": "unknown_subject_scheme",
                    "note": ("fact_admission_unit 无 subject_scheme 列，"
                             "无法按分制过滤；已返回空集并标未知，"
                             "请去掉该条件或补充分制来源。"),
                })
                return out
            has_fc = "n_first_choice" in au_cols
            has_tr = "n_transfer" in au_cols
            has_nadm = "n_admitted" in au_cols
            has_lin = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_entity_lineage'"
            ).fetchone() is not None

            where = ["1=1"]
            params: list = []
            if school and str(school).strip():
                full = _resolve_school_flex(con, str(school).strip())
                if not full:
                    out["error"] = f"未知院校: {school}"
                    return out
                where.append("s.name = ?")
                params.append(full)
            if major_code and str(major_code).strip():
                mc = _like_literal(_strip_zero_width(str(major_code).strip()))
                where.append("a.major_code LIKE ? ESCAPE '\\'")
                params.append(mc + "%")
            if scheme_filter and has_scheme:
                where.append("a.subject_scheme = ?")
                params.append(scheme_filter)

            fc_sel = "a.n_first_choice" if has_fc else "NULL AS n_first_choice"
            tr_sel = "a.n_transfer" if has_tr else "NULL AS n_transfer"
            nad_sel = "a.n_admitted" if has_nadm else "NULL AS n_admitted"
            scheme_sel = "a.subject_scheme" if has_scheme else "NULL AS subject_scheme"
            sql = (
                f"SELECT s.name AS school, a.university_id, a.year, a.major_code,"
                f" {nad_sel}, {fc_sel}, {tr_sel}, {scheme_sel}"
                " FROM fact_admission_unit a"
                " JOIN dim_school s ON s.university_id = a.university_id"
                f" WHERE {' AND '.join(where)}"
                " ORDER BY a.year DESC, a.major_code LIMIT ?"
            )
            params.append(max(1, min(int(limit), 150)))
            rows = [dict(r) for r in con.execute(sql, params).fetchall()]

            prot_map: dict[str, list[dict]] = {}
            if has_lin:
                lrows = con.execute(
                    "SELECT school_name, relation_type, direction_note, evidence_url"
                    " FROM fact_entity_lineage"
                    " WHERE relation_type IN ('first_choice_protect','internal_transfer_pool')"
                ).fetchall()
                for lr in lrows:
                    prot_map.setdefault(str(lr[0]), []).append(dict(lr))

            def _int_or_none(v):
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return None

            enriched: list[dict] = []
            for r in rows:
                fc = _int_or_none(r.get("n_first_choice"))
                tr = _int_or_none(r.get("n_transfer"))
                nad = _int_or_none(r.get("n_admitted"))
                denom = None
                if fc is not None:
                    denom = fc + (tr or 0)
                elif nad is not None:
                    denom = nad
                ratio = None
                if tr is not None and denom is not None and denom > 0:
                    ratio = round(tr / denom, 4)
                    obs_status = "observed"
                elif tr == 0:
                    # 0 转出但分母为 0/缺失：只能标无分母，不能据此断言“保护一志愿”。
                    obs_status = "no_denominator"
                elif tr is None:
                    obs_status = "missing_transfer_count"
                else:
                    obs_status = "missing_denominator"
                r["observed_transfer_ratio"] = ratio
                r["observation_status"] = obs_status

                lin_hits = prot_map.get(str(r["school"])) or []
                policy_status = "no_policy_evidence"
                if any(x["relation_type"] == "first_choice_protect" for x in lin_hits):
                    policy_status = "first_choice_protect"
                elif any(x["relation_type"] == "internal_transfer_pool" for x in lin_hits):
                    policy_status = "internal_transfer_pool"
                r["policy_status"] = policy_status
                if lin_hits:
                    r["lineage_protect_notes"] = lin_hits[:2]

                # 兼容旧字段：明确标注结论来源，避免把“观测 0 转出”冒充政策保护。
                if policy_status == "first_choice_protect":
                    r["protect_status"] = "first_choice_strict"
                    r["protect_status_basis"] = "policy"
                elif obs_status == "observed":
                    if ratio == 0:
                        r["protect_status"] = "observed_no_transfer"
                    elif ratio >= 0.2:
                        r["protect_status"] = "transfer_friendly"
                    else:
                        r["protect_status"] = "mixed"
                    r["protect_status_basis"] = "observation"
                else:
                    r["protect_status"] = "unknown"
                    r["protect_status_basis"] = "none"
                enriched.append(r)

            out["available"] = bool(has_fc or has_tr or has_lin)
            out["rows"] = enriched
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_adjust_radar failed: %r", e)
        out["error"] = f"db error: {e}"
    return out
