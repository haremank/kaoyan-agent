# -*- coding: utf-8 -*-
"""L2 官方来源索引（SEARCH-PLAN Phase 2 + PLAN-KAOYAN-RAG-ENGINE-20261127-01）。

检索策略（平滑降级，兼容旧精简表结构与高并发多 worker 架构）：
1. 若配置了 `KAUYAN_RAG_SIDECAR_URL`（且未指定临时 db_path），优先请求单进程
   Sidecar 微服务（全局共享 1 份 FastEmbed ONNX 模型，超时/不可达自动降级）；
2. 否则直接调用 `rag_engine.hybrid_search`：
   - 库内含 `chunk_vecs` 且本地 ONNX 模型就绪 → 词法 BM25/LIKE + 语义向量 RRF 混合检索；
   - 无 `chunk_vecs` 或无模型 → 优雅降级为 `jieba` + `synonyms.json` + BM25 + LIKE
     词法检索（全兼容 `test_official_index_wiring.py` 等精简夹具库）。
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

from .rag_engine import (
    hybrid_search,
    parent_expand_enabled,
    query_sidecar,
    rerank_enabled,
    rerank_mode as _get_rerank_mode,
    rerank_stage1_k,
    resolve_official_fts_db,
)

_log = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
# 动态探测最新官方索引：v7 → v6 → v5 → legacy（KAUYAN_OFFICIAL_FTS 显式覆盖优先）。
_V5_OFFICIAL_FTS = _PROJECT_ROOT / "data" / "official_docs_v5.fts.db"
_OFFICIAL_FTS = resolve_official_fts_db()

_SCHOOL_STRIP = re.compile(r"(大学|学院|研究院|研究所)$")
_DOMAIN_Q = ("院线", "复试线", "分数线", "拟录取", "录取名单", "招生简章",
             "复试", "分数", "成绩", "名单", "大纲", "调剂", "考试科目")


def _loose_terms(query: str) -> list[str]:
    """保留原有对外辅助函数供测试/调用方使用（jieba 与关键术语统一入口）。"""
    from .web import _key_terms
    terms: list[str] = []
    for t in _key_terms(query or "")[:8]:
        if len(t) >= 2 and t not in terms:
            terms.append(t)
    for w in _DOMAIN_Q:
        if w in (query or "") and w not in terms:
            terms.append(w)
    out: list[str] = []
    for t in terms:
        if t not in out:
            out.append(t)
        s = _SCHOOL_STRIP.sub("", t)
        if len(s) >= 3 and s != t and s not in out:
            out.append(s)
    return out[:8]


def _fts_db_stamp(db: Path) -> float:
    try:
        return Path(db).stat().st_mtime
    except OSError:
        return 0.0


def official_search(
    school: str,
    query: str,
    limit: int = 4,
    db_path: Path | None = None,
    year: int | None = None,
    *,
    allow_global: bool = False,
    timeout: float | None = None,
) -> dict:
    """官方索引检索：优先 Sidecar，其次本进程混合检索（无向量时退回词法）。"""
    school_s = (school or "").strip()
    if (not school_s and not allow_global) or not (query or "").strip():
        return {
            "rows": [],
            "tool": "official_search",
            "school": school_s,
            "note": "school/query 为空" if not school_s else "无可检索术语",
        }

    db = Path(db_path) if db_path else resolve_official_fts_db(_OFFICIAL_FTS)
    if db_path is None and _OFFICIAL_FTS.name != "official_docs_v5.fts.db":
        # 允许测试 monkeypatch `_OFFICIAL_FTS` 指向自定义夹具路径
        env_override = (os.environ.get("KAUYAN_OFFICIAL_FTS") or "").strip()
        if not env_override:
            db = _OFFICIAL_FTS
    use_cache = db_path is None
    use_rerank = rerank_enabled()
    r_mode = _get_rerank_mode() if use_rerank else "none"
    p_expand = parent_expand_enabled()
    s1_k = rerank_stage1_k(use_rerank)
    cache_key = ""
    stamp = ""
    if use_cache:
        from .. import ephemeral_state, ops_metrics
        if ephemeral_state.l2_cache_enabled():
            fts_m = _fts_db_stamp(db)
            stamp = f"fts:{fts_m:.3f}"
            vec_be = (os.environ.get("KAUYAN_VEC_BACKEND") or "bge_small").strip().lower()
            cache_key = ephemeral_state.build_retrieval_cache_key(
                tool_name="official_search",
                school=school_s,
                year=year,
                norm_query=ops_metrics._norm_q(query),
                rerank_flag=use_rerank,
                rerank_mode=r_mode,
                parent_expand=p_expand,
                limit=limit,
                stage1_k=s1_k,
                fts_mtime=fts_m,
            ) + f":vb={vec_be}" + (":g1" if allow_global and not school_s else "")
            hit = ephemeral_state.l2_cache_get(cache_key, stamp=stamp)
            if isinstance(hit, dict):
                out = dict(hit)
                out["l2_cache_hit"] = True
                return out

    sidecar = (os.environ.get("KAUYAN_RAG_SIDECAR_URL") or "").strip()
    sidecar_fb = False
    if sidecar and db_path is None:
        res = query_sidecar(
            sidecar, school_s, query, limit=limit, year=year,
            timeout=timeout,
            rerank=use_rerank, rerank_mode=r_mode,
            parent_expand=p_expand, stage1_k=s1_k,
            allow_global=allow_global,
        )
        if res is not None and not official_search_failed(res):
            res.setdefault("via", "sidecar")
            sc_stamp = str(res.get("fts_stamp") or stamp or f"fts:{_fts_db_stamp(db):.3f}")
            if cache_key:
                from .. import ephemeral_state
                ephemeral_state.l2_cache_put(
                    cache_key, tool_name="official_search", payload=res,
                    stamp=sc_stamp, is_negative=not bool(res.get("rows")),
                    db_ok=True, degraded=bool(res.get("rerank_degraded")),
                )
            return res
        sidecar_fb = True

    # P0 OOM 护盾：当已配置 Sidecar 但超时/不可达回退到 API worker 进程内，
    # 或显式设置 KAUYAN_RAG_ALLOW_INPROC_ONNX=0 时，禁止 API worker 自行加载 ONNX 模型，仅走词法兜底。
    allow_inproc = os.environ.get("KAUYAN_RAG_ALLOW_INPROC_ONNX", "0").strip().lower() not in ("0", "false", "off", "no")
    use_vec = (
        False if (sidecar_fb or not allow_inproc)
        else os.environ.get("KAUYAN_RAG_VECTOR", "1") in ("1", "true", "yes", "on")
    )
    local_rerank = False if (sidecar_fb or not allow_inproc) else use_rerank
    try:
        res = hybrid_search(
            school=school_s,
            query=query,
            limit=limit,
            year=year,
            db_path=db,
            use_vector=use_vec,
            rerank=local_rerank,
            rerank_mode=(r_mode if local_rerank else "none"),
            parent_expand=p_expand,
            stage1_k=s1_k,
            allow_global=allow_global,
        )
        if sidecar_fb:
            res["sidecar_fallback"] = True
        if cache_key and isinstance(res, dict) and not official_search_failed(res):
            from .. import ephemeral_state
            ephemeral_state.l2_cache_put(
                cache_key, tool_name="official_search", payload=res,
                stamp=stamp, is_negative=not bool(res.get("rows")),
                db_ok=True, degraded=sidecar_fb or bool(res.get("rerank_degraded")),
            )
        return res
    except sqlite3.Error as e:
        _log.warning("official_search failed: %r", e)
        return {"rows": [], "tool": "official_search", "school": school, "note": f"db error: {e}"}


def official_search_failed(result: dict) -> bool:
    """Recognize error payloads from both current and older index workers."""
    return bool(result.get("error") or str(result.get("note") or "").startswith(
        ("db error", "official index missing")))


_MAJOR_CODE_RE = re.compile(r"(?<![A-Z0-9])(?:0[1-9]|1[0-4])\d{2}[0-9A-Z]{2}(?![A-Z0-9])")


def source_major_code(row: dict) -> str | None:
    """Use only source-side scope. A multi-major chunk cannot prove one major's policy."""
    excerpt = row.get("matched_child") or row.get("text") or row.get("matched_line") or ""
    codes = set(_MAJOR_CODE_RE.findall(f"{row.get('title') or ''} {excerpt}"))
    code = str(row.get("major_code") or "").strip()
    if code:
        codes.add(code)
    return next(iter(codes)) if len(codes) == 1 else None


