# -*- coding: utf-8 -*-
"""SUBJECT-SEARCH-20261122-01: search_by_subject —— 按考试科目反查专业/院校。

科目结构化数据唯一源 = fact_plan_2027（2027 招生计划，875 校 105,682 行）：
subject_dict_id → dim_subject_dict.exam_subjects_json（科目组合 JSON，
元素形如 {"code","name","note"}）。2024-2026 目录无科目列 → 科目反查口径
钉死 2027（当前招生周期），其他年份由调用方诚实提示。

正确性铁律（DEVLOG SUBJECT-SEARCH-20261122-01 实测依据）：
- 自命题码跨校歧义（829=119 种科目名/802=274/853=61）→ 码匹配仅当该码在
  库内解析为唯一科目名；多名即拒并给 top 名单引导（说科目名或加校名）；
- 科目名变体多（运筹学（一）/管理运筹学/运筹与管理…）→ 名称「包含用户词」
  匹配 + matched_names 全列（cap 12）供口径确认；括号/空格归一后二次匹配
  （「数学一」→「数学（一）」）；
- 计数口径：n_schools=distinct 校，n_majors=distinct 校×专业；行粒度=
  校×专业×方向（同专业多方向科目差异 2,146 组，实测）。

count-first 语义：返回固定含 n_schools/n_majors/首页样例/next_page/
available_filters（省+计数/院校类型/tier）；不做全量拉取，列表分页由
调用方按 next_page 显式续翻，page_size 硬上限 50。

纪律：值全绑定零拼接；只读连接复用 tools.db 的连接池；科目解析进程缓存
（底座 mtime 失效，容量有界）。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

from .base import register
from .db import _close_ro, _connect_ro
from ..config import DEFAULT_DB as _DB, resolve_catalog_db
from ..regions import (
    PROVINCES as _PROVINCES,
    REGION_PROVINCES as _REGION_PROVINCES,
    SCHOOL_TYPES as _SCHOOL_TYPES,
    TIER_COLS as _TIER_COLS,
)

_log = logging.getLogger("kaoyan.subject")

_COVERAGE_NOTE = ("科目结构化数据覆盖 2027 招生计划（约 875/1,108 校，约 79%）；"
                  "未收录院校请单校核查官网目录，部分计划行未公布科目（约 2%）。")

_MAX_NAMES = 12          # matched_names 上限（SQL LIKE 数量同步受限）
_MAX_PAGE = 50           # page_size 硬上限（防一次性全量拉取）
_DEFAULT_PAGE = 20
_MAX_ROWS = 600          # 单次明细行硬上限（20 校 × 头部校多方向实测 ~400）

_PAREN_RE = None         # 惰性编译（见 _normalize）


def _normalize(term: str) -> str:
    """科目名归一：只删括号字符与空白、保留括号内内容（「数学（一）」↔「数学一」可比）。"""
    global _PAREN_RE
    if _PAREN_RE is None:
        import re
        _PAREN_RE = re.compile(r"[（）()\s]+")
    return _PAREN_RE.sub("", str(term or ""))


# ---- 科目解析缓存（库路径+mtime 双键失效；容量有界） --------------------

import threading as _threading
_IDX_LOCK = _threading.Lock()
_NAME_IDX: dict[str, set[str]] = {}       # code → {科目名}（全库唯一命名检验用）
_ALL_NAMES: set[str] = set()              # 全部科目名（归一化二次匹配用）
_IDX_KEY: tuple = ()                      # (db路径, mtime)——多库并存（测试 fixture）防串缓存


def _code_name_index(db: Path) -> tuple[dict[str, set[str]], set[str]]:
    """全科目字典扫描 → (code→names 索引, 全部科目名集)。

    Wave 6：复用 `_file_and_wal_key` 感知 `-wal` 变更，并在锁内双检避免冷启动并发重扫 19,456 行。"""
    global _NAME_IDX, _ALL_NAMES, _IDX_KEY
    from ..forecast.identity import _file_and_wal_key
    key = _file_and_wal_key(db)
    with _IDX_LOCK:
        if _IDX_KEY == key and _NAME_IDX:
            return _NAME_IDX, _ALL_NAMES
        idx: dict[str, set[str]] = {}
        names: set[str] = set()
        try:
            con = _connect_ro(db)
            try:
                tbls = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                        " AND name IN ('dim_subject_vocab','dim_subject_dict_item')"
                    ).fetchall()
                }
                if "dim_subject_vocab" in tbls:
                    for code, name in con.execute(
                        "SELECT subject_code, subject_name FROM dim_subject_vocab"
                    ):
                        n = str(name or "").strip()
                        if not n or n == "无":
                            continue
                        names.add(n)
                        c = str(code or "").strip()
                        if c:
                            idx.setdefault(c, set()).add(n)
                elif "dim_subject_dict_item" in tbls:
                    for code, name in con.execute(
                        "SELECT DISTINCT subject_code, subject_name FROM dim_subject_dict_item"
                    ):
                        n = str(name or "").strip()
                        if not n or n == "无":
                            continue
                        names.add(n)
                        c = str(code or "").strip()
                        if c:
                            idx.setdefault(c, set()).add(n)
                else:
                    rows = con.execute(
                        "SELECT exam_subjects_json FROM dim_subject_dict").fetchall()
                    for (raw,) in rows:
                        try:
                            for x in json.loads(raw or "[]"):
                                code = str(x.get("code") or "").strip()
                                name = str(x.get("name") or "").strip()
                                if not name or name == "无":
                                    continue
                                names.add(name)
                                if code and code != "--":
                                    idx.setdefault(code, set()).add(name)
                        except (ValueError, TypeError):
                            continue
            finally:
                _close_ro(con, db)
        except sqlite3.Error as e:
            _log.warning("subject index scan failed: %r", e)
            return {}, set()
        _NAME_IDX, _ALL_NAMES, _IDX_KEY = idx, names, key
        return _NAME_IDX, _ALL_NAMES


def resolve_subject(term: str, db: Path | None = None) -> dict:
    """科目词 → 匹配科目名集（不查计划行，纯解析）。

    返回 {term, kind: "code"|"name", names: [...], error?, error_names?}。
    kind=code 仅当该码在库内唯一命名（自命题码多名 → error=code_ambiguous
    并给 top 名单）。解析失败（含 term 非科目）返回 error=unknown_subject，
    调用方回退正常链路。"""
    db = Path(db) if db is not None else resolve_catalog_db(_DB)
    out: dict = {"term": str(term or "").strip(), "kind": "name", "names": []}
    t = out["term"]
    if not t:
        out["error"] = "term 必填"
        return out
    # 1) 纯数字 → 码路径：库内唯一命名才允许按码匹配
    if t.isdigit() and len(t) <= 4:
        idx, _ = _code_name_index(db)
        ns = sorted(idx.get(t, set()))
        out["kind"] = "code"
        if not ns:
            out["error"] = "unknown_code"
            return out
        if len(ns) > 1:
            out["error"] = "code_ambiguous"
            out["error_names"] = ns[:5]
            out["n_names"] = len(ns)
            return out
        out["names"] = ns
        return out
    # 2) 名称路径：LIKE 原词 ∪ 归一化比对（「数学一」也要命中「数学（一）」），
    #    按名称长度升序（短名=最贴原词的排前，防 cap 截掉「运筹学」本身）
    _, all_names = _code_name_index(db)
    tn = _normalize(t)
    hits: set[str] = {n for n in all_names if t in n}
    if tn and len(tn) >= 2:
        hits |= {n for n in all_names if tn in _normalize(n)}
    if not hits:
        out["error"] = "unknown_subject"
        return out
    out["names"] = sorted(hits, key=lambda n: (len(n), n))[:_MAX_NAMES]
    return out


# ---- SQL 组装（全绑定参数） ----------------------------------------

def _like_clause(names: list[str], *, use_item_tbl: bool = False) -> tuple[str, list]:
    if use_item_tbl:
        picked = list(names[:_MAX_NAMES])
        ph = ",".join("?" * len(picked))
        clause = (
            "EXISTS (SELECT 1 FROM dim_subject_dict_item sdi"
            f" WHERE sdi.subject_dict_id = fp.subject_dict_id AND sdi.subject_name IN ({ph}))"
        )
        return clause, picked
    clause = " OR ".join("sd.exam_subjects_json LIKE ?" for _ in names)
    return "(" + clause + ")", [f"%{n}%" for n in names[:_MAX_NAMES]]


def _has_dycl(con: sqlite3.Connection) -> bool:
    """dim_school 是否有 is_dycl 列（旧版底座无此列——列存在才查，
    与 tools/db.py 的 actual 列回退纪律一致）。"""
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(dim_school)")}
        return "is_dycl" in cols
    except sqlite3.Error:
        return False


def _school_filters(school: str | None, province: str | None,
                    region: str | None, school_type: str | None,
                    tier: str | None, has_dycl: bool = True
                    ) -> tuple[list[str], list, str | None]:
    """校级过滤谓词；region（大区）→ 省集合。返回 (where 片段, 参数, 解析校名)。

    region 不在映射表 → ValueError（调用方转 error，不放行为无过滤查询）。"""
    where: list[str] = []
    params: list = []
    provs: list[str] = []
    if region:
        key = str(region).strip()
        provs = list(_REGION_PROVINCES.get(key, []))
        if not provs:
            raise ValueError(f"未知大区: {region}")
    if province:
        provs = [str(province).strip()]
    if provs:
        where.append("u.province IN (" + ",".join("?" * len(provs)) + ")")
        params.extend(provs)
    if school_type:
        where.append("u.school_type = ?")
        params.append(str(school_type).strip())
    col = _TIER_COLS.get(str(tier or "").strip())
    if col:
        if col == "is_dycl" and not has_dycl:
            raise ValueError("当前库不支持双一流过滤")
        where.append(f"u.{col} = 1")
    if school:
        where.append("u.name = ?")
        params.append(str(school).strip())
    return where, params, school


_BASE_FROM = (" FROM fact_plan_2027 fp"
              " JOIN dim_subject_dict sd ON sd.subject_dict_id = fp.subject_dict_id"
              " JOIN dim_school u ON u.university_id = fp.university_id")

_BASE_FROM_FAST = (" FROM fact_plan_2027 fp"
                   " JOIN dim_school u ON u.university_id = fp.university_id")

_STD_META_CODES_SUBJ = {"101", "201", "204", "301", "302", "303", "408", "199"}

_ROW_SELECT = ("SELECT u.name AS school, fp.major_code,"
               " COALESCE(fp.major_name,"
               " (SELECT canonical_name FROM dim_major WHERE code = fp.major_code))"
               " AS major_name, fp.direction_name, fp.study_mode, fp.plan_count,"
               " fp.fetched_at, fp.value_status, fp.source_url, sd.exam_subjects_json"
               + _BASE_FROM)


def _query_where(where: list[str], params: list,
                 like: tuple[str, list]) -> tuple[str, list]:
    """校谓词 + 科目 LIKE 合并成 WHERE（like 恒在场，无空 WHERE 悬空问题）。"""
    full = list(where) + [like[0]]
    return " WHERE " + " AND ".join(full), list(params) + list(like[1])


def _parse_subjects(raw: str | None, matched: set[str]) -> tuple[list, list]:
    """组合 JSON → ([{code,name}...], 命中科目名列表)。"""
    subs: list = []
    hit: list = []
    try:
        for x in json.loads(raw or "[]"):
            code = str(x.get("code") or "").strip()
            name = str(x.get("name") or "").strip()
            if not name or name == "无":
                continue
            subs.append({"code": code if code != "--" else "", "name": name})
            if name in matched:
                hit.append(name)
    except (ValueError, TypeError):
        pass
    return subs, hit


def _subject_rows(con: sqlite3.Connection, where: list[str], params: list,
                  like: tuple[str, list], matched: set[str],
                  limit: int) -> list[dict]:
    w, args = _query_where(where, params, like)
    rows = con.execute(_ROW_SELECT + w
                       + " ORDER BY u.name, fp.major_code,"
                         " COALESCE(fp.direction_name,'') LIMIT ?",
                       args + [limit]).fetchall()
    out: list[dict] = []
    for r in rows:
        subs, hit = _parse_subjects(r["exam_subjects_json"], matched)
        out.append({
            "school": r["school"], "major_code": r["major_code"],
            "major_name": r["major_name"],
            "direction_name": r["direction_name"] or None,
            "study_mode": r["study_mode"] or None,
            "plan_count": r["plan_count"],
            "subjects": subs, "matched_subjects": hit,
            "value_status": r["value_status"],
            "checked_at": (str(r["fetched_at"])[:10]
                           if r["fetched_at"] else None),
            "source_url": r["source_url"],
        })
    return out


def _available_filters(con: sqlite3.Connection, where: list[str],
                       params: list, like: tuple[str, list],
                       has_dycl: bool = True,
                       base_from: str = _BASE_FROM) -> dict:
    """科目命中集合上的可收窄维度（省+计数 / 院校类型 / tier 校数）。

    单次 DISTINCT 校属性查询（命中校 ≤ 全库 1,062 校，行数极小）+
    Python 侧聚合——替代三次独立 GROUP BY 扫描。"""
    w, args = _query_where(where, params, like)
    attrs = con.execute(
        "SELECT DISTINCT fp.university_id, u.province, u.school_type,"
        " u.is_985, u.is_211" + (", u.is_dycl" if has_dycl else "")
        + base_from + w, args).fetchall()
    prov: dict[str, int] = {}
    typ: dict[str, int] = {}
    tiers: dict[str, int | None] = {"985": 0, "211": 0, "双一流": None}
    for row in attrs:
        _uid, p, t, i985, i211 = row[:5]
        idycl = row[5] if has_dycl else None
        if p:
            prov[p] = prov.get(p, 0) + 1
        if t:
            typ[t] = typ.get(t, 0) + 1
        # dim_school tier 标志取值 1=是/2=否/NULL=未知——必须判 ==1，
        # truthy 会把 2（否）也计进去（实测上海理工 is_985=2 误计）。
        if i985 == 1:
            tiers["985"] += 1
        if i211 == 1:
            tiers["211"] += 1
        if has_dycl and idycl == 1:
            tiers["双一流"] = (tiers["双一流"] or 0) + 1
    return {
        "provinces": [{"province": p, "n_schools": n}
                      for p, n in sorted(prov.items(),
                                         key=lambda x: (-x[1], x[0]))],
        "school_types": [{"type": t, "n_schools": n}
                         for t, n in sorted(typ.items(),
                                            key=lambda x: (-x[1], x[0]))],
        "tiers": tiers,
    }


@register("search_by_subject")
def search_by_subject(
    subject: str,
    school: str | None = None,
    province: str | None = None,
    region: str | None = None,
    school_type: str | None = None,
    tier: str | None = None,
    page: int = 0,
    page_size: int = _DEFAULT_PAGE,
    by_school_page: bool = False,
    db_path: Path | None = None,
) -> dict:
    """按考试科目反查（count-first，永不全量拉取）。

    by_school_page=True：分页单位=校（「列出所有学校」分批场景，每批
    page_size 所校，rows 为这批校的明细）；False：分页单位=行（单校明细
    场景）。两种模式的 next_page 都按各自总数算，绝不越硬上限。

    返回 {term, names(matched_names), year:2027, n_schools, n_majors,
    n_rows, rows[≤page_size], page, page_size, next_page,
    available_filters?, major_name_hits?, note}；error 时附 error 代码。
    """
    db = Path(db_path) if db_path is not None else resolve_catalog_db(_DB)
    out: dict = {"tool": "search_by_subject", "term": str(subject or "").strip(),
                 "year": 2027}
    res = resolve_subject(out["term"], db)
    out.update({k: res[k] for k in ("kind", "names") if k in res})
    if res.get("error"):
        out["error"] = res["error"]
        if res.get("error_names"):
            out["error_names"] = res["error_names"]
        return out
    names = res["names"]
    out["names"] = names
    matched = set(names)
    ps = max(1, min(int(page_size or _DEFAULT_PAGE), _MAX_PAGE))
    pg = max(0, int(page or 0))
    out["page"], out["page_size"] = pg, ps
    con = _connect_ro(db)
    try:
        opt_tbls = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name IN ('dim_subject_dict_item','dim_subject_dict_meta')"
            ).fetchall()
        }
        use_item_tbl = "dim_subject_dict_item" in opt_tbls
        use_meta_tbl = "dim_subject_dict_meta" in opt_tbls
        if use_meta_tbl and out.get("kind") == "code" and out["term"] in _STD_META_CODES_SUBJ:
            like = (
                "EXISTS (SELECT 1 FROM dim_subject_dict_meta sdm"
                f" WHERE sdm.subject_dict_id = fp.subject_dict_id AND sdm.has_{out['term']} = 1)",
                [],
            )
            fast_from = _BASE_FROM_FAST
        else:
            like = _like_clause(names, use_item_tbl=use_item_tbl)
            fast_from = _BASE_FROM_FAST if use_item_tbl else _BASE_FROM
        dycl_ok = _has_dycl(con)
        if school:
            hit = con.execute(
                "SELECT name FROM dim_school WHERE name=? OR short_name=?"
                " LIMIT 1", (school, school)).fetchone()
            if hit:
                school = hit[0]
            else:
                rows = con.execute(
                    "SELECT DISTINCT name FROM dim_school WHERE name LIKE ?"
                    " LIMIT 2", (school + "%",)).fetchall()
                if len(rows) == 1:
                    school = rows[0][0]
        where, params, school = _school_filters(
            school, province, region, school_type, tier,
            has_dycl=dycl_ok)
        w, args = _query_where(where, params, like)
        cnt = con.execute(
            "SELECT COUNT(DISTINCT fp.university_id),"
            " COUNT(DISTINCT fp.university_id || ':' || fp.major_code),"
            " COUNT(*)" + fast_from + w,
            args).fetchone()
        out["n_schools"], out["n_majors"], out["n_rows"] = (
            int(cnt[0] or 0), int(cnt[1] or 0), int(cnt[2] or 0))
        if by_school_page:
            page_sql = ("SELECT u.name, COUNT(DISTINCT fp.major_code)"
                        + fast_from + w
                        + " GROUP BY u.name ORDER BY 2 DESC, 1 LIMIT ? OFFSET ?")
            schools = [r[0] for r in con.execute(
                page_sql, args + [ps, pg * ps]).fetchall()]
            if schools:
                rows_where = where + ["u.name IN ("
                                      + ",".join("?" * len(schools)) + ")"]
                out["rows"] = _subject_rows(
                    con, rows_where, params + schools, like, matched, _MAX_ROWS)
            out["next_page"] = (pg + 1 if (pg + 1) * ps < out["n_schools"]
                                else None)
        else:
            out["rows"] = _subject_rows(
                con, where, params, like, matched, min(ps, _MAX_ROWS))
            out["next_page"] = (pg + 1 if (pg + 1) * ps < out["n_rows"]
                                else None)
        # 0 命中兜底：科目视角无行 → 给专业名视角线索（「运筹学与控制论」类）
        if out["n_rows"] == 0:
            try:
                out["major_name_hits"] = [
                    {"code": r[0], "name": r[1]} for r in con.execute(
                        "SELECT code, canonical_name FROM dim_major"
                        " WHERE canonical_name LIKE ? LIMIT 5",
                        (f"%{out['term']}%",)).fetchall()]
            except sqlite3.Error:
                pass
        if not school:
            out["available_filters"] = _available_filters(
                con, where, params, like, has_dycl=dycl_ok, base_from=fast_from)
        out["note"] = _COVERAGE_NOTE
    except (sqlite3.Error, OverflowError, ValueError) as e:
        _log.warning("search_by_subject failed: %r", e)
        out["error"] = f"db error: {e}"
    finally:
        _close_ro(con, db)
    return out
