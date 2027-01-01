# -*- coding: utf-8 -*-
"""tools/db_conn: 只读连接池、核心查询 SQL 构造与快照/物化元数据缓存。"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

from ..config import (
    DEFAULT_DB,
    catalog_db_path,
    catalog_uri,
    resolve_catalog_db,
)

_log = logging.getLogger("kaoyan.db")


def _active_mod_db() -> Path:
    facade = sys.modules.get("kaoyan_agent.tools.db")
    if facade is not None and hasattr(facade, "_DB"):
        return facade._DB
    return DEFAULT_DB


def _catalog_db() -> Path:
    return resolve_catalog_db(_active_mod_db())

_CORE_SELECT = (
    "SELECT u.name AS school, u.short_name AS school_abbr,"
    " e.major_code AS major_code, e.major_code AS raw_key, e.year AS year,"
    " m.canonical_name AS major_name,"
    " COALESCE(e.dept_line_max, e.school_line) AS score_raw,"
    " COALESCE(e.dept_line_max, e.school_line) - f.nref AS score_w,"
    " f.nref AS natline,"
    " e.caliber, e.subject_scheme, e.n_ambiguous, e.n_raw_rows,"
    " e.dept_line_min, e.dept_line_max, e.n_dept_lines,"
    " CASE WHEN COALESCE(ev.is_site,0)=1 THEN 'observed' ELSE 'derived' END AS grade,"
    " ev.evidence AS evidence,"
    " pq.quota AS quota"
    " FROM v_score_line_effective e"
    " JOIN dim_school u ON u.university_id = e.university_id"
    " LEFT JOIN dim_major m ON m.code = e.major_code"
" JOIN (SELECT fs.university_id, fs.major_code, fs.year,"
"              MAX(fs.national_total_ref) AS nref"
"       FROM fact_score_line fs"
"       WHERE fs.value_status IN ('observed','derived')"
"         AND fs.national_total_ref IS NOT NULL"
"       AND {FS_PRED}"
"       GROUP BY fs.university_id, fs.major_code, fs.year)"
"   f ON f.university_id = e.university_id AND f.major_code = e.major_code"
"     AND f.year = e.year"
    " LEFT JOIN ("
    "  SELECT fe.university_id, fe.year, fe.major_code, fe.subject_scheme,"
    "   MAX(CASE WHEN fe.source_id=14 THEN fe.evidence END) AS evidence,"
    "   MAX(CASE WHEN fe.source_id=14 THEN 1 ELSE 0 END) AS is_site"
    "  FROM fact_score_line fe"
    "  WHERE fe.value_status IN ('observed','derived')"
    "    AND fe.evidence IS NOT NULL AND {FE_PRED}"
    "  GROUP BY fe.university_id, fe.year, fe.major_code, fe.subject_scheme"
    ") ev ON ev.university_id=e.university_id AND ev.year=e.year"
    "   AND ev.major_code=e.major_code AND ev.subject_scheme=e.subject_scheme"
    " LEFT JOIN ("
    "  SELECT pe.university_id, pe.year, pe.major_code,"
    "   SUM(pe.plan_count) AS quota"
    "  FROM v_enrollment_effective pe"
    "  WHERE {PE_PRED}"
    "  GROUP BY pe.university_id, pe.year, pe.major_code"
    ") pq ON pq.university_id=e.university_id AND pq.year=e.year"
    "   AND pq.major_code=e.major_code"
)


def build_core_query(
    school: str,
    major_code: str | None = None,
    year: int | None = None,
    owner_id: str | None = None,
    major_codes: list[str] | None = None,
    major_prefixes: list[str] | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    panel: bool = False,
) -> tuple[str, list]:
    """白名单子句组装；值全部参数绑定，绝不 f-string 进 SQL 文本。

    school 谓词同时推进三个聚合子查询（{SCHOOL_PRED} 占位），目标校的
    evidence/名额聚合物化只有该校行数，而非全表 16.8 万行。
    nref 聚合含 year（AGENT-CORE 修正）：national_total_ref 是行级按年参照——
    漏年维度会把跨年 MAX 当国家线（实测经济学门类所有年份显示 360）。
    year（单年）与 year_from/year_to（区间，直查面板）互斥，单年优先。
    """
    where = ["u.name = ?"]
    # 绑定顺序 = SQL 文本中 ? 的出现顺序：三个聚合子查询各注入一次 school
    # 谓词（f/ev/pq），随后才是主 WHERE 的 u.name/major/year。
    params: list = [school, school, school, school]
    sub_pred = "(SELECT university_id FROM dim_school WHERE name = ?)"
    if major_code is not None:
        where.append("e.major_code = ?")
        params.append(major_code)
    elif major_codes:
        codes = [str(c) for c in major_codes if c][:80]
        if codes:
            where.append("e.major_code IN (" + ",".join("?" * len(codes)) + ")")
            params.extend(codes)
    if major_prefixes:
        # R58：「408 相关方向」等口径用前缀集合（0812/0835/0854…）承载；
        # LINEAGE-20261122-02：帽 8→80 对齐 query_intent._MAX_PREFIXES——
        # 数据驱动 408 召回 47 前缀，旧 8 帽截掉 0812/0835/0839/0854（实测）。
        # 仍是参数绑定，不做任何字符串拼接进 SQL。
        pfx = [str(p) for p in major_prefixes if p][:80]
        if pfx:
            where.append("(" + " OR ".join("e.major_code LIKE ?" for _ in pfx) + ")")
            params.extend([f"{p}%" for p in pfx])
    if year is not None:
        y = int(year)
        if not 1990 <= y <= 2100:        # R22：越界年（含 2**63 溢出）直接拒绝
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
    # owner 谓词位：Phase 1 user.db 上线后此处追加 "AND owner_id = ?"
    _ = owner_id
    sql = (_CORE_SELECT
           .replace("{FS_PRED}", "fs.university_id = " + sub_pred)
           .replace("{FE_PRED}", "fe.university_id = " + sub_pred)
           .replace("{PE_PRED}", "pe.university_id = " + sub_pred))
    if panel:
        # OPT-20261123-01C：物化伴随库（列集与视图逐列一致）。调用方只在
        # panel_index.panel_ready() 确认新鲜时置 True；否则走原视图回退。
        sql = sql.replace(" FROM v_score_line_effective e",
                          " FROM panel.panel_effective e")
    return sql + " WHERE " + " AND ".join(where) + " ORDER BY e.year", params


def _split_evidence(evidence) -> tuple[str | None, str | None]:
    """底座官网证据 = 「URL 快照文本」粘连体 → 拆出干净 URL 与依据摘录。

    非 URL 开头的 evidence（如 code_length_inference 等内部推导标记）不算外部
    网页依据：url=None，前端文末来源列表只列有链接的外部网页。"""
    if not evidence:
        return None, None
    s = str(evidence).strip()
    if s.startswith(("http://", "https://")):
        head, _, tail = s.partition(" ")
        return head, (tail.strip() or None)
    # core 官网证据第二种落格：r6_official|<url>|<quote>（约占 source_id=14 的
    # 48%——终审 P1：此前只认 http 开头，这批行引用 URL 与引文全部丢失）。
    if s.startswith("r6_official|"):
        parts = s.split("|", 2)
        url = parts[1].strip() if len(parts) > 1 else ""
        quote = parts[2].strip() if len(parts) > 2 else ""
        if url.startswith(("http://", "https://")):
            return url, (quote or None)
    return None, None


_PLAN_CACHE: dict = {"key": None, "data": None}

_OPT_TABLES = (
    "mv_score_panel", "dim_subject_dict", "dim_subject_dict_item",
    "dim_subject_dict_meta",
    "dim_subject_vocab",
    "mv_program_subject_summary",
    "dim_program_first_year",
    "mv_school_stats",
    "mv_catalog_majors",
    "mv_admission_difficulty",
    "fact_plan_2027",
    "fact_enrollment",
    "fact_duration",
    "fact_tuition",
)
_CAPS_LOCK = threading.Lock()
_CAPS_CACHE: dict[tuple[str, int, int], frozenset[str]] = {}
_MVP_LATEST_LOCK = threading.Lock()
_MVP_LATEST_CACHE: dict[tuple[str, int, int], str] = {}
_PLAN_LOCK = threading.Lock()
_STATS_LOCK = threading.Lock()


def _db_fp(db: Path) -> tuple[str, int, int] | None:
    s = str(db)
    if ".pytest_tmp" in s or "pytest-of-" in s:
        return None
    try:
        st = db.stat()
        return (s, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _mvp_latest_col(con: sqlite3.Connection, db: Path) -> str:
    """探测 mv_score_panel 是否含 is_latest_valid（救回 476 个最新年缺基准但早年有有效线的专业）。"""
    fp = _db_fp(db)
    if fp is not None:
        with _MVP_LATEST_LOCK:
            hit = _MVP_LATEST_CACHE.get(fp)
            if hit is not None:
                return hit
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(mv_score_panel)").fetchall()}
        col = "is_latest_valid" if "is_latest_valid" in cols else "is_latest"
    except sqlite3.Error:
        col = "is_latest"
    if fp is not None:
        with _MVP_LATEST_LOCK:
            if len(_MVP_LATEST_CACHE) >= 64:
                _MVP_LATEST_CACHE.clear()
            _MVP_LATEST_CACHE[fp] = col
    return col


def _catalog_caps(con: sqlite3.Connection, db: Path) -> frozenset[str]:
    """探测静态库可用的离线优化派生表（按路径+mtime_ns+size 缓存，兼容旧库与测试夹具）。"""
    s = str(db)
    is_tmp = ".pytest_tmp" in s or "pytest-of-" in s
    key: tuple[str, int, int] | None = None
    if not is_tmp:
        try:
            st = db.stat()
            key = (s, int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            key = None
        if key is not None:
            with _CAPS_LOCK:
                hit = _CAPS_CACHE.get(key)
                if hit is not None:
                    return hit
    ph = ",".join("?" * len(_OPT_TABLES))
    try:
        caps = frozenset(
            r[0] for r in con.execute(
                f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({ph})",
                _OPT_TABLES,
            ).fetchall()
        )
    except sqlite3.Error:
        return frozenset()
    if key is not None:
        with _CAPS_LOCK:
            if len(_CAPS_CACHE) >= 64:
                _CAPS_CACHE.clear()
            _CAPS_CACHE[key] = caps
    return caps


def _attach_site_evidence(
    con: sqlite3.Connection,
    keys: list[tuple[int, int, str, str]],
) -> dict[tuple[int, int, str, str], str]:
    """Late Row Lookup：仅对当页 is_site=1 的 (<=200) 行按主键走 ix_fsl_school_year 取证据。"""
    if not keys:
        return {}
    ev_map: dict[tuple[int, int, str, str], str] = {}
    for i in range(0, len(keys), 150):
        chunk = keys[i : i + 150]
        vals = ",".join("(?,?,?,?)" for _ in chunk)
        flat: list = []
        for uid, yr, mc, sch in chunk:
            flat.extend((uid, yr, mc, sch))
        sql = (
            f"WITH keys(uid, yr, mc, sch) AS (VALUES {vals}) "
            "SELECT fe.university_id, fe.year, fe.major_code, fe.subject_scheme,"
            " MAX(fe.evidence) AS evidence"
            " FROM keys k"
            " JOIN fact_score_line fe"
            "   ON fe.university_id = k.uid AND fe.year = k.yr"
            "  AND fe.major_code = k.mc AND fe.subject_scheme IS k.sch"
            " WHERE fe.value_status IN ('observed','derived')"
            "   AND fe.source_id = 14 AND fe.evidence IS NOT NULL"
            " GROUP BY fe.university_id, fe.year, fe.major_code, fe.subject_scheme"
        )
        for r in con.execute(sql, flat).fetchall():
            if r["evidence"]:
                ev_map[(
                    int(r["university_id"]),
                    int(r["year"]),
                    str(r["major_code"]),
                    str(r["subject_scheme"]),
                )] = str(r["evidence"])
    return ev_map


def _plan_subject_lookup(db: Path) -> dict[tuple[str, str], str]:
    """LINEAGE-20261122-04：行级科目核验源（2027 招生计划口径）。

    (校名, 专业码) -> "408,836,…"（该校该专业 2027 计划全部初试科目码的并集，
    多方向/多组合合并）。优先读离线物化 mv_program_subject_summary（零 JSON 解析），
    不存在时回退 fact_plan_2027 × dim_subject_dict。db mtime 缓存。
    """
    fp = _db_fp(db)
    try:
        key = fp if fp is not None else (str(db), db.stat().st_mtime_ns)
    except OSError:
        return {}
    with _PLAN_LOCK:
        if _PLAN_CACHE["key"] == key:
            return _PLAN_CACHE["data"]
    data: dict[tuple[str, str], str] = {}
    try:
        con = _connect_ro(db)
        try:
            if "mv_program_subject_summary" in _catalog_caps(con, db):
                for name, code, csv_str in con.execute(
                    "SELECT school_name, major_code, plan_subject_codes"
                    " FROM mv_program_subject_summary"
                ):
                    if csv_str:
                        data[(str(name), str(code))] = str(csv_str)
            else:
                merged: dict[tuple[str, str], set[str]] = {}
                for name, code, js in con.execute(
                        "SELECT u.name, p.major_code, s.exam_subjects_json"
                        " FROM fact_plan_2027 p"
                        " JOIN dim_school u ON u.university_id = p.university_id"
                        " JOIN dim_subject_dict s"
                        "   ON s.subject_dict_id = p.subject_dict_id"):
                    try:
                        codes = {str(x.get("code")) for x in json.loads(js)
                                 if isinstance(x, dict) and x.get("code")}
                    except ValueError:
                        continue
                    if codes:
                        merged.setdefault((name, code), set()).update(codes)
                data = {k: ",".join(sorted(v)) for k, v in merged.items()}
        finally:
            _close_ro(con, db)
    except sqlite3.Error:
        data = {}
    with _PLAN_LOCK:
        _PLAN_CACHE.update(key=key, data=data)
    return data


def _row_to_dict(row, checked_at: str | None = None,
                 plan_lookup: dict[tuple[str, str], str] | None = None) -> dict:
    school_line_only = row["caliber"] == "school_line_only"
    ev_url, ev_quote = _split_evidence(row["evidence"])
    lo, hi = row["dept_line_min"], row["dept_line_max"]
    # DATA-MULTI：同一 校×年×码 有多个院系/方向线时，视图按最高分展示。
    # 这里把范围原样带出，供数据区与答案做确定性口径提示（不改原始行）。
    multi_line = (hi is not None and lo is not None and lo != hi)
    return {
        "school": row["school"],
        "major_code": row["major_code"],
        "major_name": row["major_name"],
        "raw_key": row["raw_key"],
        "year": row["year"],
        "score_w": row["score_w"],
        "score_raw": row["score_raw"],
        "natline": row["natline"],
        "yuanxian": row["score_raw"],
        # AGENT-CORE：视图已是权威聚合（无需复算）；derived 标记转义为
        # school_line_only——资格线非难度，前端沿用该徽章位展示口径
        "yuanxian_derived": school_line_only,
        "quota": row["quota"],
        # DATA-MULTI：多院系/多方向线范围（视图原始聚合列，供口径提示用）
        "dept_line_min": lo,
        "dept_line_max": hi,
        "n_dept_lines": row["n_dept_lines"],
        "n_raw_rows": row["n_raw_rows"],
        "multi_line": multi_line,
        # subject_combo→subject_scheme（三制式：常规/300分制单科/199管理类联考）
        "subject_combo": row["subject_scheme"],
        # LINEAGE-20261122-04：2027 计划科目码并集（行级核验源）——
        # 三制式 subject_scheme 不含科目明细，subject 口径核验由此承接；
        # 计划未覆盖的校/码为 None（行保持待核）。
        "plan_subjects": (plan_lookup or {}).get((row["school"], row["major_code"])),
        "value_status": row["grade"],
        "citation": {
            "url": ev_url,
            "quote": ev_quote,
            "evidence_ref": row["caliber"],
            "grade": row["grade"],
            "checked_at": checked_at,
        },
    }


def _tier_tags_of(row) -> list[str]:
    tags: list[str] = []
    try:
        if row["is_985"] == 1:
            tags.append("985")
        if row["is_211"] == 1:
            tags.append("211")
        if "is_dycl" in row.keys() and row["is_dycl"] == 1:
            tags.append("双一流")
    except Exception:
        pass
    return tags


def _format_mvp_rows(
    con: sqlite3.Connection,
    raw_rows: list[sqlite3.Row],
    checked_at: str | None,
    *,
    with_meta: bool = False,
) -> list[dict]:
    """将 mv_score_panel 行批转为对外契约 dict，仅对 is_site=1 行延迟回表取 evidence。"""
    site_keys = [
        (int(r["university_id"]), int(r["year"]), str(r["major_code"]), str(r["subject_scheme"]))
        for r in raw_rows
        if int(r["is_site"] or 0) == 1
    ]
    ev_map = _attach_site_evidence(con, site_keys)
    items: list[dict] = []
    for r in raw_rows:
        is_site = int(r["is_site"] or 0) == 1
        grade = "observed" if is_site else "derived"
        ev_raw = (
            ev_map.get((int(r["university_id"]), int(r["year"]), str(r["major_code"]), str(r["subject_scheme"])))
            if is_site
            else None
        )
        ev_url, ev_quote = _split_evidence(ev_raw)
        lo, hi = r["dept_line_min"], r["dept_line_max"]
        multi_line = hi is not None and lo is not None and lo != hi
        school_line_only = r["caliber"] == "school_line_only"
        d: dict = {
            "school": r["school_name"],
            "major_code": r["major_code"],
            "major_name": r["major_name"],
            "raw_key": r["major_code"],
            "year": r["year"],
            "score_w": r["score_w"],
            "score_raw": r["score_raw"],
            "natline": r["natline"],
            "yuanxian": r["score_raw"],
            "yuanxian_derived": school_line_only,
            "quota": r["quota"],
            "dept_line_min": lo,
            "dept_line_max": hi,
            "n_dept_lines": r["n_dept_lines"],
            "n_raw_rows": r["n_raw_rows"],
            "multi_line": multi_line,
            "subject_combo": r["subject_scheme"],
            "plan_subjects": r["plan_subject_codes"] or None,
            "value_status": grade,
            "citation": {
                "url": ev_url,
                "quote": ev_quote,
                "evidence_ref": r["caliber"],
                "grade": grade,
                "checked_at": checked_at,
            },
        }
        if with_meta:
            d["province"] = r["province"]
            d["province_area"] = r["province_area"]
            d["school_type"] = r["school_type"]
            d["tier_tags"] = _tier_tags_of(r)
            fsy = r["first_seen_year"]
            if fsy is not None:
                d["first_seen_year"] = int(fsy)
                d["is_new_2027"] = int(fsy) == 2027
        items.append(d)
    return items


_RO_LOCAL = threading.local()

_SNAPSHOT_DATES: dict[str, str] = {}
_META_CACHE_LOCK = threading.RLock()


def _snapshot_checked_at(db: Path) -> str | None:
    """底座快照级核验日期（meta_build.built_at 的日期部分），按 realpath 不可变路径缓存。

    W4 分层语义（PLAN-KAOYAN-W4FRESH-20261129-01）：引用卡 checked_at 优先
    行级真实 `fetched_at`（fact_plan_2027/fact_admission_unit/fact_retest_unit
    有列，由各查询函数直接取行值）；无日期列的表（fact_score_line/fact_tuition/
    fact_duration/mv_admission_difficulty）回退本函数的批次日期——快照内所有行
    与该日期同鲜度，语义诚实（整库快照过 30 天后才触发 staleness A3 降级）。
    meta_build 缺失时退化为文件 mtime 日期。"""
    raw_key = str(db)
    try:
        key = os.path.realpath(raw_key)
    except OSError:
        key = raw_key
    with _META_CACHE_LOCK:
        if key in _SNAPSHOT_DATES:
            return _SNAPSHOT_DATES[key] or None
    date = ""
    try:
        con = sqlite3.connect(catalog_uri(db), uri=True)
        try:
            row = con.execute(
                "SELECT value FROM meta_build WHERE key='built_at'").fetchone()
        finally:
            con.close()
        if row and row[0]:
            date = str(row[0])[:10]
    except sqlite3.Error:
        date = ""
    if not date:
        try:
            date = time.strftime("%Y-%m-%d", time.localtime(db.stat().st_mtime))
        except OSError:
            date = ""
    with _META_CACHE_LOCK:
        _SNAPSHOT_DATES[key] = date
    return date or None



_PROD_COMPANION_SUFFIXES = (".fts.db", ".panel.db")


def _shared_ro(db: Path) -> bool:
    """生产库/伴随库复用线程内连接；临时/测试库用完即关（Windows 句柄/清理）。"""
    s = str(db)
    if ".pytest_tmp" in s or "pytest-of-" in s:
        return False
    cat_db = _catalog_db()
    mod_db = _active_mod_db()
    if s == str(mod_db) or s == str(cat_db) or s == str(catalog_db_path()):
        return True
    for env_k in ("KAUYAN_DB", "KAUYAN_CATALOG_DB"):
        ev = (os.environ.get(env_k) or "").strip()
        if ev and s == str(Path(ev)):
            return True
    if s == str(catalog_db_path()):
        return True
    return (db.name.endswith(_PROD_COMPANION_SUFFIXES)
            and (db.parent == mod_db.parent or db.parent == cat_db.parent))


def _ro_fp(db: Path) -> tuple[int, int]:
    try:
        from ..ro_cache import file_fp
        ino, mtime_ns, _sz = file_fp(db)
        return (ino, mtime_ns)
    except Exception:
        try:
            st = os.stat(db)
            return (int(st.st_ino), int(st.st_mtime_ns))
        except OSError:
            return (0, 0)


def _ro_pragma_values() -> tuple[int, int]:
    """Env-tunable RO SQLite memory pragmas (defaults preserve 600MB RSS budget)."""
    try:
        mmap_mb = max(0, min(2048, int(os.environ.get("KAUYAN_SQLITE_MMAP_MB", "0").strip() or "0")))
    except ValueError:
        mmap_mb = 0
    try:
        cache_kb = max(512, min(262144, int(os.environ.get("KAUYAN_SQLITE_CACHE_KB", "1000").strip() or "1000")))
    except ValueError:
        cache_kb = 1000
    return mmap_mb * 1024 * 1024, -cache_kb


def _connect_ro(db: Path) -> sqlite3.Connection:
    """只读连接：query_only + immutable(三库静态库) + 可配 mmap/cache + inode/mtime 换库自愈。"""
    cached = _shared_ro(db)
    key = str(db)
    fp = _ro_fp(db) if cached else (0, 0)
    if cached:
        conns = getattr(_RO_LOCAL, "conns", None)
        if conns is None:
            conns = {}
            _RO_LOCAL.conns = conns
        fps = getattr(_RO_LOCAL, "fps", None)
        if fps is None:
            fps = {}
            _RO_LOCAL.fps = fps
        con = conns.get(key)
        if con is not None:
            if fps.get(key) == fp and fp != (0, 0):
                return con
            try:
                con.close()
            except sqlite3.Error:
                pass
            conns.pop(key, None)
            fps.pop(key, None)
    con = sqlite3.connect(catalog_uri(db), uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    con.execute("PRAGMA busy_timeout=5000")
    try:
        # 默认保留低内存约束（mmap=0, cache=1MB）；7.5GB 宿主可经
        # KAUYAN_SQLITE_MMAP_MB=128 与 KAUYAN_SQLITE_CACHE_KB=32768 显式放宽。
        mmap_bytes, cache_pragma = _ro_pragma_values()
        con.execute(f"PRAGMA mmap_size={mmap_bytes}")
        con.execute(f"PRAGMA cache_size={cache_pragma}")
    except sqlite3.Error:
        pass
    if cached:
        conns[key] = con
        fps[key] = fp
    return con


def _close_ro(con: sqlite3.Connection, db: Path) -> None:
    if not _shared_ro(db):
        try:
            con.close()
        except sqlite3.Error:
            pass