# ============ D4.1：只读正则 grep_tool 与三源权威冲突仲裁 ============
_REDOS_RE = re.compile(
    r"\([^)]*[+*][^)]*\)[+*]|\{[0-9]{3,}\}|"
    r"\([^)]*\|[^)]*\)[+*{]|\([^)]*\?[^)]*\)[+*{]|"
    r"\(\?(?:[=!]|<[=!])|\(\?P=|\(\?\("
)
_QUANTIFIER_RE = re.compile(r"(?<!\\)[*+]|\{\d+(?:,\d*)?\}")
_OPTIONAL_RE = re.compile(r"(?<!\\)\?(?![:>!])")
_BACKREF_RE = re.compile(r"\\[1-9]")
_TOTAL_SCORE_CAND_RE = re.compile(r"(?:总分|复试线|分数线)[^\d\n]{0,12}(\d{3})(?!\d)")


def grep_official_chunks(
    school: str,
    pattern: str,
    *,
    year: int | None = None,
    doc_type: str | None = None,
    limit: int = 8,
    db_path: Path | None = None,
) -> dict:
    """D4.1 只读正则精准抽提工具：按校锁定 chunks（可选 year/doc_type）逐行匹配规则/阈值。"""
    sch = (school or "").strip()
    pat = (pattern or "").strip()
    if not sch or not pat:
        return {"rows": [], "tool": "grep_official_chunks", "error": "school 与 pattern 均不可为空"}
    unsafe = (len(pat) > 120 or _REDOS_RE.search(pat)
              or len(_QUANTIFIER_RE.findall(pat)) > 1
              or (_QUANTIFIER_RE.search(pat) and "|" in pat)
              or _OPTIONAL_RE.search(pat) or _BACKREF_RE.search(pat))
    if unsafe:
        return {"rows": [], "tool": "grep_official_chunks", "error": "pattern 过长或存在正则风险"}
    try:
        rx = re.compile(pat, re.IGNORECASE)
    except re.error as e:
        return {"rows": [], "tool": "grep_official_chunks", "error": f"非法正则: {e}"}

    db = Path(db_path) if db_path else resolve_official_fts_db(_OFFICIAL_FTS)
    if not db.is_file():
        return {"rows": [], "tool": "grep_official_chunks", "error": "官方索引库不可用"}

    lim = max(1, min(int(limit or 8), 32))
    where = ["school = ?"]
    params: list = [sch]
    if year is not None:
        where.append("year = ?")
        params.append(int(year))
    if doc_type:
        where.append("doc_type = ?")
        params.append(str(doc_type).strip())

    hits: list[dict] = []
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        con.execute("PRAGMA query_only=ON")
        cols_info = {r[1] for r in con.execute("PRAGMA table_info(chunks)")}
        has_dt = "doc_type" in cols_info
        has_yr = "year" in cols_info
        if year is not None and not has_yr:
            return {"rows": [], "tool": "grep_official_chunks",
                    "error": "官方索引缺 year 列，无法执行年份过滤"}
        if doc_type and not has_dt:
            return {"rows": [], "tool": "grep_official_chunks",
                    "error": "官方索引缺 doc_type 列，无法执行文档类型过滤"}
        sel = (
            "SELECT text, url, title, "
            + ("year" if has_yr else "NULL AS year") + ", "
            + ("doc_type" if has_dt else "NULL AS doc_type")
            + f" FROM chunks WHERE {' AND '.join(where)} LIMIT 600"
        )
        for text, url, title, yr, dt in con.execute(sel, params):
            for ln in str(text or "").splitlines():
                ln_s = ln.strip()
                if not ln_s or ln_s.startswith(("【语境：", "【列名：")):
                    continue
                if len(ln_s) > 2000:
                    continue
                if rx.search(ln_s):
                    hits.append({
                        "school": sch,
                        "year": yr,
                        "doc_type": dt,
                        "title": title,
                        "url": url,
                        "matched_line": ln_s[:220],
                    })
                    if len(hits) >= lim:
                        return {"rows": hits, "tool": "grep_official_chunks", "school": sch}
        return {"rows": hits, "tool": "grep_official_chunks", "school": sch}
    except sqlite3.Error as e:
        return {"rows": [], "tool": "grep_official_chunks", "error": f"db error: {e}"}
    finally:
        con.close()


