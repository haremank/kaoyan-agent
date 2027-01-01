"""W6 数据中台（纯只读 SQLite WAL 聚合 + 受限只读跨库 SQL 工作台 + 60s TTL 缓存 + 覆盖缺口分析）。

红线：
- 严格只读 `catalog.db` / `forecast.db` / `official_docs_v12.fts.db`，零写操作；
- 线上 18.2 万行规模下 `sqlite_ro` 跨库实测 1.8–14.9ms，已移除未安装且增加内存风险的 DuckDB 分支。
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_log = logging.getLogger("kaoyan.datahub")

_TTL_S = 60.0
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple, tuple[float, dict]] = {}

_SHA_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")


def clear_cache() -> None:
    """清空内存 TTL 缓存（供测试隔离使用）。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def _mtime_ns(p: Path | None) -> int:
    if not p or not p.is_file():
        return 0
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return 0


def _sqlite_ro(p: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA mmap_size=0")
        con.execute("PRAGMA cache_size=-1000")
    except sqlite3.Error:
        pass
    return con


def scan_manifests(data_dir: Path | None) -> list[dict]:
    """扫描 `data_dir/manifests` 下的 JSON 构建报告与 `*_sha256.txt` 清单。"""
    if not data_dir:
        return []
    mdir = Path(data_dir) / "manifests"
    if not mdir.is_dir():
        return []
    out: list[dict] = []
    seen_names: set[str] = set()

    for p in sorted(mdir.glob("build_release_*_report.json")):
        try:
            rep = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        shas = rep.get("shas") or {}
        sizes = rep.get("sizes") or {}
        files = []
        total = 0
        for name, sha in shas.items():
            size = int(sizes.get(name) or 0)
            total += size
            files.append({"name": name, "sha256": str(sha)[:16],
                          "size_mb": round(size / 1048576, 1)})
        out.append({
            "name": p.stem,
            "kind": "report_json",
            "finalized_at": rep.get("finalized_at"),
            "files": files,
            "total_mb": round(total / 1048576, 1),
            "build_report": [str(x) for x in (rep.get("build_report") or [])][:12],
            "mtime": p.stat().st_mtime,
        })
        seen_names.add(p.stem)

    for p in sorted(mdir.glob("*_sha256.txt")):
        stem = p.stem
        if stem in seen_names:
            continue
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            st = p.stat()
        except OSError:
            continue
        files = []
        for ln in lines:
            m = _SHA_LINE_RE.match(ln.strip())
            if m:
                files.append({"name": m.group(2).strip(), "sha256": m.group(1).lower()[:16],
                              "size_mb": None})
        if not files:
            continue
        finalized_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(timespec="seconds")
        out.append({
            "name": stem,
            "kind": "sha256_txt",
            "finalized_at": finalized_at,
            "files": files,
            "total_mb": 0.0,
            "build_report": [f"{len(files)} 条 SHA-256 校验记录 ({p.name})"],
            "mtime": st.st_mtime,
        })

    out.sort(key=lambda x: (str(x.get("finalized_at") or ""), str(x.get("name") or "")), reverse=True)
    return out[:30]


def _probe_rag_sidecar(rag_url: str | None) -> dict:
    url = (rag_url or "").strip().rstrip("/")
    if not url:
        return {"configured": False, "healthy": False, "status_code": None, "detail": "未配置 KAUYAN_RAG_SIDECAR_URL"}
    try:
        import httpx
        with httpx.Client(timeout=1.5, trust_env=False) as client:
            r = client.get(f"{url}/healthz")
        body = {}
        try:
            body = r.json()
        except ValueError:
            body = {}
        return {
            "configured": True,
            "healthy": 200 <= r.status_code < 300,
            "status_code": r.status_code,
            "url": url,
            "detail": body if isinstance(body, dict) else {},
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "configured": True,
            "healthy": False,
            "status_code": None,
            "url": url,
            "detail": f"{type(exc).__name__}",
        }


def _aggregate_with_sqlite_ro(catalog_db: Path, forecast_db: Path | None, fts_db: Path | None) -> dict:
    con = _sqlite_ro(catalog_db)
    try:
        total_schools = int(con.execute("SELECT COUNT(*) FROM dim_school").fetchone()[0])
        total_majors = int(con.execute("SELECT COUNT(*) FROM dim_major").fetchone()[0])
        fsl_rows = int(con.execute("SELECT COUNT(*) FROM fact_score_line").fetchone()[0])
        enroll_rows = int(con.execute("SELECT COUNT(*) FROM fact_enrollment").fetchone()[0])
        try:
            eff_rows = int(con.execute("SELECT COUNT(*) FROM mv_score_panel").fetchone()[0])
        except sqlite3.Error:
            eff_rows = int(con.execute("SELECT COUNT(*) FROM v_score_line_effective").fetchone()[0])
        try:
            plan2027_rows = int(con.execute("SELECT COUNT(*) FROM fact_plan_2027").fetchone()[0])
        except sqlite3.Error:
            plan2027_rows = 0
        try:
            meta_build = {str(r[0]): str(r[1])[:200] for r in con.execute("SELECT key, value FROM meta_build")}
        except sqlite3.Error:
            meta_build = {}
        years = [
            {"year": int(r[0]), "rows": int(r[1])}
            for r in con.execute(
                "SELECT year, COUNT(*) FROM fact_score_line WHERE year IS NOT NULL"
                " GROUP BY year ORDER BY year DESC LIMIT 8"
            )
        ]
        provinces = [
            {"province": str(r[0] or "未知"), "schools": int(r[1])}
            for r in con.execute(
                "SELECT COALESCE(NULLIF(province, ''), '未知') AS p, COUNT(*) AS cnt"
                " FROM dim_school GROUP BY p ORDER BY cnt DESC LIMIT 12"
            )
        ]
    finally:
        con.close()

    forecast: dict = {"available": False}
    if forecast_db and forecast_db.is_file():
        fcon = _sqlite_ro(forecast_db)
        try:
            fc_meta = {str(r[0]): str(r[1]) for r in fcon.execute("SELECT key, value FROM forecast_meta")}
            snaps, fc_schools, fc_majors = fcon.execute(
                "SELECT COUNT(*), COUNT(DISTINCT university_id), COUNT(DISTINCT major_code)"
                " FROM forecast_snapshots"
            ).fetchone()
            forecast = {
                "available": True,
                "snapshots": int(snaps or 0),
                "schools": int(fc_schools or 0),
                "majors": int(fc_majors or 0),
                "model_version": fc_meta.get("model_version"),
                "feature_version": fc_meta.get("feature_version"),
                "catalog_sha256_prefix": (fc_meta.get("catalog_sha256") or "")[:16],
                "target_year": fc_meta.get("target_year"),
            }
        except sqlite3.Error as exc:
            forecast = {"available": False, "error": type(exc).__name__}
        finally:
            fcon.close()

    fts: dict = {"available": False}
    if fts_db and fts_db.is_file():
        tcon = _sqlite_ro(fts_db)
        try:
            docs_cnt, covered_schools = tcon.execute(
                "SELECT COUNT(*), COUNT(DISTINCT school) FROM docs WHERE COALESCE(school, '') <> ''"
            ).fetchone()
            chunks_cnt = int(tcon.execute("SELECT COUNT(*) FROM chunks_map").fetchone()[0])
            parents_cnt = int(tcon.execute("SELECT COUNT(*) FROM parent_chunks").fetchone()[0])
            cov = int(covered_schools or 0)
            fts = {
                "available": True,
                "docs": int(docs_cnt or 0),
                "chunks_map": chunks_cnt,
                "parent_chunks": parents_cnt,
                "covered_schools": cov,
                "total_schools": total_schools,
                "uncovered_schools": max(0, total_schools - cov),
                "coverage_pct": round((cov / total_schools) * 100, 1) if total_schools else 0.0,
            }
        except sqlite3.Error as exc:
            fts = {"available": False, "error": type(exc).__name__}
        finally:
            tcon.close()

    return {
        "engine": "sqlite_ro",
        "catalog": {
            "dim_school": total_schools,
            "dim_major": total_majors,
            "fact_score_line": fsl_rows,
            "fact_enrollment": enroll_rows,
            "v_score_line_effective": eff_rows,
            "fact_plan_2027": plan2027_rows,
            "built_at": meta_build.get("built_at"),
            "years": years,
            "provinces": provinces,
        },
        "forecast": forecast,
        "fts": fts,
    }


def build_datahub_overview(
    catalog_db: Path,
    forecast_db: Path | None = None,
    fts_db: Path | None = None,
    data_dir: Path | None = None,
    rag_url: str | None = None,
) -> dict:
    """跨库只读聚合总览（纯 sqlite_ro + 60s TTL 缓存）。"""
    if not catalog_db.is_file():
        return {
            "available": False,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "note": "catalog 库不存在",
        }
    key = (
        str(catalog_db), _mtime_ns(catalog_db),
        str(forecast_db or ""), _mtime_ns(forecast_db),
        str(fts_db or ""), _mtime_ns(fts_db),
        str(data_dir or ""), str(rag_url or ""),
    )
    now_m = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > now_m:
            return hit[1]

    has_fc = bool(forecast_db and forecast_db.is_file())
    has_fts = bool(fts_db and fts_db.is_file())
    agg = _aggregate_with_sqlite_ro(catalog_db, forecast_db if has_fc else None, fts_db if has_fts else None)

    payload = {
        "available": True,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **agg,
        "fallback_reason": None,
        "rag_sidecar": _probe_rag_sidecar(rag_url),
        "manifests": scan_manifests(data_dir)[:12],
    }
    with _CACHE_LOCK:
        if len(_CACHE) >= 64:
            _CACHE.clear()
        _CACHE[key] = (time.monotonic() + _TTL_S, payload)
    return payload


def _recent_school_hits(runtime_db: Path | None, days: int = 7) -> dict[str, int]:
    """只读聚合近 N 天用户未命中/高频检索院校次数，用于缺口补数优先级排序。"""
    if not runtime_db or not Path(runtime_db).is_file():
        return {}
    since_day = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).date().isoformat()
    counts: dict[str, int] = {}
    con = _sqlite_ro(Path(runtime_db))
    try:
        rows = con.execute(
            "SELECT school, COUNT(*) AS c FROM unanswered_events"
            " WHERE COALESCE(school, '') <> '' AND day >= ?"
            " GROUP BY school",
            (since_day,),
        ).fetchall()
        for r in rows:
            counts[str(r[0])] = int(r[1] or 0)
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return counts


