"""R51: 只读查询路由（healthz / query / schools / search）——从 api.create_app 拆出。

约束：测试会 monkeypatch `kaoyan_agent.api.search_schools / query_school_db / _DB /
get_llm`，所以处理器在**调用时**通过 `_api()` 取模块属性，不能把它们在注册时绑定。
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

from fastapi import Body, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from .. import api_schemas as _schemas, charts, comparability, ro_cache
from ..regions import parse_multi_values
from ..tools import pain_points
from ..tools.db import (
    list_facets as _orig_list_facets,
    query_adjust_radar,
    query_admission_difficulty,
    query_eligibility_rules,
    query_entity_lineage,
    query_faceted_db as _native_query_faceted_db,
    query_retest_unit,
    query_school_db as _orig_query_school_db,
    query_subject_changes,
    search_majors as _orig_search_majors,
    search_schools as _orig_search_schools,
)
from ..tools.fts import fts_search as _orig_fts_search
from ._common import _api

_MANIFEST_PATH = Path(__file__).resolve().parents[3] / "release-manifest.json"
_MANIFEST_CACHE: dict[str, tuple[tuple[int, int, int], bytes, str]] = {}


def _edge_cache_control() -> str:
    """Cloudflare 边缘缓存头（F-04：关闭时真返回 no-store；开启时 s-maxage 区分边缘与浏览器 TTL）。"""
    if (os.environ.get("KAUYAN_EDGE_CACHE_HEADERS", "1").strip().lower()
            in ("0", "false", "off", "no")):
        return "no-store"
    return "public, max-age=60, s-maxage=300, stale-while-revalidate=600, stale-if-error=3600"


def _is_direct_loopback(request: Request) -> bool:
    """True only when TCP peer is loopback AND no proxy forwarding headers are present."""
    if request.headers.get("x-forwarded-for") or request.headers.get("cf-connecting-ip"):
        return False
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "testclient")


def _version_payload_cached() -> tuple[bytes, str]:
    """按 manifest + 三库指纹 + CRAG 配置 hash 缓存，避免换库后长期返回过期版本。"""
    from ..schema import SCHEMA_VERSION
    from .. import slo_guard
    from ..config import data_root_dir
    a = _api()
    cat_path = a._catalog_target() if hasattr(a, "_catalog_target") else Path(
        os.environ.get("KAUYAN_CATALOG_DB") or os.environ.get("KAUYAN_DB")
        or (Path(__file__).resolve().parents[3] / "data" / "catalog.db")
    )
    if not cat_path.is_file():
        alt = cat_path.parent / "system.db"
        if alt.is_file():
            cat_path = alt
    _data_dir = data_root_dir(cat_path)
    fc_path = _data_dir / "forecast.db"
    fts_path = _data_dir / "official_docs_v12.fts.db"
    cfg_sha = slo_guard.crag_config_sha()
    fp = ro_cache.file_fp(_MANIFEST_PATH)
    cache_key = (str(_MANIFEST_PATH), SCHEMA_VERSION, fp, ro_cache.file_fp(cat_path), ro_cache.file_fp(fc_path), ro_cache.file_fp(fts_path), cfg_sha)
    hit = _MANIFEST_CACHE.get(str(_MANIFEST_PATH))
    if hit is not None and hit[0] == cache_key:
        return hit[1], hit[2]
    manifest = {}
    if _MANIFEST_PATH.is_file():
        try:
            manifest = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = {}
    ident = slo_guard.release_identity(cat_path, git_sha=manifest.get("commit"))
    blob = ro_cache.dumps_json({
        "commit": manifest.get("commit"),
        "source_tree_sha256": manifest.get("source_tree_sha256"),
        "dist_tree_sha256": manifest.get("dist_tree_sha256"),
        "db_schema_version": SCHEMA_VERSION,
        "db_versions": ident["db_versions"],
        "crag_config_sha": ident["crag_config_sha"],
        "manifest_present": bool(manifest),
    })
    etag = ro_cache.make_etag(blob)
    _MANIFEST_CACHE[str(_MANIFEST_PATH)] = (cache_key, blob, etag)
    return blob, etag


@functools.lru_cache(maxsize=2048)
def _canon_school_name_cached(name: str) -> str:
    from .. import _alias
    from ..graph_text import _alias_hits
    hits = _alias_hits(name, _alias.iter_school_names_sorted())
    return hits[0] if len(hits) == 1 else name


def _canon_school_name(name: str | None) -> str | None:
    """O0（PLAN-KAOYAN-OPT-ROADMAP-20261201-02）：直查入口别名归一（LRU 缓存加速）。"""
    if not name:
        return name
    return _canon_school_name_cached(name)


def _qp_int(qp, name: str, default: int | None = None, *,
            ge: int | None = None, le: int | None = None) -> int | None:
    raw = qp.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise HTTPException(status_code=422, detail=[{"loc": ["query", name], "msg": "Input should be a valid integer"}])
    if ge is not None and v < ge:
        raise HTTPException(status_code=422, detail=[{"loc": ["query", name], "msg": f"Input should be greater than or equal to {ge}"}])
    if le is not None and v > le:
        raise HTTPException(status_code=422, detail=[{"loc": ["query", name], "msg": f"Input should be less than or equal to {le}"}])
    return v


def _qp_float(qp, name: str) -> float | None:
    raw = qp.get(name)
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        raise HTTPException(status_code=422, detail=[{"loc": ["query", name], "msg": "Input should be a valid number"}])


def _qp_bool(qp, name: str, default: bool = True) -> bool:
    raw = qp.get(name)
    if raw is None or raw == "":
        return default
    lo = raw.strip().lower()
    if lo in ("1", "true", "yes", "on"):
        return True
    if lo in ("0", "false", "no", "off"):
        return False
    raise HTTPException(status_code=422, detail=[{"loc": ["query", name], "msg": "Input should be a valid boolean"}])


def register_read_routes(app, limiter) -> None:
    @app.get("/api/version", response_model=_schemas.VersionResp)
    async def version(request: Request):
        """发布版本：只暴露非敏感构建溯源，按文件指纹内存缓存并支持 ETag/304。"""
        blob, etag = _version_payload_cached()
        return ro_cache.json_cached_response(
            request, blob, etag,
            cache_control="public, max-age=300, stale-while-revalidate=600",
        )

    _probe_cache_ttl = 5.0
    _readyz_cache: dict = {"ts": 0.0, "ok": False, "payload": None}
    _readyz_lock = asyncio.Lock()
    _healthz_cache: dict = {"ts": 0.0, "payload": None}
    _healthz_lock = asyncio.Lock()

    @app.get("/api/readyz", response_model=_schemas.ReadyzResp)
    async def readyz(request: Request):
        """Enterprise deep readiness probe with 5s TTL + singleflight cache."""
        from fastapi.responses import JSONResponse
        from .. import slo_guard
        use_cache = not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        now = time.monotonic()
        if use_cache and _readyz_cache["payload"] is not None and (now - _readyz_cache["ts"]) < _probe_cache_ttl:
            ok, payload = _readyz_cache["ok"], _readyz_cache["payload"]
        else:
            async with _readyz_lock:
                now = time.monotonic()
                if use_cache and _readyz_cache["payload"] is not None and (now - _readyz_cache["ts"]) < _probe_cache_ttl:
                    ok, payload = _readyz_cache["ok"], _readyz_cache["payload"]
                else:
                    a = _api()
                    cat = a._catalog_target() if hasattr(a, "_catalog_target") else a._DB
                    rt = a._runtime_target() if hasattr(a, "_runtime_target") else cat
                    eph = a._ephemeral_target() if hasattr(a, "_ephemeral_target") else cat
                    emb_url = os.environ.get("KAUYAN_QWEN3_EMB_URL", "").strip()
                    probe_url = f"{emb_url.rstrip('/')}/health" if emb_url else None
                    ok, payload = await run_in_threadpool(
                        lambda: slo_guard.check_readiness(cat, rt, eph, emb_probe_url=probe_url)
                    )
                    if use_cache:
                        _readyz_cache["ts"] = time.monotonic()
                        _readyz_cache["ok"] = ok
                        _readyz_cache["payload"] = payload
        if not _is_direct_loopback(request):
            return JSONResponse({"status": payload["status"]}, status_code=200 if ok else 503)
        return JSONResponse(payload, status_code=200 if ok else 503)

    def _compute_healthz():
        a = _api()
        cat = a._catalog_target() if hasattr(a, "_catalog_target") else a._DB
        db_ok = cat.exists()
        chunks = meta = 0
        if db_ok:
            from ..config import data_root_dir
            fts = None
            for cand in (data_root_dir(cat) / "official_docs_v12.fts.db", cat.with_suffix(".fts.db")):
                if cand.is_file():
                    fts = cand
                    break
            if fts is not None and fts.exists():
                try:
                    con = sqlite3.connect(f"file:{fts.as_posix()}?mode=ro", uri=True)
                    try:
                        mrow = con.execute(
                            "SELECT value FROM meta WHERE key='n_rows'"
                        ).fetchone()
                        if mrow and str(mrow[0]).isdigit():
                            chunks = meta = int(mrow[0])
                        else:
                            chunks = con.execute(
                                "SELECT count(*) FROM chunks").fetchone()[0]
                            has_cm = con.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table'"
                                " AND name='chunks_meta'"
                            ).fetchone()
                            meta = (
                                con.execute("SELECT count(*) FROM chunks_meta").fetchone()[0]
                                if has_cm
                                else chunks
                            )
                    finally:
                        con.close()
                except sqlite3.Error:
                    pass
        llm = a.get_llm()
        chans = getattr(llm, "channels", []) or []
        mode = "split" if getattr(a, "is_split_mode", lambda: False)() else "single"
        return {"status": "ok", "db": db_ok, "db_mode": mode, "chunks": chunks,
                "chunks_meta": meta, "source_files": meta,
                "llm": bool(chans), "llm_channels": len(chans)}

    @app.get("/api/healthz", response_model=_schemas.HealthzResp)
    async def healthz():
        use_cache = not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        now = time.monotonic()
        if use_cache and _healthz_cache["payload"] is not None and (now - _healthz_cache["ts"]) < _probe_cache_ttl:
            return _healthz_cache["payload"]
        async with _healthz_lock:
            now = time.monotonic()
            if use_cache and _healthz_cache["payload"] is not None and (now - _healthz_cache["ts"]) < _probe_cache_ttl:
                return _healthz_cache["payload"]
            payload = await run_in_threadpool(_compute_healthz)
            if use_cache:
                _healthz_cache["ts"] = time.monotonic()
                _healthz_cache["payload"] = payload
            return payload

    @app.get("/api/facets", response_model=_schemas.FacetsResp)
    @limiter.limit(os.environ.get("KAUYAN_FACETS_LIMIT", "60/minute"))
    async def facets(request: Request):
        """直查与筛选器元数据（大区/省份/AB区/层级/专业大类/年份区间）。"""
        a = _api()
        cat = a._catalog_target() if hasattr(a, "_catalog_target") else a._DB
        can_cache = ro_cache.cache_enabled() and (a.list_facets is _orig_list_facets)
        if can_cache:
            ck = ("facets", str(cat), ro_cache.file_fp(cat))
            hit = ro_cache.FACETS_CACHE.get(ck)
            if hit is None:
                async def _load_facets():
                    again = ro_cache.FACETS_CACHE.get(ck)
                    if again is not None:
                        return again
                    data = await run_in_threadpool(a.list_facets, cat)
                    return ro_cache.FACETS_CACHE.set(ck, data)
                hit = await ro_cache.FLIGHT.do(ck, _load_facets)
            return ro_cache.json_cached_response(
                request, hit[0], hit[1],
                cache_control=_edge_cache_control(),
            )
        return await run_in_threadpool(a.list_facets, cat)

    @app.head("/api/facets", include_in_schema=False)
    @limiter.limit(os.environ.get("KAUYAN_FACETS_LIMIT", "60/minute"))
    async def facets_head(request: Request):
        resp = await facets(request)
        if isinstance(resp, Response):
            hdrs = {k: v for k, v in resp.headers.items() if k.lower() != "content-length"}
            return Response(status_code=resp.status_code, headers=hdrs)
        return Response(status_code=200, headers={"Cache-Control": _edge_cache_control()})

    @app.get("/api/query")
    @limiter.limit(os.environ.get("KAUYAN_QUERY_LIMIT", "30/minute"))
    async def query(request: Request):
        """结构化多维直查面板（直接解析 query_params 避开 FastAPI 29 参数反射开销）。"""
        qp = request.query_params
        school = qp.get("school")
        schools = qp.get("schools")
        major_code = qp.get("major_code")
        major_category = qp.get("major_category")
        major_keyword = qp.get("major_keyword")
        region = qp.get("region")
        province = qp.get("province")
        province_area = qp.get("province_area")
        tier = qp.get("tier")
        school_type = qp.get("school_type")
        study_mode = qp.get("study_mode")
        duration = qp.get("duration")
        duration_min = _qp_float(qp, "duration_min")
        duration_max = _qp_float(qp, "duration_max")
        tuition_min = _qp_int(qp, "tuition_min")
        tuition_max = _qp_int(qp, "tuition_max")
        score_min = _qp_int(qp, "score_min")
        score_max = _qp_int(qp, "score_max")
        w_min = _qp_int(qp, "w_min")
        w_max = _qp_int(qp, "w_max")
        subject_term = qp.get("subject_term")
        year = _qp_int(qp, "year")
        year_from = _qp_int(qp, "year_from")
        year_to = _qp_int(qp, "year_to")
        first_year_min = _qp_int(qp, "first_year_min")
        first_year_max = _qp_int(qp, "first_year_max")
        latest_only = _qp_bool(qp, "latest_only", True)
        limit = _qp_int(qp, "limit", 50, ge=1, le=200) or 50
        offset = _qp_int(qp, "offset", 0, ge=0, le=2000) or 0
        """结构化多维直查面板（FEAT-20261125-01 + FACETS2：多选地区/学校/区域/大类 + 培养方式/年制/学费）。

        - 仅有单一 (school, major_code, year, year_from, year_to) 且 school 非空时走既有
          query_school_db 路径（保持全部测试补丁面）；
        - 任意多维/多选筛选或省略 school 时走 query_faceted_db；
        - 全部筛选条件为空时返回 400（防无条件全表扫描）。"""
        if year is not None and not 1990 <= int(year) <= 2100:
            raise HTTPException(status_code=400, detail="year 超出合理范围")
        s_clean = (school or "").strip() or None
        s_clean = _canon_school_name(s_clean)
        schools_list = parse_multi_values(schools) if schools else None
        if schools_list:
            schools_list = [_canon_school_name(s) for s in schools_list]
        has_multi_school = bool(schools_list) or (
            bool(s_clean) and any(sep in str(s_clean) for sep in (",", "，", "、", ";", "；"))
        )
        has_new_facets = any([
            has_multi_school,
            major_category, major_keyword, region, province, province_area,
            tier, school_type, study_mode, duration,
            duration_min is not None, duration_max is not None,
            tuition_min is not None, tuition_max is not None,
            score_min is not None, score_max is not None,
            w_min is not None, w_max is not None, subject_term,
            first_year_min is not None, first_year_max is not None,
        ])
        has_any = bool(
            s_clean or major_code or year is not None or year_from is not None
            or year_to is not None or has_new_facets
        )
        if not has_any:
            raise HTTPException(status_code=400, detail="参数非法：请至少提供一个筛选条件")
        a = _api()
        cat_db = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
        can_cache = (
            ro_cache.cache_enabled()
            and (a.query_school_db is _orig_query_school_db)
            and (a.query_faceted_db is _native_query_faceted_db)
        )
        ck = None
        if can_cache:
            ck = (
                str(cat_db), ro_cache.file_fp(cat_db),
                s_clean, tuple(schools_list) if schools_list else None,
                major_code, major_category, major_keyword,
                region, province, province_area, tier, school_type,
                study_mode, duration, duration_min, duration_max,
                tuition_min, tuition_max, score_min, score_max,
                w_min, w_max, subject_term, year, year_from, year_to,
                first_year_min, first_year_max, latest_only, limit, offset,
            )
            hit = ro_cache.QUERY_CACHE.get(ck)
            if hit is not None:
                return ro_cache.json_cached_response(
                    request, hit[0], hit[1],
                    cache_control="public, max-age=60, stale-while-revalidate=300",
                )

        def _exec_query() -> dict:
            if s_clean and not has_new_facets:
                kwargs = {}
                if year is None and (year_from is not None or year_to is not None):
                    kwargs = {"year_from": year_from, "year_to": year_to}
                out_local = a.query_school_db(s_clean, major_code, year, **kwargs)
                if (major_code and not out_local.get("rows")
                        and len(str(major_code)) <= 4):
                    out_local = a.query_school_db(s_clean, None, year,
                                                  major_prefixes=[str(major_code)],
                                                  **kwargs)
                if "error" not in out_local:
                    comparability.annotate_comparability(out_local.get("rows") or [])
                    try:  # 3.2' 痛点块（PLAN-KAOYAN-PAINPTS-20261129-01）：
                        # 附加性信息 fail-open，绝不影响直查主功能
                        out_local["pain_points"] = pain_points.pain_points_block(
                            s_clean, year=year, major_code=major_code,
                            db_path=cat_db)
                    except Exception:
                        logging.getLogger("kaoyan").warning(
                            "pain_points failed", exc_info=True)
                return out_local
            return a.query_faceted_db(
                school=None if has_multi_school and schools_list else s_clean,
                schools=schools_list,
                major_code=major_code,
                major_category=major_category,
                major_keyword=major_keyword,
                region=region,
                province=province,
                province_area=province_area,
                tier=tier,
                school_type=school_type,
                study_mode=study_mode,
                duration_years=duration,
                duration_min=duration_min,
                duration_max=duration_max,
                tuition_min=tuition_min,
                tuition_max=tuition_max,
                score_min=score_min,
                score_max=score_max,
                w_min=w_min,
                w_max=w_max,
                subject_term=subject_term,
                year=year,
                year_from=year_from,
                year_to=year_to,
                first_year_min=first_year_min,
                first_year_max=first_year_max,
                latest_only=latest_only,
                limit=limit,
                offset=offset,
            )

        def _exec_query_or_raise() -> dict:
            try:
                out = _exec_query()
            except (ValueError, OverflowError):
                logging.getLogger("kaoyan").warning("query 参数非法", exc_info=True)
                raise HTTPException(status_code=400, detail="参数非法：请检查专业代码与年份")
            if "error" in out:
                logging.getLogger("kaoyan").warning("query failed: %s", out["error"])
                if out["error"] in ("unknown_subject", "unknown_code", "code_ambiguous"):
                    return {
                        "school": school, "major_code": major_code, "year": year,
                        "rows": [], "count": 0, "total": 0, "n_schools": 0,
                        "subject_error": out["error"],
                        "error_names": out.get("error_names") or [],
                        "major_name_hits": out.get("major_name_hits") or [],
                    }
                raise HTTPException(status_code=400, detail="查询失败，请检查参数")
            rows = out.get("rows") or []
            return {
                "school": s_clean if s_clean is not None else school, "major_code": major_code, "year": year,
                "rows": rows, "count": len(rows),
                "total": out.get("total", len(rows)),
                "n_schools": out.get("n_schools", len({r.get("school") for r in rows})),
                "mode": out.get("mode", "score"),
                "first_year_note": out.get("first_year_note"),
                "pain_points": out.get("pain_points"),
            }

        def _attach_rev_headers(resp):
            expose = os.environ.get("KAUYAN_EXPOSE_REV_HEADERS", "0").strip().lower() in ("1", "true", "yes", "on")
            if not (expose or _is_direct_loopback(request)):
                return resp
            try:
                from ..config import release_rev_of
                if cat_db is not None:
                    cp = Path(cat_db)
                    fp = cp.with_name(cp.stem + ".fts.db")
                    c_rev = release_rev_of(os.path.realpath(str(cp))) or ""
                    f_rev = release_rev_of(os.path.realpath(str(fp))) or ""
                    if c_rev:
                        resp.headers["X-Catalog-Rev"] = c_rev
                    if f_rev:
                        resp.headers["X-Fts-Rev"] = f_rev
            except Exception:
                pass
            return resp

        if ck is not None:
            async def _load_query():
                again = ro_cache.QUERY_CACHE.get(ck)
                if again is not None:
                    return again
                resp_local = await run_in_threadpool(_exec_query_or_raise)
                return ro_cache.QUERY_CACHE.set(ck, resp_local)
            blob, etag = await ro_cache.FLIGHT.do(("query", ck), _load_query)
            return _attach_rev_headers(ro_cache.json_cached_response(
                request, blob, etag,
                cache_control="public, max-age=60, stale-while-revalidate=300",
            ))
        from fastapi.responses import JSONResponse as _JR
        return _attach_rev_headers(_JR(await run_in_threadpool(_exec_query_or_raise)))

    @app.post("/api/compare")
    @limiter.limit("30/minute")
    def compare(request: Request, payload: dict = Body(...)):
        """勾选多条院校专业进行可比性分组对比（11408/22408/自命题分组 + 跨科目差异标注）。"""
        a = _api()
        items = payload.get("items") if isinstance(payload, dict) else None
        cross_req = bool((payload or {}).get("cross_subject")) if isinstance(payload, dict) else False
        rows: list[dict] = []
        if isinstance(items, list) and items:
            seen: set[tuple[str, str, str]] = set()
            deduped: list[dict] = []
            for it in items[:20]:
                if not isinstance(it, dict):
                    continue
                sc = str(it.get("school") or "").strip()
                mc = str(it.get("major_code") or "").strip() or None
                yr = it.get("year")
                if not sc:
                    continue
                k = (sc, mc or "", str(yr or ""))
                if k in seen:
                    continue
                seen.add(k)
                deduped.append(it)
            if (
                deduped
                and getattr(a, "query_faceted_db", None) is _native_query_faceted_db
                and callable(getattr(a, "compare_programs_db", None))
            ):
                cmp_db = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
                rows = a.compare_programs_db(deduped, db_path=cmp_db)
            else:
                for it in deduped:
                    sc = str(it.get("school") or "").strip()
                    mc = str(it.get("major_code") or "").strip() or None
                    yr = it.get("year")
                    res = a.query_faceted_db(
                        school=sc, major_code=mc,
                        year=int(yr) if yr is not None and str(yr).isdigit() else None,
                        latest_only=True, limit=10,
                    )
                    rs = res.get("rows") or []
                    if rs:
                        rows.extend(rs)
                    elif isinstance(it.get("yuanxian"), (int, float)) or it.get("subjects"):
                        from ..tools.db_compare import _sanitize_user_compare_item
                        rows.append(_sanitize_user_compare_item(it, sc, mc))
        else:
            raise HTTPException(status_code=400, detail="请至少选择 1 条记录进行对比")

        grouped = comparability.group_for_comparison(rows, cross_subject_requested=cross_req)
        ch = [c for c in [charts.auto_chart(rows)] if c]
        return {
            "groups": [
                {
                    "key": g["key"],
                    "label": g["label"],
                    "n_programs": g["n_programs"],
                    "comparable": g["comparable"],
                    "items": g["items"],
                }
                for g in grouped["groups"]
            ],
            "diff_annotations": grouped["diff_annotations"],
            "comparable_pairs": grouped["comparable_pairs"],
            "markdown_summary": grouped["markdown_summary"],
            "charts": ch,
            "count": len(rows),
        }

    @app.get("/api/schools", response_model=_schemas.SchoolsResp)
    @limiter.limit(os.environ.get("KAUYAN_READ_LIMIT", "60/minute"))
    async def schools(request: Request,
                      prefix: str = Query(..., min_length=1, max_length=20)):
        """校名自动补全（LIKE 模糊，SingleFlight + LRU 字节缓存与 ETag）。"""
        a = _api()
        can_cache = ro_cache.cache_enabled() and (a.search_schools is _orig_search_schools)

        def _compute() -> dict:
            out = a.search_schools(prefix)
            if "error" in out:
                logging.getLogger("kaoyan").warning("schools failed: %s", out["error"])
                raise HTTPException(status_code=400, detail="查询失败，请检查参数")
            return {"prefix": prefix, "matches": out["matches"]}

        if can_cache:
            cat = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
            ck = ("schools", str(cat), ro_cache.file_fp(cat), prefix)
            hit = ro_cache.AUTOCOMPLETE_CACHE.get(ck)
            if hit is None:
                async def _load():
                    again = ro_cache.AUTOCOMPLETE_CACHE.get(ck)
                    if again is not None:
                        return again
                    return ro_cache.AUTOCOMPLETE_CACHE.set(ck, await run_in_threadpool(_compute))
                hit = await ro_cache.FLIGHT.do(ck, _load)
            return ro_cache.json_cached_response(
                request, hit[0], hit[1],
                cache_control=_edge_cache_control(),
            )
        return await run_in_threadpool(_compute)

    @app.get("/api/majors", response_model=_schemas.MajorsResp)
    @limiter.limit(os.environ.get("KAUYAN_READ_LIMIT", "60/minute"))
    async def majors(request: Request,
                     prefix: str = Query(..., min_length=1, max_length=20)):
        """专业码/名称补全（dim_major 内存缓存 + SingleFlight + LRU 字节缓存）。"""
        a = _api()
        can_cache = ro_cache.cache_enabled() and (a.search_majors is _orig_search_majors)

        def _compute() -> dict:
            out = a.search_majors(prefix)
            if "error" in out:
                logging.getLogger("kaoyan").warning("majors failed: %s", out["error"])
                raise HTTPException(status_code=400, detail="查询失败，请检查参数")
            return {"prefix": prefix, "matches": out["matches"]}

        if can_cache:
            cat = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
            ck = ("majors", str(cat), ro_cache.file_fp(cat), prefix)
            hit = ro_cache.AUTOCOMPLETE_CACHE.get(ck)
            if hit is None:
                async def _load():
                    again = ro_cache.AUTOCOMPLETE_CACHE.get(ck)
                    if again is not None:
                        return again
                    return ro_cache.AUTOCOMPLETE_CACHE.set(ck, await run_in_threadpool(_compute))
                hit = await ro_cache.FLIGHT.do(ck, _load)
            return ro_cache.json_cached_response(
                request, hit[0], hit[1],
                cache_control=_edge_cache_control(),
            )
        return await run_in_threadpool(_compute)

    @app.get("/api/search", response_model=_schemas.SearchResp)
    @limiter.limit(os.environ.get("KAUYAN_SEARCH_LIMIT", "30/minute"))
    async def search(request: Request, school: str = Query(...),
                     year: int | None = Query(None),
                     q: str = Query(...)):
        # R2 P2-1：q 限长——jieba 分词 CPU 随长度线性放大，公开端点 200 字
        # 覆盖全部合法检索词；school 同步限长（超长校名无意义）。
        if len(q) > 200:
            raise HTTPException(status_code=400, detail="q 过长（上限 200 字）")
        if len(school) > 100:
            raise HTTPException(status_code=400, detail="school 过长")
        if year is not None and not 1990 <= int(year) <= 2100:
            raise HTTPException(status_code=400, detail="year 超出合理范围")
        a = _api()
        can_cache = ro_cache.cache_enabled() and (a.fts_search is _orig_fts_search)

        def _compute() -> dict:
            try:
                out = a.fts_search(school, year, q)
            except (ValueError, OverflowError):
                logging.getLogger("kaoyan").warning("search 参数非法", exc_info=True)
                raise HTTPException(status_code=400, detail="参数非法：请检查检索参数")
            if "error" in out:
                logging.getLogger("kaoyan").warning("search failed: %s", out["error"])
                raise HTTPException(status_code=400, detail="检索失败，请稍后重试")
            return _sanitize_search(out)

        if can_cache:
            cat = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
            ck = ("search", str(cat), ro_cache.file_fp(cat), school, year, q)
            hit = ro_cache.SEARCH_CACHE.get(ck)
            if hit is None:
                async def _load():
                    again = ro_cache.SEARCH_CACHE.get(ck)
                    if again is not None:
                        return again
                    return ro_cache.SEARCH_CACHE.set(ck, await run_in_threadpool(_compute))
                hit = await ro_cache.FLIGHT.do(ck, _load)
            return ro_cache.json_cached_response(
                request, hit[0], hit[1],
                cache_control="public, max-age=60, stale-while-revalidate=300",
            )
        return await run_in_threadpool(_compute)

    def _flag(k: str) -> bool:
        return os.environ.get(k, "0").strip().lower() in ("1", "true", "yes", "on")

    @app.get("/api/features", response_model=_schemas.FeaturesResp)
    async def features(request: Request):
        """R2-F 只读产品开关下发（全部默认 false；不修改 /api/auth/config 既有 schema）。"""
        blob = ro_cache.dumps_json({
            "forecast_api": _flag("KY_FORECAST_API"),
            "ui_simulator": _flag("KY_UI_SIMULATOR"),
            "ui_compare_share": _flag("KY_UI_COMPARE_SHARE"),
            "ui_chips": _flag("KY_UI_CHIPS"),
            "ui_changes_elig": _flag("KY_UI_CHANGES_ELIG"),
            "ui_adjust_radar": _flag("KY_UI_ADJUST_RADAR"),
            "ui_calendar": _flag("KY_UI_CALENDAR"),
        })
        return ro_cache.json_cached_response(
            request, blob, ro_cache.make_etag(blob),
            cache_control="public, max-age=60, stale-while-revalidate=300",
        )

    @app.get("/api/program-detail")
    @limiter.limit(os.environ.get("KAUYAN_DETAIL_LIMIT", "30/minute"))
    async def program_detail(
        request: Request,
        school: str = Query(..., min_length=1, max_length=80),
        major_code: str | None = Query(None, max_length=16),
        year: int | None = Query(None, ge=1990, le=2100),
    ):
        """R2-F.1 复试模拟与录取分布详情只读聚合（SingleFlight + 字节 LRU 缓存 + ETag）。"""
        a = _api()
        cat_db = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
        canon = _canon_school_name(school) or school

        def _compute() -> dict:
            ad = query_admission_difficulty(canon, major_code=major_code, year=year, limit=20, db_path=cat_db)
            rt = query_retest_unit(canon, major_code=major_code, year=year, limit=20, db_path=cat_db)
            return {
                "school": canon,
                "major_code": major_code,
                "admission": ad.get("rows") or [],
                "retest": rt.get("rows") or [],
            }

        if ro_cache.cache_enabled():
            ck = ("program_detail", str(cat_db), ro_cache.file_fp(cat_db), canon, major_code, year)
            hit = ro_cache.DETAIL_CACHE.get(ck)
            if hit is None:
                async def _load():
                    again = ro_cache.DETAIL_CACHE.get(ck)
                    if again is not None:
                        return again
                    return ro_cache.DETAIL_CACHE.set(ck, await run_in_threadpool(_compute))
                hit = await ro_cache.FLIGHT.do(ck, _load)
            return ro_cache.json_cached_response(
                request, hit[0], hit[1],
                cache_control="public, max-age=120, stale-while-revalidate=300",
            )
        return await run_in_threadpool(_compute)

    @app.get("/api/subject-changes")
    @limiter.limit(os.environ.get("KAUYAN_DETAIL_LIMIT", "30/minute"))
    async def subject_changes_api(
        request: Request,
        school: str | None = Query(None, max_length=80),
        major_code: str | None = Query(None, max_length=16),
        to_year: int | None = Query(None, ge=2018, le=2030),
        change_type: str | None = Query(None, max_length=40),
        limit: int = Query(40, ge=1, le=120),
    ):
        """R2-F.4 改考脉冲与院校/专业沿革时间轴只读查询（SingleFlight + 字节 LRU 缓存 + ETag）。"""
        a = _api()
        cat_db = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
        canon = _canon_school_name(school) if school else None

        def _compute() -> dict:
            sc = query_subject_changes(
                school=canon, major_code=major_code, to_year=to_year,
                change_type=change_type, limit=limit, db_path=cat_db,
            )
            lin = query_entity_lineage(
                school=canon, major_code=major_code, limit=limit, db_path=cat_db,
            )
            return {
                "changes": sc.get("rows") or [],
                "lineage": lin.get("rows") or [],
                "lineage_available": bool(lin.get("available")),
            }

        if ro_cache.cache_enabled():
            ck = ("subject_changes", str(cat_db), ro_cache.file_fp(cat_db), canon, major_code, to_year, change_type, limit)
            hit = ro_cache.DETAIL_CACHE.get(ck)
            if hit is None:
                async def _load():
                    again = ro_cache.DETAIL_CACHE.get(ck)
                    if again is not None:
                        return again
                    return ro_cache.DETAIL_CACHE.set(ck, await run_in_threadpool(_compute))
                hit = await ro_cache.FLIGHT.do(ck, _load)
            return ro_cache.json_cached_response(
                request, hit[0], hit[1],
                cache_control="public, max-age=120, stale-while-revalidate=300",
            )
        return await run_in_threadpool(_compute)

    @app.get("/api/eligibility")
    @limiter.limit(os.environ.get("KAUYAN_DETAIL_LIMIT", "30/minute"))
    async def eligibility_api(
        request: Request,
        school: str | None = Query(None, max_length=80),
        major_code: str | None = Query(None, max_length=16),
        year: int | None = Query(None, ge=2018, le=2030),
        equivalent_ok: bool | None = Query(None),
        cross_major_ok: bool | None = Query(None),
        limit: int = Query(60, ge=1, le=120),
    ):
        """R2-F.4 报考资格规则只读过滤（SingleFlight + 字节 LRU 缓存 + ETag）。"""
        a = _api()
        cat_db = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
        canon = _canon_school_name(school) if school else None

        def _compute() -> dict:
            return query_eligibility_rules(
                school=canon, major_code=major_code, year=year,
                equivalent_ok=equivalent_ok, cross_major_ok=cross_major_ok,
                limit=limit, db_path=cat_db,
            )

        if ro_cache.cache_enabled():
            ck = ("eligibility", str(cat_db), ro_cache.file_fp(cat_db), canon, major_code, year, equivalent_ok, cross_major_ok, limit)
            hit = ro_cache.DETAIL_CACHE.get(ck)
            if hit is None:
                async def _load():
                    again = ro_cache.DETAIL_CACHE.get(ck)
                    if again is not None:
                        return again
                    return ro_cache.DETAIL_CACHE.set(ck, await run_in_threadpool(_compute))
                hit = await ro_cache.FLIGHT.do(ck, _load)
            return ro_cache.json_cached_response(
                request, hit[0], hit[1],
                cache_control="public, max-age=120, stale-while-revalidate=300",
            )
        return await run_in_threadpool(_compute)

    @app.get("/api/adjust-radar")
    @limiter.limit(os.environ.get("KAUYAN_DETAIL_LIMIT", "30/minute"))
    async def adjust_radar_api(
        request: Request,
        school: str | None = Query(None, max_length=80),
        major_code: str | None = Query(None, max_length=16),
        subject_scheme: str | None = Query(None, max_length=32),
        limit: int = Query(60, ge=1, le=120),
    ):
        """R2-F.5 调剂风向与一志愿保护只读雷达（SingleFlight + 字节 LRU 缓存 + ETag）。"""
        a = _api()
        cat_db = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
        canon = _canon_school_name(school) if school else None

        def _compute() -> dict:
            return query_adjust_radar(
                school=canon, major_code=major_code, subject_scheme=subject_scheme,
                limit=limit, db_path=cat_db,
            )

        if ro_cache.cache_enabled():
            ck = ("adjust_radar", str(cat_db), ro_cache.file_fp(cat_db), canon, major_code, subject_scheme, limit)
            hit = ro_cache.DETAIL_CACHE.get(ck)
            if hit is None:
                async def _load():
                    again = ro_cache.DETAIL_CACHE.get(ck)
                    if again is not None:
                        return again
                    return ro_cache.DETAIL_CACHE.set(ck, await run_in_threadpool(_compute))
                hit = await ro_cache.FLIGHT.do(ck, _load)
            return ro_cache.json_cached_response(
                request, hit[0], hit[1],
                cache_control="public, max-age=120, stale-while-revalidate=300",
            )
        return await run_in_threadpool(_compute)

    @app.get("/api/substitutes")
    @limiter.limit(os.environ.get("KAUYAN_DETAIL_LIMIT", "30/minute"))
    async def substitutes_api(
        request: Request,
        major_code: str = Query(..., min_length=4, max_length=16),
        school: str | None = Query(None, max_length=80),
        subject_codes: str | None = Query(None, max_length=64),
        region: str | None = Query(None, max_length=4),
        limit: int = Query(12, ge=1, le=30),
    ):
        """W2-1 同初试科目平替与低波动备选院校推荐（复用 _connect_ro 连接池 + SingleFlight + 字节 LRU）。"""
        a = _api()
        cat_db = a._catalog_target() if hasattr(a, "_catalog_target") else getattr(a, "_DB", None)
        cat_p = Path(cat_db) if cat_db else None
        if not cat_p or not cat_p.is_file():
            return {"items": [], "subject_codes": subject_codes or "", "available": False}
        canon = _canon_school_name(school) if school else None
        mc = major_code.strip()[:12]
        prefix4 = mc[:4]
        sc_filter = (subject_codes or "").strip()
        reg = (region or "").strip().upper()

        def _compute() -> dict:
            from ..tools.db_conn import _close_ro, _connect_ro
            con = _connect_ro(cat_p)
            sc_eff = sc_filter
            key_code = ""
            try:
                if not sc_eff and canon:
                    row_sc = con.execute(
                        "SELECT fp.exam_subject_codes FROM fact_plan_2027 fp"
                        " JOIN dim_school s ON s.university_id = fp.university_id"
                        " WHERE s.name = ? AND fp.major_code = ?"
                        " AND COALESCE(fp.exam_subject_codes, '') <> ''"
                        " LIMIT 1",
                        (canon, mc),
                    ).fetchone()
                    if row_sc:
                        sc_eff = str(row_sc["exam_subject_codes"] or "").strip()

                sc_tokens = {t.strip() for t in re.split(r"[,;/\s]+", sc_eff) if t.strip()}
                for tok in ("408", "396", "199", "301", "302", "303"):
                    if tok in sc_tokens:
                        key_code = tok
                        break

                where = ["(fp.major_code = ? OR fp.major_code LIKE ?)"]
                args: list = [mc, f"{prefix4}%"]
                if canon:
                    where.append("s.name <> ?")
                    args.append(canon)
                if sc_eff:
                    if key_code:
                        where.append("(fp.exam_subject_codes = ? OR (',' || REPLACE(COALESCE(fp.exam_subject_codes,''), ' ', '') || ',') LIKE ?)")
                        args.extend([sc_eff, f"%,{key_code},%"])
                    else:
                        where.append("fp.exam_subject_codes = ?")
                        args.append(sc_eff)
                if reg in ("A", "B"):
                    where.append("UPPER(COALESCE(s.province_area, '')) = ?")
                    args.append(reg)

                sql = (
                    "SELECT s.name AS school, s.province, s.province_area AS region,"
                    " s.is_985, s.is_211, s.is_dycl,"
                    " fp.major_code, MAX(fp.major_name) AS major_name,"
                    " MAX(fp.exam_subject_codes) AS exam_subject_codes,"
                    " SUM(COALESCE(fp.plan_count, 0)) AS plan_count_2027,"
                    " SUM(COALESCE(fp.exempt_count, 0)) AS exempt_count_2027,"
                    " SUM(COALESCE(fp.total_plan_count, COALESCE(fp.plan_count, 0) + COALESCE(fp.exempt_count, 0))) AS total_plan_2027,"
                    " MAX(fp.source_url) AS source_url"
                    " FROM fact_plan_2027 fp"
                    " JOIN dim_school s ON s.university_id = fp.university_id"
                    f" WHERE {' AND '.join(where)}"
                    " GROUP BY s.university_id, fp.major_code"
                    " ORDER BY CASE WHEN fp.major_code = ? THEN 0 ELSE 1 END,"
                    "  s.is_985 DESC, s.is_211 DESC, s.is_dycl DESC, plan_count_2027 DESC"
                    " LIMIT ?"
                )
                args.extend([mc, int(limit) * 2])
                raw_items = [dict(r) for r in con.execute(sql, args).fetchall()]
                if raw_items:
                    schs = sorted({it["school"] for it in raw_items})
                    ph = ",".join("?" * len(schs))
                    adm_rows = con.execute(
                        "SELECT university_name, major_code, year, retest_ratio, admitted_avg, retest_line"
                        " FROM mv_admission_difficulty"
                        f" WHERE university_name IN ({ph}) AND major_code LIKE ?"
                        " ORDER BY year DESC",
                        (*schs, f"{prefix4}%"),
                    ).fetchall()
                    adm_map: dict[tuple[str, str], dict] = {}
                    for ar in adm_rows:
                        k = (str(ar["university_name"]), str(ar["major_code"]))
                        if k not in adm_map:
                            adm_map[k] = dict(ar)
                    for it in raw_items:
                        ar = adm_map.get((it["school"], it["major_code"])) or {}
                        it["latest_year"] = ar.get("year")
                        it["retest_ratio"] = ar.get("retest_ratio")
                        it["admitted_avg"] = ar.get("admitted_avg")
                        it["retest_line"] = ar.get("retest_line")
                        tot_pc = it.get("total_plan_2027") or it.get("plan_count_2027") or 0
                        ex = it.get("exempt_count_2027") or 0
                        it["exempt_ratio"] = round(min(1.0, ex / tot_pc), 3) if tot_pc > 0 else None
            except sqlite3.Error:
                raw_items = []
            finally:
                _close_ro(con, cat_p)

            try:
                from ..forecast.query import query_forecast_batch
                fc_map = query_forecast_batch([(it["school"], it["major_code"]) for it in raw_items])
                for it in raw_items:
                    fc = fc_map.get((it["school"], it["major_code"]))
                    if fc:
                        it["qualitative_signal"] = fc.get("qualitative_signal")
                        it["raw_q50_ref"] = fc.get("raw_q50_ref")
            except Exception:
                pass

            return {
                "available": True,
                "source_school": canon,
                "major_code": mc,
                "subject_codes": sc_eff,
                "key_code": key_code or None,
                "items": raw_items[: int(limit)],
                "disclaimer": "同初试科目平替仅供备选池拓宽参考，具体专业课大纲与复试细则请以目标院校2027研招官网为准。",
            }

        if ro_cache.cache_enabled():
            from ..config import data_root_dir
            fc_p = data_root_dir(cat_p) / "forecast.db"
            ck = ("substitutes", str(cat_p), ro_cache.file_fp(cat_p), ro_cache.file_fp(fc_p), canon, mc, sc_filter, reg, limit)
            hit = ro_cache.DETAIL_CACHE.get(ck)
            if hit is None:
                async def _load():
                    again = ro_cache.DETAIL_CACHE.get(ck)
                    if again is not None:
                        return again
                    return ro_cache.DETAIL_CACHE.set(ck, await run_in_threadpool(_compute))
                hit = await ro_cache.FLIGHT.do(ck, _load)
            return ro_cache.json_cached_response(
                request, hit[0], hit[1],
                cache_control="public, max-age=120, stale-while-revalidate=300",
            )
        return await run_in_threadpool(_compute)


def _sanitize_search(out: dict) -> dict:
    """R51：/api/search 是公开无鉴权端点——输出前转义 HTML、URL 只留 http(s)。"""
    import html

    for c in out.get("chunks") or []:
        for k in ("snippet", "source_path"):
            if isinstance(c.get(k), str):
                c[k] = html.escape(c[k], quote=False)
        url = c.get("source_url")
        if isinstance(url, str) and not url.lower().startswith(("http://", "https://")):
            c["source_url"] = None
    return out
