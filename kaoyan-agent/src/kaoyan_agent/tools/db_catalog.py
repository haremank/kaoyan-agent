# -*- coding: utf-8 -*-
"""tools/db_catalog: 院校/专业静态目录、分数线主查询、补全检索与分面枚举。"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from pathlib import Path

from .base import register
from . import panel_index
from .db_conn import (
    _CAPS_LOCK,
    _META_CACHE_LOCK,
    _MVP_LATEST_LOCK,
    _STATS_LOCK,
    _attach_site_evidence,
    _catalog_caps,
    _catalog_db,
    _close_ro,
    _connect_ro,
    _db_fp,
    _format_mvp_rows,
    _mvp_latest_col,
    _plan_subject_lookup,
    _row_to_dict,
    _snapshot_checked_at,
    _split_evidence,
    build_core_query,
)
from .. import lineage as _lineage
from ..comparability import annotate_comparability
from ..config import catalog_uri
from ..regions import (
    PROVINCES as _PROVINCES,
    REGION_PROVINCES as _REGION_PROVINCES,
    SCHOOL_TYPES as _SCHOOL_TYPES,
    STUDY_MODES as _STUDY_MODES,
    TIER_COLS as _TIER_COLS,
    parse_multi_values as _parse_multi_values,
)

_log = logging.getLogger("kaoyan.db")

# R64b（P1/P4）：底座动态查询——静态表（地域白名单/年份话术）换数据源的结构性放宽。

_PROV_CACHE: dict[str, list[str]] = {}
_PROV_CACHE_STAMP: float | None = None
_YEARS_CACHE: tuple[int, int] | None = None
_YEARS_CACHE_STAMP: float | None = None
_DISC_CACHE: set[str] | None = None
_DISC_CACHE_STAMP: float | None = None


_CHANGE_CACHE: dict = {}
_CHANGE_STAMP = None


def subject_change_meta(school: str, major_code: str,
                        to_year: int | None = None) -> dict:
    """core 权威改考断点 → 引擎 emeta 形状（{"change_year", "breaks"}）。

    终审 P0：engine_meta.json 的键是「校简称+专业码」，core 视图的 raw_key 是
    纯专业码——原样查恒空 → 事件年断点全灭。本函数从 fact_subject_change
    （observed，产线权威）取断点按 to_year 映射；只认「改考408/真改考」
    （「混合/重编号」口径漂移不算事件年，沿用引擎既有判据）。mtime 失效缓存。
    """
    global _CHANGE_STAMP
    s, m = (school or "").strip(), (major_code or "").strip()
    if not s or not m:
        return {}
    try:
        cat_db = _catalog_db()
        mtime = cat_db.stat().st_mtime
    except OSError:
        return {}
    key = (s, m, to_year)
    with _META_CACHE_LOCK:
        if _CHANGE_STAMP != mtime:
            _CHANGE_CACHE.clear()
            _CHANGE_STAMP = mtime
        if key in _CHANGE_CACHE:
            return _CHANGE_CACHE[key]
    out: dict = {}
    try:
        con = sqlite3.connect(catalog_uri(cat_db), uri=True)
        try:
            rows = con.execute(
                "SELECT c.to_year, c.change_type FROM fact_subject_change c"
                " JOIN dim_school s ON s.university_id = c.university_id"
                " WHERE s.name = ? AND c.major_code = ?"
                " AND c.change_type IN ('\u6539\u8003408', '\u771f\u6539\u8003')"
                " ORDER BY c.to_year DESC", (s, m)).fetchall()
        finally:
            con.close()
        if to_year is not None:
            rows = [r for r in rows if int(r[0] or 0) == int(to_year)]
        if rows:
            out = {"change_year": int(rows[0][0]),
                   # 键与 engine._detect_change_event（\u5e74\u4efd/\u5230）对齐
                   "breaks": [{"\u5e74\u4efd": int(r[0]), "\u4ece": "",
                               "\u5230": str(r[1])} for r in rows]}
    except (sqlite3.Error, TypeError, ValueError):
        return {}
    # OPT-20261123-01B：进程级缓存封顶。键含查询派生的校名/专业码，仅靠
    # mtime 失效在长进程里仍会缓慢增长；超限整清（重建为单行 SQL）。
    with _META_CACHE_LOCK:
        if _CHANGE_STAMP != mtime:
            _CHANGE_CACHE.clear()
            _CHANGE_STAMP = mtime
        if len(_CHANGE_CACHE) >= 4096:
            _CHANGE_CACHE.clear()
        _CHANGE_CACHE[key] = out
    return out


def schools_by_province(province: str) -> list[str]:
    """dim_school.province 动态地域院校（R40c 静态 75 校白名单的数据源升级）。

    R65b：只列**有统招名额**的校（JOIN v_enrollment_effective）——收录 ≠ 有
    招生数据（实测上海 66 所收录中 3 所纯空壳：健康医学院/中科院营养所等，
    既无名额也无线）。按底座 mtime 失效的进程缓存；查询失败返回空（调用方
    回退静态表），绝不抛错。"""
    global _PROV_CACHE_STAMP
    p = (province or "").strip()
    if not p:
        return []
    try:
        cat_db = _catalog_db()
        mtime = cat_db.stat().st_mtime
    except OSError:
        return []
    with _META_CACHE_LOCK:
        if _PROV_CACHE_STAMP != mtime:
            _PROV_CACHE.clear()
            _PROV_CACHE_STAMP = mtime
        if p in _PROV_CACHE:
            return _PROV_CACHE[p]
    names: list[str] = []
    try:
        con = sqlite3.connect(catalog_uri(cat_db), uri=True)
        try:
            if "mv_school_stats" in _catalog_caps(con, cat_db):
                rows = con.execute(
                    "SELECT name FROM mv_school_stats"
                    " WHERE province = ? AND has_enrollment = 1 AND name IS NOT NULL"
                    " ORDER BY name",
                    (p,),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT DISTINCT s.name FROM dim_school s"
                    " JOIN v_enrollment_effective e ON e.university_id = s.university_id"
                    " WHERE s.province = ? AND s.name IS NOT NULL"
                    " ORDER BY s.name", (p,)).fetchall()
        finally:
            con.close()
        names = [r[0] for r in rows]
    except sqlite3.Error as e:
        _log.warning("schools_by_province failed: %r", e)
        return []
    with _META_CACHE_LOCK:
        if _PROV_CACHE_STAMP != mtime:
            _PROV_CACHE.clear()
            _PROV_CACHE_STAMP = mtime
        _PROV_CACHE[p] = names
    return names


def supported_years() -> tuple[int, int]:
    """库内实际年份范围（fact_score_line min/max，R64b 话术精度用）。

    查询失败回退保守区间 (2018, 2026)。"""
    global _YEARS_CACHE, _YEARS_CACHE_STAMP
    cat_db = _catalog_db()
    with _META_CACHE_LOCK:
        if _YEARS_CACHE and _YEARS_CACHE_STAMP is not None:
            try:
                if _YEARS_CACHE_STAMP == cat_db.stat().st_mtime:
                    return _YEARS_CACHE
            except OSError:
                pass
    lo, hi = 2018, 2026
    try:
        con = sqlite3.connect(catalog_uri(cat_db), uri=True)
        try:
            row = con.execute(
                "SELECT min(year), max(year) FROM fact_score_line").fetchone()
        finally:
            con.close()
        if row and row[0] and row[1]:
            lo, hi = int(row[0]), int(row[1])
    except sqlite3.Error as e:
        _log.warning("supported_years failed: %r", e)
    try:
        stamp: float | None = cat_db.stat().st_mtime
    except OSError:
        stamp = None
    with _META_CACHE_LOCK:
        _YEARS_CACHE, _YEARS_CACHE_STAMP = (lo, hi), stamp
        return _YEARS_CACHE


def is_discipline_code(code: str) -> bool:
    """4 位学科码白名单校验（PERF-DISC4 审核 C1）。"""
    global _DISC_CACHE, _DISC_CACHE_STAMP
    c = (code or "").strip()
    if len(c) != 4 or not c.isdigit():
        return False
    cat_db = _catalog_db()

    with _META_CACHE_LOCK:
        if _DISC_CACHE is not None and _DISC_CACHE_STAMP is not None:
            try:
                if _DISC_CACHE_STAMP == cat_db.stat().st_mtime:
                    return c in _DISC_CACHE
            except OSError:
                pass
    codes: set[str] = set()
    try:
        con = sqlite3.connect(catalog_uri(cat_db), uri=True)
        try:
            codes = {str(r[0]) for r in con.execute(
                "SELECT DISTINCT code FROM dim_major WHERE length(code)=4")}
        finally:
            con.close()
    except sqlite3.Error as e:
        _log.warning("is_discipline_code failed: %r", e)
        return False
    try:
        stamp: float | None = cat_db.stat().st_mtime
    except OSError:
        stamp = None
    with _META_CACHE_LOCK:
        _DISC_CACHE, _DISC_CACHE_STAMP = codes, stamp
    return c in codes



@register("query_school_db")
def query_school_db(
    school: str,
    major_code: str | None = None,
    year: int | None = None,
    owner_id: str | None = None,
    db_path: Path | None = None,
    major_codes: list[str] | None = None,
    major_prefixes: list[str] | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
) -> dict:
    db = Path(db_path) if db_path is not None else _catalog_db()
    out = {"rows": [], "tool": "query_school_db", "owner_id": owner_id}
    if not school:
        out["error"] = "school 必填（空校名拒绝查询）"
        return out
    try:
        con = _connect_ro(db)
        try:
            caps = _catalog_caps(con, db)
            checked_at = _snapshot_checked_at(db)
            if "mv_score_panel" in caps:
                where = ["e.has_nref = 1", "e.school_name = ?"]
                params: list = [school]
                if major_code is not None:
                    where.append("e.major_code = ?")
                    params.append(major_code)
                elif major_codes:
                    codes = [str(c) for c in major_codes if c][:80]
                    if codes:
                        where.append("e.major_code IN (" + ",".join("?" * len(codes)) + ")")
                        params.extend(codes)
                if major_prefixes:
                    pfx = [str(p) for p in major_prefixes if p][:80]
                    if pfx:
                        where.append("(" + " OR ".join("e.major_code LIKE ?" for _ in pfx) + ")")
                        params.extend([f"{p}%" for p in pfx])
                if year is not None:
                    y = int(year)
                    if not 1990 <= y <= 2100:
                        raise ValueError(f"year 超出合理范围: {year}")
                    where.append("e.year = ?")
                    params.append(y)
                else:
                    bounds = []
                    if year_from is not None:
                        yf = int(year_from)
                        if not 1990 <= yf <= 2100:
                            raise ValueError(f"year_from 超出合理范围: {year_from}")
                        bounds.append(yf)
                        where.append("e.year >= ?")
                        params.append(yf)
                    if year_to is not None:
                        yt = int(year_to)
                        if not 1990 <= yt <= 2100:
                            raise ValueError(f"year_to 超出合理范围: {year_to}")
                        bounds.append(yt)
                        where.append("e.year <= ?")
                        params.append(yt)
                    if len(bounds) == 2 and bounds[0] > bounds[1]:
                        raise ValueError(f"年份区间非法: {year_from} > {year_to}")
                sql = (
                    "SELECT e.university_id, e.school_name, e.major_code, e.year,"
                    " e.major_name, e.score_raw, e.score_w, e.natline, e.caliber,"
                    " e.subject_scheme, e.n_ambiguous, e.n_raw_rows,"
                    " e.dept_line_min, e.dept_line_max, e.n_dept_lines,"
                    " e.is_site, e.quota, e.plan_subject_codes"
                    " FROM mv_score_panel e WHERE "
                    + " AND ".join(where)
                    + " ORDER BY e.year"
                )
                rows = con.execute(sql, params).fetchall()
                out["rows"] = _format_mvp_rows(con, rows, checked_at, with_meta=False)
            else:
                # OPT-20261123-01C：伴随库新鲜时把按年全量聚合降为索引点查；
                # 缺失/过期/ATTACH 失败一律回退原视图（结果不变，只是慢）。
                try:
                    panel = panel_index.panel_ready(db)
                    if panel is not None and not panel_index.attach(con, panel):
                        panel = None
                except Exception as e:      # 增强非依赖：任何异常都不影响查询
                    _log.warning("panel unavailable, fallback view: %r", e)
                    panel = None
                sql, params = build_core_query(
                    school, major_code, year, owner_id,
                    major_codes=major_codes, major_prefixes=major_prefixes,
                    year_from=year_from, year_to=year_to,
                    panel=panel is not None)
                rows = con.execute(sql, params).fetchall()
                plan_lookup = _plan_subject_lookup(db)
                out["rows"] = [_row_to_dict(r, checked_at, plan_lookup)
                               for r in rows]
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_school_db failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


@register("query_plan_2027")
def query_plan_2027(
    school: str,
    major_code: str | None = None,
    limit: int = 80,
    db_path: Path | None = None,
) -> dict:
    """2027 招生计划直查（SEARCH-PLAN-P0：盘活 fact_plan_2027 105,682 行存量）。

    返回 `{rows:[{major_code,major_name,department_name,plan_count,plan_text,
    total_plan_count,exempt_count,exam_subject_codes,duration_years,plan_scope,
    source_url,value_status}]}`；校名走 dim_school 全名/简称解析，rows 按
    major_code 排序。供 2027（未来年份，主库无行）问题时本地直答。"""
    out: dict = {"rows": [], "tool": "query_plan_2027", "school": school}
    name = (school or "").strip()
    if not name:
        out["error"] = "school 必填"
        return out
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            hit = con.execute(
                "SELECT university_id FROM dim_school"
                " WHERE name=? OR short_name=? LIMIT 1",
                (name, name)).fetchone()
            if not hit:
                out["error"] = f"未知院校: {school}"
                return out
            sql = ("SELECT major_code, major_name, department_name,"
                   " plan_count, plan_text, total_plan_count, exempt_count,"
                   " exam_subject_codes, duration_years, plan_scope,"
                   " source_url, value_status, plan_excludes_exempt, fetched_at,"
                   " direction_code, direction_name, study_mode"
                   " FROM fact_plan_2027 WHERE university_id=?")
            params: list = [hit[0]]
            if major_code:
                sql += " AND major_code=?"
                params.append(str(major_code))
            sql += " ORDER BY major_code LIMIT ?"
            params.append(max(1, min(int(limit), 200)))
            rows = [dict(r) for r in con.execute(sql, params).fetchall()]
            for r in rows:      # W4：行级真实核验日期（fetched_at 有列即用）
                r["checked_at"] = (str(r["fetched_at"])[:10]
                                   if r.get("fetched_at") else None)
            out["rows"] = rows
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_plan_2027 failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


@register("query_retest_unit")
def query_retest_unit(
    school: str,
    major_code: str | None = None,
    year: int | None = None,
    limit: int = 80,
    db_path: Path | None = None,
) -> dict:
    """复试单元直查（SEARCH-PLAN-P0：盘活 fact_retest_unit 存量）。

    返回 `{rows:[{year,major_code,department_key,n_retest,retest_avg,
    retest_median,retest_min,retest_max,value_status}]}`，按 major_code 排序。"""
    out: dict = {"rows": [], "tool": "query_retest_unit", "school": school}
    name = (school or "").strip()
    if not name:
        out["error"] = "school 必填"
        return out
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            hit = con.execute(
                "SELECT university_id FROM dim_school"
                " WHERE name=? OR short_name=? LIMIT 1",
                (name, name)).fetchone()
            if not hit:
                out["error"] = f"未知院校: {school}"
                return out
            sql = ("SELECT year, major_code, department_key, n_retest,"
                   " retest_avg, retest_median, retest_min, retest_max,"
                   " value_status"
                   " FROM fact_retest_unit WHERE university_id=?")
            params: list = [hit[0]]
            if major_code:
                sql += " AND major_code=?"
                params.append(str(major_code))
            if year:
                sql += " AND year=?"
                params.append(int(year))
            sql += " ORDER BY major_code LIMIT ?"
            params.append(max(1, min(int(limit), 200)))
            out["rows"] = [dict(r) for r in con.execute(sql, params).fetchall()]
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_retest_unit failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


_ZW_CHARS = "\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff\u180e\u00ad"


def _strip_zero_width(s):
    """A-02：剥零宽/双向格式字符（精确白名单；禁 isprintable 通用过滤，agy F8）。"""
    if not s:
        return s
    import re as _re
    return _re.sub("[" + _ZW_CHARS + "]", "", str(s))


def _like_literal(t: str) -> str:
    """A-01：LIKE 用户文本字面转义（与 fts._like_escape 同语义；防循环依赖就地实现）。"""
    return (str(t).replace("\\", "\\\\").replace("%", "\\%")
            .replace("_", "\\_"))


def _resolve_school_flex(con: sqlite3.Connection, name: str) -> str | None:
    hit = con.execute(
        "SELECT name FROM dim_school WHERE name=? OR short_name=? LIMIT 1",
        (name, name),
    ).fetchone()
    if hit:
        return str(hit[0])
    rows = con.execute(
        "SELECT DISTINCT name FROM dim_school WHERE name LIKE ? ESCAPE '\\' LIMIT 2",
        (_like_literal(_strip_zero_width(name)) + "%",),
    ).fetchall()
    return str(rows[0][0]) if len(rows) == 1 else None


def sanitize_admission_difficulty_row(row: dict) -> dict:
    """确定性脏值护栏：剔除疑似 ETL 串列/越界的复录比与均分字段（宁缺毋滥）。"""
    out = dict(row)
    sch = out.get("school") or out.get("university_name") or ""
    mc = out.get("major_code") or ""
    yr = out.get("year") or ""
    rline = out.get("retest_line")
    n_ret = out.get("n_retest")
    if isinstance(n_ret, (int, float)) and isinstance(rline, (int, float)):
        if float(n_ret) == float(rline) and float(n_ret) >= 200:
            _log.warning("dirty mv_admission_difficulty n_retest==retest_line=%s (%s %s %s), nulled",
                         n_ret, sch, mc, yr)
            out["n_retest"] = None
    ratio = out.get("retest_ratio")
    if isinstance(ratio, (int, float)) and (float(ratio) <= 0 or float(ratio) > 20):
        _log.warning("dirty mv_admission_difficulty retest_ratio=%s (%s %s %s), nulled",
                     ratio, sch, mc, yr)
        out["retest_ratio"] = None
    aavg = out.get("admitted_avg")
    if isinstance(aavg, (int, float)) and isinstance(rline, (int, float)):
        if float(aavg) < float(rline) - 5:
            _log.warning("dirty mv_admission_difficulty admitted_avg=%s < retest_line=%s (%s %s %s), nulled",
                         aavg, rline, sch, mc, yr)
            out["admitted_avg"] = None
    return out


def query_comparison_meta(
    schools: list[str],
    rows: list[dict],
    db_path: Path | None = None,
) -> dict:
    """单次批量只读查询：自主划线标记 + mv_score_panel 来源可信度（零 N+1 / 统一连接池）。"""
    out: dict = {"self_line_schools": [], "non_official_hits": []}
    uniq_schools = sorted({str(s).strip() for s in schools if str(s or "").strip()})
    if not uniq_schools:
        return out
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            ph = ",".join("?" for _ in uniq_schools)
            out["self_line_schools"] = [
                str(r[0]) for r in con.execute(
                    f"SELECT name FROM dim_school WHERE is_self_line=1 AND name IN ({ph})",
                    uniq_schools,
                ).fetchall()
            ]
            keys: list[tuple[str, str, int]] = []
            seen_k: set[tuple[str, str, int]] = set()
            for r in rows[:24]:
                cs, cm, cy = r.get("school"), r.get("major_code"), r.get("year")
                if not (cs and cm and cy):
                    continue
                try:
                    k = (str(cs), str(cm), int(cy))
                except (TypeError, ValueError):
                    continue
                if k not in seen_k:
                    seen_k.add(k)
                    keys.append(k)
            if keys:
                pair_ph = ",".join("(?,?,?)" for _ in keys)
                flat_params: list = []
                for k in keys:
                    flat_params.extend(k)
                qrows = con.execute(
                    "SELECT school_name, major_code, year,"
                    " MIN(COALESCE(official_backed, 0)) AS min_official,"
                    " GROUP_CONCAT(DISTINCT COALESCE(source_class, '')) AS src_classes"
                    " FROM mv_score_panel"
                    f" WHERE (school_name, major_code, year) IN ({pair_ph})"
                    " GROUP BY school_name, major_code, year",
                    flat_params,
                ).fetchall()
                hits: list[str] = []
                for qr in qrows:
                    src_s = str(qr[4] or "")
                    if int(qr[3] or 0) == 0 or "third_party" in src_s:
                        hits.append(f"{qr[0]} {qr[1]}（{qr[2]}）")
                out["non_official_hits"] = hits
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_comparison_meta failed: %r", e)
    return out


@register("query_admission_difficulty")
def query_admission_difficulty(
    school: str,
    major_code: str | None = None,
    year: int | None = None,
    limit: int = 80,
    db_path: Path | None = None,
) -> dict:
    """复录比/复试均分/录取均分与难度预警直查（优先 mv_admission_difficulty，回退视图）。"""
    out: dict = {"rows": [], "tool": "query_admission_difficulty", "school": school}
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
            caps = _catalog_caps(con, db)
            src = "mv_admission_difficulty" if "mv_admission_difficulty" in caps else "v_admission_difficulty"
            sql = (
                "SELECT university_name AS school, year, major_code, major_name,"
                " department_name, retest_line, school_line_ref, line_grain_ref,"
                " n_retest, retest_avg, retest_min, n_admitted, admitted_avg,"
                " admitted_min, admitted_max, retest_ratio, avg_over_line,"
                f" line_trust, value_status FROM {src} WHERE university_name = ?"
            )
            params: list = [full]
            if major_code:
                mc = str(major_code).strip()
                if len(mc) <= 4:
                    sql += " AND major_code LIKE ? ESCAPE '\\'"
                    params.append(_like_literal(_strip_zero_width(mc)) + "%")
                else:
                    sql += " AND major_code = ?"
                    params.append(mc)
            if year is not None:
                sql += " AND year = ?"
                params.append(int(year))
            sql += " ORDER BY year DESC, major_code LIMIT ?"
            params.append(max(1, min(int(limit), 200)))
            rows = [sanitize_admission_difficulty_row(dict(r)) for r in con.execute(sql, params).fetchall()]
            for r in rows:      # W4：mv/v 无日期列 → 底座批次日（分层语义）
                r["checked_at"] = _snapshot_checked_at(db)
            out["rows"] = rows
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_admission_difficulty failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


@register("query_subject_changes")
def query_subject_changes(
    school: str | None = None,
    major_code: str | None = None,
    to_year: int | None = None,
    change_type: str | None = None,
    limit: int = 80,
    db_path: Path | None = None,
) -> dict:
    """历年改考/回退自命题变迁查询（fact_subject_change 1,438+ 行，无需校名可全库按类型/年份检索）。"""
    out: dict = {"rows": [], "tool": "query_subject_changes"}
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            where: list[str] = []
            params: list = []
            if school and str(school).strip():
                full = _resolve_school_flex(con, str(school).strip())
                if not full:
                    out["error"] = f"未知院校: {school}"
                    return out
                where.append("s.name = ?")
                params.append(full)
            if major_code:
                mc = str(major_code).strip()
                if len(mc) <= 4:
                    where.append("c.major_code LIKE ? ESCAPE '\\'")
                    params.append(_like_literal(_strip_zero_width(mc)) + "%")
                else:
                    where.append("c.major_code = ?")
                    params.append(mc)
            if to_year is not None:
                where.append("c.to_year = ?")
                params.append(int(to_year))
            if change_type:
                where.append("c.change_type = ?")
                params.append(str(change_type).strip())
            w_sql = (" WHERE " + " AND ".join(where)) if where else ""
            cols = {r[1] for r in con.execute("PRAGMA table_info(fact_subject_change)")}
            optional = ("department_key", "announced_at", "is_retrospective")
            extras = "".join(f", c.{k}" if k in cols else f", NULL AS {k}" for k in optional)
            sql = (
                "SELECT DISTINCT s.name AS school, c.major_code, c.major_name, c.from_year, c.to_year,"
                " c.change_type, c.change_scope, c.subtype, c.from_signature, c.to_signature,"
                " c.value_status, c.evidence" + extras +
                " FROM fact_subject_change c"
                " JOIN dim_school s ON s.university_id = c.university_id"
                + w_sql
                + " ORDER BY c.to_year DESC, s.name, c.major_code LIMIT ?"
            )
            params.append(max(1, min(int(limit), 200)))
            out["rows"] = [dict(r) for r in con.execute(sql, params).fetchall()]
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("query_subject_changes failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


@register("catalog_search")
def catalog_search(
    school: str,
    keyword: str | list[str] | None = None,
    limit: int = 50,
    db_path: Path | None = None,
) -> dict:
    """全量专业目录检索：回答「某校有哪些专业」，走 v_enrollment_effective。

    返回 `{rows:[{school,major_code,major_name,degree_type,study_mode}]}`；
    校名先精确后包含匹配；keyword 可传字符串或词列表（OR LIKE）。
    """
    out = {"rows": [], "tool": "catalog_search", "school": school,
           "keyword": keyword}
    name = (school or "").strip()
    if not name:
        out["error"] = "school 必填"
        return out
    if isinstance(keyword, str):
        terms = [keyword]
    else:
        terms = [str(x) for x in (keyword or []) if str(x).strip()]
    terms = [t.strip() for t in terms if t.strip()][:8]
    n = max(1, min(int(limit), 200))
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        con = _connect_ro(db)
        try:
            use_mcm = "mv_catalog_majors" in _catalog_caps(con, db)
            # 简称（华科/上交）先从 dim_school 解析成全名；目录校名只存全名。
            hit = con.execute(
                "SELECT name FROM dim_school"
                " WHERE name=? OR short_name=? LIMIT 1",
                (name, name)).fetchone()
            if hit:
                name = hit[0]
            where = []
            params: list = []
            if terms:
                where.append("(" + " OR ".join(
                    ["major_name LIKE ? ESCAPE '\\'"] * len(terms)
                ) + ")")
                for t in terms:
                    params.append("%" + _like_literal(_strip_zero_width(t)) + "%")
            rows = []
            tbl_name = "mv_catalog_majors" if use_mcm else "v_enrollment_effective"
            school_col = "school_name" if use_mcm else "university_name"
            name_n = _strip_zero_width(name)
            for op, val in (("=", name_n),
                            ("LIKE", "%" + _like_literal(name_n) + "%")):
                sql = (f"SELECT DISTINCT {school_col} AS school, major_code,"
                       " major_name, degree_level, study_mode"
                       f" FROM {tbl_name} WHERE {school_col} "
                       + op + " ?" + (" ESCAPE '\\'" if op == "LIKE" else ""))
                args = [val]
                if where:
                    sql += " AND " + " AND ".join(where)
                    args += params
                sql += " ORDER BY major_code, degree_level LIMIT ?"
                rows = con.execute(sql, args + [n]).fetchall()
                if rows:
                    break
            out["rows"] = [{
                "school": r["school"], "major_code": r["major_code"],
                "major_name": r["major_name"],
                # 前端契约键名保持 degree_type；core 库列名为 degree_level
                "degree_type": r["degree_level"],
                "study_mode": r["study_mode"],
            } for r in rows]
        finally:
            _close_ro(con, db)
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("catalog_search failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


_SCHOOL_STATS: dict[str, tuple] = {}        # 全名 → (abbr, y0, y1, n)
_SCHOOL_STATS_KEY: tuple = ()


def _school_stats(db: Path) -> dict[str, tuple]:
    """dim_school 全量 × 权威视图跨度（进程级缓存，底座 mtime 失效）。

    补全热路径在内存过滤（首建 ~0.3s 一次，之后零 SQL）——原实现每次按键
    都对 16.8 万行视图做 LEFT JOIN 聚合，实测 100-300ms/次。"""
    global _SCHOOL_STATS, _SCHOOL_STATS_KEY
    fp = _db_fp(db)
    key = fp if fp is not None else (str(db), db.stat().st_mtime_ns if db.exists() else 0)
    with _STATS_LOCK:
        if _SCHOOL_STATS_KEY == key and _SCHOOL_STATS:
            return _SCHOOL_STATS
    stats: dict[str, tuple] = {}
    con = sqlite3.connect(catalog_uri(db), uri=True)
    try:
        con.row_factory = sqlite3.Row
        if "mv_school_stats" in _catalog_caps(con, db):
            rows = con.execute(
                "SELECT name AS full_name, short_name AS abbr,"
                " min_year AS y0, max_year AS y1, n_effective_rows AS n"
                " FROM mv_school_stats"
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT u.name AS full_name, u.short_name AS abbr,"
                " MIN(e.year) AS y0, MAX(e.year) AS y1, COUNT(e.year) AS n"
                " FROM dim_school u"
                " LEFT JOIN v_score_line_effective e"
                "   ON e.university_id = u.university_id"
                " GROUP BY u.university_id, u.name, u.short_name").fetchall()
    finally:
        con.close()
    for r in rows:
        full = r["full_name"]
        if not full:
            continue
        abbr = r["abbr"] if (r["abbr"] and r["abbr"] != full) else None
        stats[full] = (abbr, r["y0"], r["y1"], r["n"] or 0)
    with _STATS_LOCK:
        _SCHOOL_STATS = stats
        _SCHOOL_STATS_KEY = key
    return stats


@register("search_schools")
def search_schools(
    prefix: str,
    limit: int = 12,
    db_path: Path | None = None,
) -> dict:
    """校名/简称模糊匹配（自动补全/歧义并列）。

    AGENT-CORE 提速版：统计走进程级缓存（底座 mtime 失效），匹配全内存——
    支持简称检索（华科→华中科技大学，别名源 = dim_school.short_name + 校名
    派生规则）；排序 = 精确 > 前缀 > 包含，同级按行数降序。"""
    out = {"matches": [], "tool": "search_schools", "prefix": prefix}
    kw = (prefix or "").strip()
    if len(kw) < 1:
        out["error"] = "prefix 必填"
        return out
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        stats = _school_stats(db)
        # 别名表（全名优先、长名先匹配）：alias → full；只在有统计的全名上生效
        try:
            from .. import _alias
            alias_pairs = [(a, f) for a, f in _alias.iter_school_names()
                           if f in stats]
        except Exception:
            alias_pairs = []
        cand: list[tuple[int, str, str | None]] = []   # (rank, full, matched_alias)
        seen: set[str] = set()
        for full, (abbr, _y0, _y1, _n) in stats.items():
            if full == kw:
                cand.append((0, full, abbr)); seen.add(full)
            elif full.startswith(kw):
                cand.append((1, full, abbr)); seen.add(full)
            elif kw in full:
                cand.append((2, full, abbr)); seen.add(full)
        for alias, full in alias_pairs:
            if full in seen:
                continue
            if alias == kw or alias.startswith(kw):
                cand.append((1 if alias == kw else 2, full, alias)); seen.add(full)
        cand.sort(key=lambda x: (x[0], -(stats[x[1]][3] or 0), x[1]))
        for rank, full, _malias in cand[:max(1, int(limit))]:
            abbr, y0, y1, n = stats[full]
            out["matches"].append({
                "school": full,
                "abbr": abbr,
                "years": [y0, y1] if (y0 is not None and y1 is not None) else [],
                "rows": n,
            })
    except sqlite3.Error as e:
        _log.warning("search_schools failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


_MAJOR_LIST: list[tuple[str, str, int]] = []   # (code, canonical_name, n_schools)
_MAJOR_KEY: tuple = ()


def _major_list(db: Path) -> list[tuple[str, str, int]]:
    """dim_major 全量（1,885 行，进程级缓存，底座 mtime 失效）——补全零 SQL。"""
    global _MAJOR_LIST, _MAJOR_KEY
    key = (str(db), db.stat().st_mtime if db.exists() else 0.0)
    with _META_CACHE_LOCK:
        if _MAJOR_KEY == key and _MAJOR_LIST:
            return _MAJOR_LIST
    con = sqlite3.connect(catalog_uri(db), uri=True)
    try:
        rows = con.execute(
            "SELECT code, canonical_name, COALESCE(n_schools, 0) FROM dim_major"
            " WHERE code IS NOT NULL AND canonical_name IS NOT NULL").fetchall()
    finally:
        con.close()
    items = [(r[0], r[1], int(r[2] or 0)) for r in rows]
    with _META_CACHE_LOCK:
        _MAJOR_LIST = items
        _MAJOR_KEY = key
        return _MAJOR_LIST


@register("search_majors")
def search_majors(
    prefix: str,
    limit: int = 12,
    db_path: Path | None = None,
) -> dict:
    """专业码/名称检索（直查面板补全）：码前缀或名称包含，dim_major 内存过滤。

    排序 = 码前缀优先（码前缀先于名称包含），同级按 n_schools 降序——
    开点越多的专业越常见排前。"""
    out = {"matches": [], "tool": "search_majors", "prefix": prefix}
    kw = (prefix or "").strip()
    if len(kw) < 1:
        out["error"] = "prefix 必填"
        return out
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        cand = []
        for code, name, n in _major_list(db):
            if code == kw:
                cand.append((0, code, name, n))
            elif code.startswith(kw):
                cand.append((1, code, name, n))
            elif kw in name:
                cand.append((2, code, name, n))
        cand.sort(key=lambda x: (x[0], -x[3], x[1]))
        for _rank, code, name, _n in cand[:max(1, int(limit))]:
            out["matches"].append({"code": code, "name": name})
    except sqlite3.Error as e:
        _log.warning("search_majors failed: %r", e)
        out["error"] = f"db error: {e}"
    return out


# ============================================================================
# FEAT-20261125-01 P2：无强制校名统一多维检索（分数/地区/层级/大类/专业/校名/科目）
# ============================================================================

_FACETS_CACHE: dict = {"key": None, "data": None}


def _resolve_school_exact(con: sqlite3.Connection, school: str) -> str:
    s = (school or "").strip()
    if not s:
        return ""
    row = con.execute(
        "SELECT name FROM dim_school WHERE name=? OR short_name=? LIMIT 1",
        (s, s),
    ).fetchone()
    if row:
        return str(row[0])
    try:
        from .. import _alias
        for alias, full in _alias.iter_school_names():
            if alias == s:
                return full
    except Exception:
        pass
    rows = con.execute(
        "SELECT DISTINCT name FROM dim_school WHERE name LIKE ? ESCAPE '\\' LIMIT 2",
        (_like_literal(_strip_zero_width(s)) + "%",),
    ).fetchall()
    if len(rows) == 1:
        return str(rows[0][0])
    return s


_CATEGORY_ALIASES = {
    "计算机": "elec_info", "计科": "elec_info", "软件": "elec_info", "软件工程": "elec_info",
    "人工智能": "elec_info", "电子": "elec_info", "电子信息": "elec_info", "通信": "elec_info",
    "网络空间安全": "elec_info", "网安": "elec_info", "自动化": "elec_info",
    "统计": "stat", "统计学": "stat", "应用统计": "stat", "数据科学": "stat", "大数据": "stat",
    "金融": "econ", "经济": "econ", "经管": "econ", "经济金融": "econ", "应用经济": "econ",
    "理论经济": "econ", "会计": "acct", "审计": "acct", "会计审计": "acct",
    "法学": "lawpol", "法律": "lawpol", "政治": "lawpol", "马克思主义": "lawpol",
    "社会学": "soc", "社会工作": "soc", "心理": "psych", "心理学": "psych",
    "教育": "edu", "教育学": "edu", "新闻": "media", "传播": "media", "新传": "media",
    "语言": "lang", "外语": "lang", "文学": "lang", "中文": "lang",
    "历史": "hist", "文物": "hist", "管理科学": "mgsci", "工商管理": "biz",
    "公共管理": "pubadm", "图情": "lis", "图书情报": "lis",
    "数理": "mathphys", "数学": "mathphys", "物理": "mathphys",
    "化学": "chem", "化工": "chem", "地学": "earth", "地理": "earth",
    "生物": "lifesci", "生命科学": "lifesci", "机械": "mech", "材料": "mat",
    "能源": "energy", "电气": "energy", "土木": "civarch", "建筑": "civarch",
    "测绘": "rs", "遥感": "rs", "环境": "env", "交通": "trans",
    "航空": "aero", "航天": "aero", "农学": "agri", "农业": "agri",
    "生医": "bmed", "生物医学": "bmed", "生物工程": "bioeng", "食品": "food",
    "基础医学": "basmed", "临床": "clin", "临床医学": "clin", "口腔": "stom",
    "中医": "tcm", "中药": "tcm", "药学": "pharm", "公卫": "pubhealth",
    "公共卫生": "pubhealth", "护理": "nurs", "艺术": "art", "音乐": "music",
    "戏剧": "drama", "美术": "fineart", "设计": "design", "哲学": "phil",
    "体育": "sport", "军事": "mil",
}

_L1_CATEGORY_MAP = {
    "哲学": "01", "经济学": "02", "经济": "02", "法学": "03", "教育学": "04",
    "文学": "05", "历史学": "06", "理学": "07",
    "工学": "08", "农学": "09", "医学": "10", "军事学": "11", "管理学": "12",
    "管理": "12", "艺术学": "13", "交叉学科": "14",
}


def _strip_category_suffix(raw: str) -> str:
    s = (raw or "").strip()
    for sfx in ("专业大类", "专业类", "大类", "专业", "类"):
        if len(s) > len(sfx) and s.endswith(sfx):
            s = s[:-len(sfx)].strip()
            break
    return s


def resolve_major_category_meta(cat: str | None) -> dict | None:
    """解析大类/门类元信息 → {id, label, codes, l1_code} 或 None。"""
    c = (cat or "").strip()
    if not c:
        return None
    if c.isdigit() and len(c) == 2:
        return {"id": c, "label": f"{c}门类", "codes": [], "l1_code": c}
    c_core = _strip_category_suffix(c)
    if c in _L1_CATEGORY_MAP or c_core in _L1_CATEGORY_MAP:
        l1 = _L1_CATEGORY_MAP.get(c) or _L1_CATEGORY_MAP[c_core]
        return {"id": l1, "label": c_core if c_core in _L1_CATEGORY_MAP else c, "codes": [], "l1_code": l1}
    doc = _lineage.load() or {}
    cats = doc.get("categories") or []
    alias_id = _CATEGORY_ALIASES.get(c) or _CATEGORY_ALIASES.get(c_core)
    if alias_id:
        for item in cats:
            if item.get("id") == alias_id:
                codes = [str(x) for x in (item.get("codes") or []) if x]
                if codes:
                    return {
                        "id": str(item["id"]),
                        "label": str(item.get("label") or alias_id),
                        "codes": codes[:80],
                        "l1_code": None,
                    }
    for item in cats:
        cid = str(item.get("id") or "")
        lbl = str(item.get("label") or "")
        if c == cid or c == lbl or c in lbl or (c_core and len(c_core) >= 2 and c_core in lbl):
            codes = [str(x) for x in (item.get("codes") or []) if x]
            if codes:
                return {"id": cid, "label": lbl, "codes": codes[:80], "l1_code": None}
    return None


def _resolve_major_category(cat: str | None) -> tuple[str | None, list[str]]:
    """专业大类解析 → (2位门类码, 4位前缀列表)。

    支持：2位门类码（"08"）、lineage.json 大类 id（"elec_info"/"stat"）、
    带后缀大类名（"统计大类"/"计算机大类"）或中文名（"计算机"/"统计"/"工学"）。"""
    meta = resolve_major_category_meta(cat)
    if not meta:
        return None, []
    return meta.get("l1_code"), list(meta.get("codes") or [])


@register("list_category_majors")
def list_category_majors(
    major_category: str,
    *,
    major_keyword: str | None = None,
    limit: int = 36,
    db_path: Path | None = None,
) -> dict:
    """按大类/门类聚合 dim_major 可选专业目录与开设院校统计（不强列单校分数线）。"""
    meta = resolve_major_category_meta(major_category)
    if not meta:
        return {"category_id": None, "category_label": None, "codes": [], "majors": [], "total_majors": 0}
    l1_c = meta.get("l1_code")
    c_pfx = list(meta.get("codes") or [])
    db = Path(db_path) if db_path is not None else _catalog_db()
    lim = max(1, min(int(limit or 36), 80))
    out: dict = {
        "category_id": meta["id"],
        "category_label": meta["label"],
        "codes": c_pfx,
        "l1_code": l1_c,
        "majors": [],
        "total_majors": 0,
        "tool": "list_category_majors",
    }
    try:
        con = _connect_ro(db)
        try:
            where = ["length(code) >= 6", "canonical_name IS NOT NULL", "canonical_name != ''", "canonical_name != code"]
            params: list = []
            if l1_c:
                where.append("(level1_code = ? OR code LIKE ? ESCAPE '\\')")
                params.extend([l1_c, _like_literal(l1_c) + "%"])
            elif c_pfx:
                where.append("(" + " OR ".join(
                    "code LIKE ? ESCAPE '\\'" for _ in c_pfx[:80]) + ")")
                params.extend([_like_literal(p) + "%" for p in c_pfx[:80]])
            kw_toks = _parse_multi_values(major_keyword)[:24]
            if kw_toks:
                kw_or = " OR ".join(
                    "(canonical_name LIKE ? ESCAPE '\\' OR code LIKE ? ESCAPE '\\')"
                    for _ in kw_toks)
                where.append(f"({kw_or})")
                for mk in kw_toks:
                    mk_l = _like_literal(_strip_zero_width(mk))
                    params.extend(["%" + mk_l + "%", mk_l + "%"])
            w_sql = " WHERE " + " AND ".join(where)
            tot = con.execute("SELECT COUNT(*) FROM dim_major" + w_sql, params).fetchone()[0]
            out["total_majors"] = int(tot or 0)
            rows = con.execute(
                "SELECT code, canonical_name, degree_type, level1_name,"
                " COALESCE(is_self_defined, 0) AS is_self_defined,"
                " COALESCE(n_schools, 0) AS n_schools"
                " FROM dim_major" + w_sql +
                " ORDER BY COALESCE(is_self_defined, 0) ASC, COALESCE(n_schools, 0) DESC, code ASC"
                " LIMIT ?",
                params + [lim],
            ).fetchall()
            majors = []
            caps = _catalog_caps(con, db)
            subj_samples: dict[str, list[str]] = {}
            if rows and "fact_plan_2027" in caps and "dim_subject_dict" in caps:
                codes_picked = [str(r["code"]) for r in rows[:20]]
                ph = ",".join("?" * len(codes_picked))
                try:
                    srows = con.execute(
                        f"SELECT fp.major_code, sd.exam_subjects_json, COUNT(*) AS cnt"
                        f" FROM fact_plan_2027 fp"
                        f" JOIN dim_subject_dict sd ON sd.subject_dict_id = fp.subject_dict_id"
                        f" WHERE fp.major_code IN ({ph})"
                        f" GROUP BY fp.major_code, fp.subject_dict_id"
                        f" ORDER BY fp.major_code, cnt DESC",
                        codes_picked,
                    ).fetchall()
                    for sr in srows:
                        mc = str(sr[0])
                        if len(subj_samples.get(mc, [])) >= 2:
                            continue
                        try:
                            items = json.loads(sr[1] or "[]")
                            txt = "+".join(
                                (f"{x.get('code')}{x.get('name')}" if x.get("code") and x.get("code") != "--" else str(x.get("name") or ""))
                                for x in items if x.get("name") and x.get("name") != "无"
                            )
                            if txt and txt not in subj_samples.get(mc, []):
                                subj_samples.setdefault(mc, []).append(txt)
                        except (ValueError, TypeError):
                            pass
                except sqlite3.Error:
                    pass
            for r in rows:
                mc = str(r["code"])
                majors.append({
                    "code": mc,
                    "name": str(r["canonical_name"]),
                    "degree_type": r["degree_type"],
                    "level1_name": r["level1_name"],
                    "is_self_defined": bool(r["is_self_defined"]),
                    "n_schools": int(r["n_schools"] or 0),
                    "sample_subjects": subj_samples.get(mc, []),
                })
            out["majors"] = majors
        finally:
            _close_ro(con, db)
    except sqlite3.Error as e:
        _log.warning("list_category_majors failed: %r", e)
    return out


@register("list_facets")
def list_facets(db_path: Path | None = None) -> dict:
    """返回直查与规划器共用的库内静态/半静态筛选项元数据（按底座 mtime 缓存）。"""
    db = Path(db_path) if db_path is not None else _catalog_db()
    try:
        key = (str(db), db.stat().st_mtime if db.exists() else 0.0)
    except OSError:
        key = (str(db), 0.0)
    with _META_CACHE_LOCK:
        if _FACETS_CACHE["key"] == key and _FACETS_CACHE["data"]:
            return _FACETS_CACHE["data"]
    provinces = []
    level1 = []
    y0, y1 = supported_years()
    durations: list[float] = []
    tuition_range: list[int] | None = None
    try:
        con = _connect_ro(db)
        try:
            for r in con.execute(
                "SELECT province, MAX(province_area) AS area, COUNT(*) AS n"
                " FROM dim_school WHERE province IS NOT NULL AND province != ''"
                " GROUP BY province ORDER BY n DESC, province"
            ):
                provinces.append({
                    "province": r["province"],
                    "area": r["area"],
                    "n_schools": int(r["n"] or 0),
                })
            for r in con.execute(
                "SELECT DISTINCT level1_code, level1_name FROM dim_major"
                " WHERE level1_code IS NOT NULL AND level1_name IS NOT NULL"
                " ORDER BY level1_code"
            ):
                level1.append({"code": r["level1_code"], "name": r["level1_name"]})
            caps = _catalog_caps(con, db)
            dur_set: set[float] = set()
            if "fact_duration" in caps:
                try:
                    for r in con.execute(
                        "SELECT DISTINCT duration_years FROM fact_duration"
                        " WHERE value_status IN ('observed','derived') AND duration_years IS NOT NULL"
                    ):
                        dur_set.add(round(float(r[0]), 1))
                except sqlite3.Error:
                    pass
            if "fact_plan_2027" in caps:
                try:
                    for r in con.execute(
                        "SELECT DISTINCT duration_years FROM fact_plan_2027"
                        " WHERE duration_years IS NOT NULL"
                    ):
                        dur_set.add(round(float(r[0]), 1))
                except sqlite3.Error:
                    pass
            durations = sorted(dur_set)
            if "fact_tuition" in caps:
                try:
                    tr = con.execute(
                        "SELECT MIN(amount), MAX(amount) FROM fact_tuition"
                        " WHERE value_status IN ('observed','derived')"
                    ).fetchone()
                    if tr and tr[0] is not None and tr[1] is not None:
                        tuition_range = [int(tr[0]), int(tr[1])]
                except sqlite3.Error:
                    pass
        finally:
            _close_ro(con, db)
    except sqlite3.Error as e:
        _log.warning("list_facets failed: %r", e)
    doc = _lineage.load() or {}
    cats = [
        {"id": c["id"], "label": c["label"], "codes": c.get("codes") or []}
        for c in (doc.get("categories") or [])
        if c.get("id") and c.get("label")
    ]
    data = {
        "regions": [{"name": k, "provinces": list(v)} for k, v in _REGION_PROVINCES.items()],
        "provinces": provinces,
        "areas": ["A", "B"],
        "tiers": list(_TIER_COLS),
        "school_types": list(_SCHOOL_TYPES),
        "study_modes": list(_STUDY_MODES),
        "durations": durations or [2.0, 2.5, 3.0, 4.0],
        "tuition_range": tuition_range or [5000, 150000],
        "level1_majors": level1,
        "categories": cats,
        "years": [y0, y1],
        "first_year_range": [2018, 2027],
        "established_year_supported": True,
        "established_year_caliber": "inferred_first_seen",
        "first_year_note": "库内无教育部官方批设年份字段；按 2018–2027 历年分数线、招生计划与 2027 简章联合推断首次招录年份（2027 新开专业准度高）",
        "schemes": ["11408", "22408", "408", "自命题"],
    }
    if provinces or cats:
        with _META_CACHE_LOCK:
            _FACETS_CACHE.update(key=key, data=data)
    return data