def query_school_gaps(
    catalog_db: Path,
    fts_db: Path | None = None,
    *,
    runtime_db: Path | None = None,
    province: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """查询官方研招文档零覆盖或无官网链接的院校缺口列表（按近7天用户搜索热度 + 层次优先排序）。"""
    if not catalog_db.is_file():
        return {"total": 0, "items": [], "limit": limit, "offset": offset}
    lim = max(1, min(int(limit), 200))
    off = max(0, int(offset))
    prov = (province or "").strip()[:30]
    hot_map = _recent_school_hits(runtime_db, days=7)

    has_fts = bool(fts_db and fts_db.is_file())
    # 纯只读 SQLite 聚合（线上实测 1.8–14.9ms，移除未安装且增加内存风险的 DuckDB 分支）

    # 只读 SQLite 回退
    covered: set[str] = set()
    if has_fts and fts_db is not None:
        tcon = _sqlite_ro(fts_db)
        try:
            covered = {str(r[0]) for r in tcon.execute(
                "SELECT DISTINCT school FROM docs WHERE COALESCE(school, '') <> ''"
            )}
        except sqlite3.Error:
            covered = set()
        finally:
            tcon.close()

    con = _sqlite_ro(catalog_db)
    try:
        where = []
        args_s: list = []
        if prov:
            where.append("province = ?")
            args_s.append(prov)
        wsql = (" WHERE " + " AND ".join(where)) if where else ""
        all_rows = con.execute(
            "SELECT university_id, name, province, is_985, is_211, is_dycl, official_site"
            " FROM dim_school" + wsql +
            " ORDER BY is_985 DESC, is_211 DESC, is_dycl DESC, name ASC",
            args_s,
        ).fetchall()
        cols = ("university_id", "name", "province", "is_985", "is_211", "is_dycl", "official_site")
        gaps = [
            dict(zip(cols, r)) | {"recent_7d_hits": int(hot_map.get(str(r["name"]), 0))}
            for r in all_rows if r["name"] not in covered
        ]
        gaps.sort(
            key=lambda x: (
                -int(x.get("recent_7d_hits") or 0),
                -int(x.get("is_985") or 0),
                -int(x.get("is_211") or 0),
                -int(x.get("is_dycl") or 0),
                str(x.get("name") or ""),
            )
        )
        return {"total": len(gaps), "items": gaps[off:off + lim],
                "limit": lim, "offset": off, "engine": "sqlite_ro"}
    finally:
        con.close()


def query_coverage_matrix(
    catalog_db: Path,
    fts_db: Path | None = None,
) -> dict:
    """只读计算 4 院校层次 × 8 数据域实时覆盖率矩阵（供数据中台热力图使用）。"""
    domains = [
        {"key": "score_citable_any", "label": "可引用分数线"},
        {"key": "score_citable_2026", "label": "2026可引用线"},
        {"key": "admission_obs", "label": "拟录观测"},
        {"key": "plan_2027", "label": "2027计划"},
        {"key": "tuition", "label": "学费"},
        {"key": "duration", "label": "学制"},
        {"key": "rag_score_line", "label": "语料分数线"},
        {"key": "rag_tuition", "label": "语料学费"},
    ]
    tiers = [
        {"key": "985", "label": "985高校"},
        {"key": "211", "label": "211高校"},
        {"key": "dycl", "label": "双一流"},
        {"key": "all", "label": "全部院校"},
    ]
    if not Path(catalog_db).is_file():
        return {"available": False, "tiers": tiers, "domains": domains, "cells": []}

    cache_key = ("coverage_matrix", str(catalog_db), _mtime_ns(Path(catalog_db)),
                 str(fts_db or ""), _mtime_ns(Path(fts_db) if fts_db else None))
    now_m = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
        if hit and now_m - hit[0] < _TTL_S:
            return hit[1]

    con = _sqlite_ro(Path(catalog_db))
    try:
        schools = con.execute(
            "SELECT university_id, name, COALESCE(is_985,0), COALESCE(is_211,0), COALESCE(is_dycl,0) FROM dim_school"
        ).fetchall()
        tier_ids: dict[str, set[int]] = {
            "985": {int(r[0]) for r in schools if int(r[2]) == 1},
            "211": {int(r[0]) for r in schools if int(r[2]) == 1 or int(r[3]) == 1},
            "dycl": {int(r[0]) for r in schools if int(r[2]) == 1 or int(r[3]) == 1 or int(r[4]) == 1},
            "all": {int(r[0]) for r in schools},
        }
        name_to_id = {str(r[1]): int(r[0]) for r in schools}

        def _safe_ids(sql: str) -> set[int]:
            try:
                return {int(r[0]) for r in con.execute(sql).fetchall() if r[0] is not None}
            except sqlite3.Error:
                return set()

        domain_ids: dict[str, set[int]] = {
            "score_citable_any": _safe_ids("SELECT DISTINCT university_id FROM fact_score_line WHERE citable=1"),
            "score_citable_2026": _safe_ids("SELECT DISTINCT university_id FROM fact_score_line WHERE citable=1 AND year=2026"),
            "admission_obs": _safe_ids("SELECT DISTINCT university_id FROM fact_admission_obs"),
            "plan_2027": _safe_ids("SELECT DISTINCT university_id FROM fact_plan_2027"),
            "tuition": _safe_ids("SELECT DISTINCT university_id FROM fact_tuition"),
            "duration": _safe_ids("SELECT DISTINCT university_id FROM fact_duration"),
            "rag_score_line": set(),
            "rag_tuition": set(),
        }
    finally:
        con.close()

    if fts_db and Path(fts_db).is_file():
        fcon = _sqlite_ro(Path(fts_db))
        try:
            for dtype, dkey in (("score_line", "rag_score_line"), ("tuition_cost", "rag_tuition")):
                try:
                    rows = fcon.execute(
                        "SELECT DISTINCT school FROM docs WHERE kept=1 AND doc_type=?",
                        (dtype,),
                    ).fetchall()
                    domain_ids[dkey] = {name_to_id[str(r[0])] for r in rows if str(r[0]) in name_to_id}
                except sqlite3.Error:
                    pass
        finally:
            fcon.close()

    cells: list[dict] = []
    for ti, t in enumerate(tiers):
        tset = tier_ids[t["key"]]
        tot = len(tset)
        for di, d in enumerate(domains):
            cov = len(tset & domain_ids[d["key"]])
            pct = round(100.0 * cov / tot, 1) if tot > 0 else 0.0
            cells.append({
                "tier_idx": ti,
                "domain_idx": di,
                "tier": t["key"],
                "domain": d["key"],
                "covered": cov,
                "total": tot,
                "pct": pct,
            })
    res = {"available": True, "tiers": tiers, "domains": domains, "cells": cells}
    with _CACHE_LOCK:
        if len(_CACHE) >= 64:
            _CACHE.clear()
        _CACHE[cache_key] = (time.monotonic(), res)
    return res


_SQL_ALLOW_HEAD = re.compile(r"^\s*(?:SELECT|WITH|EXPLAIN)\b", re.IGNORECASE)
_SQL_SAFE_FUNCS = frozenset({
    "abs", "avg", "coalesce", "count", "date", "datetime", "glob", "group_concat",
    "ifnull", "iif", "instr", "json_extract", "json_type", "length", "like", "lower",
    "ltrim", "max", "min", "nullif", "replace", "round", "rtrim", "strftime", "substr",
    "substring", "sum", "total", "trim", "typeof", "upper",
})
_SQL_FTS_SHADOW_SUFFIXES = ("_data", "_idx", "_docsize", "_config", "_content", "_segments", "_segdir", "_stat")


def _leading_sql_keyword(sql: str) -> str:
    """引号/注释感知地读取首条语句的首个关键字，绝不改写传给 SQLite 的原始 SQL。"""
    s = sql or ""
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if ch.isspace():
            i += 1
        elif ch == "-" and i + 1 < n and s[i + 1] == "-":
            nl = s.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
        elif ch == "/" and i + 1 < n and s[i + 1] == "*":
            end = s.find("*/", i + 2)
            if end < 0:
                return ""
            i = end + 2
        else:
            break
    m = re.match(r"([A-Za-z]+)", s[i:])
    return m.group(1).upper() if m else ""


def run_readonly_sql(
    catalog_db: Path,
    sql: str,
    *,
    forecast_db: Path | None = None,
    fts_db: Path | None = None,
    max_rows: int = 200,
    timeout_s: float = 2.0,
) -> dict:
    """管理台受限只读 SQL Playground（原生单语句 + authorizer 函数/表白名单 + setlimit + 2s 中断）。"""
    raw = str(sql or "").strip()
    if not raw:
        raise ValueError("SQL 不能为空")
    if len(raw) > 4096:
        raise ValueError("SQL 长度超过 4096 字符上限")
    head = _leading_sql_keyword(raw)
    if head not in ("SELECT", "WITH", "EXPLAIN"):
        raise ValueError("仅允许 SELECT / WITH / EXPLAIN 只读查询")
    if not catalog_db or not Path(catalog_db).is_file():
        raise FileNotFoundError("catalog 库不存在")

    cap = max(1, min(int(max_rows), 500))
    deadline = time.monotonic() + max(0.2, min(float(timeout_s), 5.0))
    t0 = time.monotonic()

    con = sqlite3.connect(f"file:{Path(catalog_db).as_posix()}?mode=ro", uri=True, timeout=2.0)
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA cache_size=-2000")
        con.execute("PRAGMA mmap_size=0")
        if hasattr(con, "setlimit"):
            if hasattr(sqlite3, "SQLITE_LIMIT_LENGTH"):
                con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)
            if hasattr(sqlite3, "SQLITE_LIMIT_EXPR_DEPTH"):
                con.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 50)
        # 仅挂载允许的只读配套库（在 authorizer 收紧前完成）
        if forecast_db and Path(forecast_db).is_file():
            con.execute("ATTACH DATABASE ? AS fc", (f"file:{Path(forecast_db).as_posix()}?mode=ro",))
        if fts_db and Path(fts_db).is_file():
            con.execute("ATTACH DATABASE ? AS fts", (f"file:{Path(fts_db).as_posix()}?mode=ro",))

        def _auth(action, arg1, arg2, db_name, trigger):
            if action == sqlite3.SQLITE_SELECT:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ:
                tbl = str(arg1 or "").lower()
                if tbl.startswith("sqlite_"):
                    return sqlite3.SQLITE_DENY
                if db_name == "fts" and tbl.endswith(_SQL_FTS_SHADOW_SUFFIXES):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION:
                fn = str(arg2 or "").lower()
                return sqlite3.SQLITE_OK if fn in _SQL_SAFE_FUNCS else sqlite3.SQLITE_DENY
            # 拒绝 SQLITE_RECURSIVE、ATTACH、PRAGMA、写操作及所有高危内置函数（zeroblob/randomblob/printf 等）
            return sqlite3.SQLITE_DENY

        con.set_authorizer(_auth)
        con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)

        cur = con.execute(raw)
        cols = [str(d[0]) for d in (cur.description or ())]
        fetched = cur.fetchmany(cap + 1)
        truncated = len(fetched) > cap
        rows = []
        for r in fetched[:cap]:
            row_out = []
            for v in r:
                if isinstance(v, bytes):
                    row_out.append(f"<BLOB {len(v)}B>")
                elif isinstance(v, str) and len(v) > 300:
                    row_out.append(v[:300] + "…")
                else:
                    row_out.append(v)
            rows.append(row_out)
        return {
            "ok": True,
            "columns": cols,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "max_rows": cap,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
            "attached": [
                name for name, p in (("main", catalog_db), ("fc", forecast_db), ("fts", fts_db))
                if p and Path(p).is_file()
            ],
        }
    except (sqlite3.OperationalError, sqlite3.ProgrammingError, sqlite3.DatabaseError) as exc:
        msg = str(exc)
        if "interrupted" in msg.lower():
            raise TimeoutError(f"查询超时（>{timeout_s:.1f}s），请加 LIMIT 或索引条件") from exc
        if "not authorized" in msg.lower():
            raise ValueError("被只读安全策略拦截") from exc
        if "one statement at a time" in msg.lower():
            raise ValueError("仅允许单条只读 SQL 语句") from exc
        raise ValueError(msg) from exc
    finally:
        con.close()