def _line_scope(row: dict, *, source: bool) -> tuple | None:
    school = str(row.get("school") or "").strip()
    line_type = row.get("line_type") or row.get("caliber")
    if not line_type and not source:
        line_type = (row.get("citation") or {}).get("evidence_ref")
    if not line_type and source:
        label = f"{row.get('title') or ''} {row.get('matched_line') or row.get('text') or ''}"
        labels = {kind for marker, kind in (("院线", "dept_line"), ("校线", "school_line"))
                  if marker in label}
        line_type = next(iter(labels)) if len(labels) == 1 else None
    if line_type == "school_line_only":
        line_type = "school_line"
    major = source_major_code(row) if source else row.get("major_code")
    department = str(row.get("dept_code") or row.get("department") or row.get("dept_name") or "").strip()
    if (not school or not major or line_type not in {"dept_line", "school_line"}
            or (line_type == "dept_line" and (not department or row.get("multi_line")))):
        return None
    try:
        year = int(row["year"])
    except (KeyError, TypeError, ValueError):
        return None
    return (school, year, str(major), line_type, department,
            str(row.get("study_mode") or ""), str(row.get("direction") or ""),
            str(row.get("special_plan") or ""), str(row.get("subject_combo") or ""))


def arbitrate_authority_conflict(
    sql_rows: list[dict] | None,
    fts_chunks: list[dict] | None,
) -> dict:
    """Compare a single official score against observed rows with the same scope."""
    observed = [r for r in sql_rows or []
                if str(r.get("value_status") or "observed").lower() == "observed"
                and (r.get("yuanxian") is not None or r.get("total") is not None)]
    if not observed:
        return {"status": "no_observed_anchor", "authority": "official_docs" if fts_chunks else "fallback",
                "conflicts": []}

    anchors: dict[tuple, set[int]] = {}
    for r in observed:
        scope = _line_scope(r, source=False)
        if scope is None:
            continue
        value = r.get("yuanxian") if r.get("yuanxian") is not None else r["total"]
        try:
            anchors.setdefault(scope, set()).add(int(value))
        except (TypeError, ValueError):
            continue

    conflicts = []
    compared: set[tuple] = set()
    for c in fts_chunks or []:
        url = str(c.get("url") or "")
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            continue
        if not host.endswith((".edu.cn", ".ac.cn")):
            continue
        scope = _line_scope(c, source=True)
        if scope not in anchors:
            continue
        text = str(c.get("matched_line") or c.get("matched_child") or c.get("text") or "")
        candidates = {int(m.group(1)) for m in _TOTAL_SCORE_CAND_RE.finditer(text)
                      if 150 <= int(m.group(1)) <= 500}
        if len(candidates) != 1:
            continue
        compared.add(scope)
        candidate = next(iter(candidates))
        for value in sorted(anchors[scope] - {candidate}):
            conflicts.append({"school": scope[0], "year": scope[1], "major_code": scope[2],
                              "line_type": scope[3], "department": scope[4],
                              "observed_value": value, "chunk_value": candidate, "url": url})
    covered = bool(compared) and all(_line_scope(r, source=False) in compared for r in observed)
    if conflicts:
        status = "ambiguous"
    elif covered:
        status = "consistent"
    else:
        status = "unverified"
    return {"status": status, "authority": "observed", "conflicts": conflicts,
            "matched_scopes": len(compared)}
