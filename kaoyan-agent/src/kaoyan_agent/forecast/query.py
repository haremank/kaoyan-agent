# -*- coding: utf-8 -*-
"""D2-a 只读预测查询接口（消费 data/forecast.db，严守 mode=ro 与 08* 边界）。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .. import config
from .identity import _file_and_wal_key, forecast_meta, identity_status

DISCIPLINE_SCOPE = "08*"
DISCLAIMER = (
    "仅供志愿风险参考（超国家线分差 W 分位数区间与风险分档），"
    "不构成官方分数线或录取概率承诺。"
)

_BASE_FORECAST_COLS = (
    "target_year", "university_id", "school_name", "major_code", "major_name",
    "subject_scheme", "line_type", "nat_line_region", "nat_line_ref",
    "as_of_date", "data_snapshot_id", "feature_version", "model_version",
    "w_q10", "w_q50", "w_q90", "w_iqr",
    "raw_q10_ref", "raw_q50_ref", "raw_q90_ref", "nat_line_ref_year",
    "risk_tier", "abstain_reason",
    "n_hist_years", "hist_years_json", "latest_year", "latest_w",
    "plan_count_latest", "completeness_score", "completeness_flags_json",
    "evidence_refs_json", "created_at",
)
_EXTENDED_FORECAST_COLS = (
    "full_score_scale", "qualitative_signal", "shock_drivers_json",
    "national_line_pegged", "retest_ratio", "admitted_avg",
    "plan_count_next", "exempt_ratio", "subj_change_2027", "mcda_forbid_safe",
    "p_boom", "p_bust",
    "w_q25", "w_q75", "raw_q25_ref", "raw_q75_ref",
    "w_base_med", "w_sigma_eb", "raw_base_ref", "reversion_tag", "z_pred_vs_base",
    "exam_type", "discipline_grade", "first_choice_ratio",
    "is_new_prior", "new_prog_class", "p_yoy_boom", "p_yoy_bust",
)
_FORECAST_COLS = _BASE_FORECAST_COLS + _EXTENDED_FORECAST_COLS


def forecast_api_enabled() -> bool:
    """`KY_FORECAST_API=1` 才暴露只读预测路由；默认 0。"""
    return os.environ.get("KY_FORECAST_API", "0").strip().lower() in ("1", "true", "on")


def _json_loads_safe(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _connect_ro(path: Path) -> sqlite3.Connection:
    """严格只读连接，禁加 immutable=1 以支持离线快照刷新或重启切换。"""
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    try:
        con.execute("PRAGMA mmap_size=0")
        con.execute("PRAGMA cache_size=-1000")
    except sqlite3.Error:
        pass
    return con


_RANKING_LOCK = threading.Lock()
_RANKING_INFLIGHT: dict[tuple[Any, ...], threading.Event] = {}
_RANKING_META_CACHE: dict[tuple[Any, ...], tuple[dict[int, dict[str, Any]], dict[tuple[int, str], str], set[tuple[int, str]]]] = {}
_RANKING_RESULT_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
_RANKING_RESULT_CACHE_MAX = 128


def _file_stamp(path: Path) -> tuple[str, int, int]:
    try:
        st = path.stat()
        return (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (str(path), 0, 0)


def _load_ranking_catalog_meta(catalog_target: Path, target_year: int):
    if not catalog_target.is_file():
        return {}, {}, set()
    try: ck = (*_file_and_wal_key(catalog_target), int(target_year))
    except OSError: return {}, {}, set()
    with _RANKING_LOCK:
        hit = _RANKING_META_CACHE.get(ck)
    if hit is not None:
        return hit
    school_meta: dict[int, dict[str, Any]] = {}
    subj_by_pair: dict[tuple[int, str], str] = {}
    pairs_408: set[tuple[int, str]] = set()
    cat_con = _connect_ro(catalog_target)
    try:
        for uid, prov, parea, is985, is211, is_self, is_dycl in cat_con.execute(
            "SELECT university_id, COALESCE(province,''), COALESCE(province_area,'A'),"
            " COALESCE(is_985,0), COALESCE(is_211,0), COALESCE(is_self_line,0), COALESCE(is_dycl,0)"
            " FROM dim_school"
        ).fetchall():
            school_meta[int(uid)] = {
                "province": str(prov or ""),
                "province_area": str(parea or "A"),
                "is_985": int(is985 or 0) == 1,
                "is_211": int(is211 or 0) == 1,
                "is_self_line": int(is_self or 0) == 1,
                "is_dycl": int(is_dycl or 0) == 1,
            }
        meta_ok, plan_tbl = True, f"fact_plan_{int(target_year)}"
        if not cat_con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (plan_tbl,)).fetchone(): plan_tbl = "fact_plan_2027"
        try:
            for uid, mc, codes, codes_408, has_408 in cat_con.execute(f"SELECT university_id, major_code, MAX(exam_subject_codes), MAX(CASE WHEN exam_subject_codes LIKE '%408%' THEN exam_subject_codes ELSE '' END), MAX(CASE WHEN exam_subject_codes LIKE '%408%' THEN 1 ELSE 0 END) FROM {plan_tbl} WHERE exam_subject_codes IS NOT NULL AND length(exam_subject_codes) > 0 GROUP BY university_id, major_code").fetchall():
                k2 = (int(uid), str(mc or ""))
                subj_by_pair[k2] = str(codes_408 or codes or "") if int(has_408 or 0) == 1 else str(codes or "")
                if int(has_408 or 0) == 1: pairs_408.add(k2)
        except sqlite3.Error: meta_ok = False
        try:
            for uid, mc, to_s in cat_con.execute("SELECT university_id, major_code, COALESCE(to_subject, '') FROM fact_subject_change WHERE to_year = ? AND to_subject LIKE '%408%'", (int(target_year),)).fetchall(): pairs_408.add((int(uid), str(mc or "")))
        except sqlite3.Error: meta_ok = False
    finally:
        cat_con.close()
    val = (school_meta, subj_by_pair, pairs_408)
    if school_meta and meta_ok:  # Never permanently cache partial results after transient SQLite errors.
        with _RANKING_LOCK:
            if len(_RANKING_META_CACHE) > 8:
                _RANKING_META_CACHE.clear()
            _RANKING_META_CACHE[ck] = val
    return val


def _table_cols(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    keys = set(row.keys())
    d = {k: row[k] for k in _BASE_FORECAST_COLS if k in keys}
    d["hist_years"] = _json_loads_safe(d.pop("hist_years_json", None), [])
    d["completeness_flags"] = _json_loads_safe(d.pop("completeness_flags_json", None), [])
    d["evidence_refs"] = _json_loads_safe(d.pop("evidence_refs_json", None), [])
    d["full_score_scale"] = int(row["full_score_scale"]) if "full_score_scale" in keys and row["full_score_scale"] is not None else 500
    d["qualitative_signal"] = row["qualitative_signal"] if "qualitative_signal" in keys else None
    d["shock_drivers"] = _json_loads_safe(row["shock_drivers_json"] if "shock_drivers_json" in keys else None, [])
    d["national_line_pegged"] = bool(row["national_line_pegged"]) if "national_line_pegged" in keys else False
    d["retest_ratio"] = row["retest_ratio"] if "retest_ratio" in keys else None
    d["admitted_avg"] = row["admitted_avg"] if "admitted_avg" in keys else None
    d["plan_count_next"] = row["plan_count_next"] if "plan_count_next" in keys else None
    d["exempt_ratio"] = row["exempt_ratio"] if "exempt_ratio" in keys else None
    d["subj_change_2027"] = row["subj_change_2027"] if "subj_change_2027" in keys else None
    d["mcda_forbid_safe"] = bool(row["mcda_forbid_safe"]) if "mcda_forbid_safe" in keys else False
    pb_raw = row["p_boom"] if "p_boom" in keys else None
    pu_raw = row["p_bust"] if "p_bust" in keys else None
    d["p_boom"] = round(float(pb_raw), 4) if pb_raw is not None else None
    d["p_bust"] = round(float(pu_raw), 4) if pu_raw is not None else None
    for _ck in ("w_q25", "w_q75", "raw_q25_ref", "raw_q75_ref", "w_base_med", "w_sigma_eb", "raw_base_ref", "z_pred_vs_base", "first_choice_ratio", "p_yoy_boom", "p_yoy_bust"):
        _cv = row[_ck] if _ck in keys else None
        if _cv is not None:
            d[_ck] = round(float(_cv), 4 if _ck.startswith("p_yoy_") else (3 if _ck == "first_choice_ratio" else 2))
    for _tk in ("reversion_tag", "exam_type", "discipline_grade", "new_prog_class"):
        if _tk in keys and row[_tk] is not None:
            d[_tk] = str(row[_tk])
    if "is_new_prior" in keys:
        d["is_new_prior"] = bool(row["is_new_prior"])
    if d["p_boom"] is not None or d["p_bust"] is not None:
        d["boom_bust_note"] = "相对院校自身历史中位 μ 与 EB 波动率 σ（Bollinger max(12, 1.5σ)）的 Platt 校准尾部概率，已剥离高位回归均值"
    return d


def query_forecast_snapshots(
    *,
    school: str | None = None,
    university_id: int | None = None,
    major_code: str = "",
    subject_scheme: str | None = None,
    target_year: int = 2027,
    include_backtest: bool = False,
    db_path: Path | None = None,
    catalog_path: Path | None = None,
) -> dict[str, Any]:
    """按院校与专业码查询 08* 只读预测快照（非 08* 显式返回 unsupported_discipline）。"""
    mc = str(major_code or "").strip()
    sch = str(school or "").strip() or None
    if not mc:
        raise ValueError("major_code 不能为空")
    if university_id is None and not sch:
        raise ValueError("须指定 university_id 或 school")

    fpath = config.forecast_db_path(db_path)
    if not fpath.is_file():
        if not mc.startswith("08"):
            return {
                "status": "unsupported_discipline",
                "discipline_scope": DISCIPLINE_SCOPE,
                "target_year": int(target_year),
                "major_code": mc,
                "disclaimer": DISCLAIMER,
                "items": [],
            }
        return {
            "status": "unavailable",
            "discipline_scope": DISCIPLINE_SCOPE,
            "target_year": int(target_year),
            "disclaimer": DISCLAIMER,
            "error": "预测快照库暂不可用",
            "items": [],
        }

    where = ["target_year = ?", "major_code = ?"]
    params: list[Any] = [int(target_year), mc]
    if university_id is not None:
        where.append("university_id = ?")
        params.append(int(university_id))
    else:
        where.append("school_name = ?")
        params.append(sch)
    if subject_scheme:
        where.append("subject_scheme = ?")
        params.append(str(subject_scheme).strip())

    con = _connect_ro(fpath)
    try:
        meta = forecast_meta(con)
        scope = str(meta.get("discipline_scope") or DISCIPLINE_SCOPE)
        if scope != "all" and not mc.startswith("08"):
            return {
                "status": "unsupported_discipline",
                "discipline_scope": scope,
                "target_year": int(target_year),
                "major_code": mc,
                "disclaimer": DISCLAIMER,
                "items": [],
            }
        catalog_target = catalog_path or Path(
            os.environ.get("KY_FORECAST_CATALOG_DB") or config.catalog_db_path()
        )
        ident = identity_status(meta, catalog_target)
        if ident["numeric_disabled"]:
            return {
                "status": ident["status"],
                "discipline_scope": scope,
                "target_year": int(target_year),
                "major_code": mc,
                "disclaimer": DISCLAIMER,
                "identity": ident,
                "history_available": True,
                "numeric_disabled": True,
                "error": ident["reason"],
                "items": [],
            }
        cols_present = _table_cols(con, "forecast_snapshots")
        sel_cols = [c for c in _FORECAST_COLS if not cols_present or c in cols_present]
        sql = (
            f"SELECT {', '.join(sel_cols)} FROM forecast_snapshots"
            f" WHERE {' AND '.join(where)}"
            " ORDER BY CASE WHEN subject_scheme='常规' THEN 0 ELSE 1 END,"
            " subject_scheme, model_version"
        )
        rows = con.execute(sql, params).fetchall()
        # 若传了简称/别名而未直接命中精确校名，尝试按 _alias_hits 归一后再查一次
        if not rows and university_id is None and sch:
            try:
                from ..graph_text import _alias_hits
                aliased = [a for a in (_alias_hits(sch) or []) if a != sch]
            except Exception:
                aliased = []
            if aliased:
                params_alt = [int(target_year), mc, aliased[0]]
                if subject_scheme:
                    params_alt.append(str(subject_scheme).strip())
                rows = con.execute(sql, params_alt).fetchall()

        items = [_row_to_dict(r) for r in rows]
        out: dict[str, Any] = {
            "status": "ok" if items else "empty",
            "discipline_scope": scope,
            "target_year": int(target_year),
            "disclaimer": DISCLAIMER,
            "identity": ident,
            "numeric_disabled": False,
            "history_available": True,
            "items": items,
        }
        if include_backtest:
            bt_rows = con.execute(
                "SELECT run_id, model_version, window_id, train_max_year,"
                " eval_year, n_eval, mae, hit10, cov80, width80, created_at"
                " FROM forecast_backtest_runs"
                " ORDER BY model_version, eval_year"
            ).fetchall()
            out["backtest_scope"] = "rolling_backtest_W1_W4_not_2027_individual_rate"
            out["backtest_runs"] = [dict(r) for r in bt_rows]
        return out
    finally:
        con.close()


def query_forecast_batch(
    pairs: list[tuple[str, str]],
    *,
    target_year: int = 2027,
    db_path: Path | None = None,
    catalog_path: Path | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """批量只读查询 (school_name, major_code) 的预测摘要（单次连接 + 同源校验，按 scope 自动支持全 14 门类或 08*）。"""
    raw_wanted = {
        (str(sch or "").strip(), str(mc or "").strip())
        for sch, mc in pairs
        if str(sch or "").strip() and str(mc or "").strip()
    }
    if not raw_wanted:
        return {}
    fpath = config.forecast_db_path(db_path)
    if not fpath.is_file():
        return {}
    con = _connect_ro(fpath)
    try:
        meta = forecast_meta(con)
        scope = str(meta.get("discipline_scope") or DISCIPLINE_SCOPE)
        wanted = raw_wanted if scope == "all" else {
            (s, m) for s, m in raw_wanted if m.startswith("08")
        }
        if not wanted:
            return {}
        catalog_target = catalog_path or Path(
            os.environ.get("KY_FORECAST_CATALOG_DB") or config.catalog_db_path()
        )
        ident = identity_status(meta, catalog_target)
        if ident["numeric_disabled"]:
            return {}
        schools = sorted({s for s, _ in wanted})
        majors = sorted({m for _, m in wanted})
        s_ph = ",".join("?" * len(schools))
        m_ph = ",".join("?" * len(majors))
        cols_present = _table_cols(con, "forecast_snapshots")
        batch_cols = [
            c for c in (
                "school_name", "major_code", "subject_scheme", "risk_tier",
                "abstain_reason", "raw_q50_ref", "w_iqr",
                "qualitative_signal", "mcda_forbid_safe", "shock_drivers_json",
                "p_boom", "p_bust",
            )
            if not cols_present or c in cols_present
        ]
        sql = (
            f"SELECT {', '.join(batch_cols)}"
            " FROM forecast_snapshots"
            f" WHERE target_year = ? AND school_name IN ({s_ph}) AND major_code IN ({m_ph})"
            " ORDER BY CASE WHEN subject_scheme='常规' THEN 0 ELSE 1 END,"
            " CASE WHEN abstain_reason IS NULL THEN 0 ELSE 1 END, model_version"
        )
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for row in con.execute(sql, [int(target_year), *schools, *majors]).fetchall():
            k = (str(row["school_name"]), str(row["major_code"]))
            if k in wanted and k not in out:
                rk = set(row.keys())
                out[k] = {
                    "risk_tier": row["risk_tier"],
                    "abstain_reason": row["abstain_reason"],
                    "raw_q50_ref": row["raw_q50_ref"],
                    "w_iqr": row["w_iqr"],
                    "qualitative_signal": row["qualitative_signal"] if "qualitative_signal" in rk else None,
                    "mcda_forbid_safe": bool(row["mcda_forbid_safe"]) if "mcda_forbid_safe" in rk else False,
                    "shock_drivers": _json_loads_safe(
                        row["shock_drivers_json"] if "shock_drivers_json" in rk else None, []
                    ),
                    "p_boom": round(float(row["p_boom"]), 4) if ("p_boom" in rk and row["p_boom"] is not None) else None,
                    "p_bust": round(float(row["p_bust"]), 4) if ("p_bust" in rk and row["p_bust"] is not None) else None,
                }
        return out
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def _classify_cold_pick(row_d: dict[str, Any]) -> tuple[str, str, bool]:
    """区分「爆冷降分（利好考生）」与「异常剧震/疑似伪信号」，避免把缩招/口径跳变混进推荐。"""
    drivers = row_d.get("shock_drivers") or []
    drv_text = " ".join(str(x) for x in drivers)
    pl = row_d.get("plan_count_latest")
    pn = row_d.get("plan_count_next")
    ex_r = row_d.get("exempt_ratio")
    lw = row_d.get("latest_w")
    q50 = row_d.get("w_q50")

    suspect_reasons: list[str] = []
    if "口径差异" in drv_text:
        suspect_reasons.append("计划口径待核")
    if pn is not None and int(pn) <= 5:
        suspect_reasons.append(f"统考仅{int(pn)}人")
    elif pl is not None and pn is not None and float(pl) >= 10 and (float(pn) / float(pl)) <= 0.65:
        suspect_reasons.append(f"缩招{round((1.0 - float(pn) / float(pl)) * 100)}%")
    if ex_r is not None and float(ex_r) >= 0.70:
        suspect_reasons.append(f"推免占{round(float(ex_r) * 100)}%")

    pred_delta = None
    if lw is not None and q50 is not None:
        pred_delta = round(float(q50) - float(lw), 1)
    # 明确方向标签：p_bust = 降分≥15分(利好捡漏), p_boom = 涨分≥15分(撞车高危)
    if suspect_reasons:
        return "suspect", " · ".join(suspect_reasons[:2]), True
    if pred_delta is not None and pred_delta <= -15.0:
        return "drop_reversion", f"较去年回落 {abs(pred_delta):.0f} 分", False
    if pred_delta is not None and pred_delta <= -5.0:
        return "drop_mild", f"较去年微降 {abs(pred_delta):.0f} 分", False
    return "neutral", "走势偏稳/小幅回调", False


def query_boom_bust_rankings(
    *,
    mode: str = "bust",
    exam_408: bool | None = None,
    major_prefix: str = "",
    tier: str = "",
    province_area: str = "",
    min_plan: int = 0,
    exclude_abstain: bool = True,
    exclude_swap: bool = True,
    exclude_suspect: bool = True,
    limit: int = 15,
    target_year: int = 2027,
    db_path: Path | None = None,
    catalog_path: Path | None = None,
) -> dict[str, Any]:
    """按爆冷（降分≥15分·利好捡漏）/暴热（涨分≥15分·高分撞车）/双尾波动概率筛选与排行。"""
    m_norm = str(mode or "bust").strip().lower()
    if m_norm not in ("bust", "boom", "volatile"):
        m_norm = "bust"
    lim = max(1, min(int(limit or 15), 50))
    mp = str(major_prefix or "").strip()
    if mp.lower() in ("all", "*"):
        mp = ""
    tier_s = str(tier or "").strip().lower()
    if tier_s in ("all", "*"):
        tier_s = ""
    area_s = str(province_area or "").strip().upper()
    if area_s not in ("A", "B"):
        area_s = ""

    fpath = config.forecast_db_path(db_path)
    if not fpath.is_file():
        return {
            "status": "unavailable",
            "mode": m_norm,
            "target_year": int(target_year),
            "disclaimer": DISCLAIMER,
            "error": "预测快照库暂不可用",
            "total_matched": 0,
            "items": [],
        }

    catalog_target = catalog_path or Path(
        os.environ.get("KY_FORECAST_CATALOG_DB") or config.catalog_db_path()
    )
    cache_key = (
        _file_stamp(fpath),
        _file_stamp(catalog_target),
        m_norm,
        exam_408,
        mp,
        tier_s,
        area_s,
        int(min_plan or 0),
        bool(exclude_abstain),
        bool(exclude_swap),
        bool(exclude_suspect),
        lim,
        int(target_year),
    )
    leader = False
    ev: threading.Event | None = None
    while True:
        with _RANKING_LOCK:
            cached = _RANKING_RESULT_CACHE.get(cache_key)
            if cached is not None:
                _RANKING_RESULT_CACHE.move_to_end(cache_key)
                return dict(cached)
            ev = _RANKING_INFLIGHT.get(cache_key)
            if ev is None:
                ev = threading.Event()
                _RANKING_INFLIGHT[cache_key] = ev
                leader = True
                break
        # Singleflight: wait for the in-flight builder instead of duplicating cold SQLite scans.
        ev.wait(timeout=15.0)

    con = None
    try:
        con = _connect_ro(fpath)
        meta = forecast_meta(con)
        scope = str(meta.get("discipline_scope") or DISCIPLINE_SCOPE)
        ident = identity_status(meta, catalog_target)
        if ident["numeric_disabled"]:
            return {
                "status": ident["status"],
                "mode": m_norm,
                "target_year": int(target_year),
                "disclaimer": DISCLAIMER,
                "identity": ident,
                "numeric_disabled": True,
                "total_matched": 0,
                "items": [],
            }

        school_meta, subj_by_pair, pairs_408 = _load_ranking_catalog_meta(catalog_target, int(target_year))

        cols_present = _table_cols(con, "forecast_snapshots")
        sel_cols = [c for c in _FORECAST_COLS if not cols_present or c in cols_present]
        where = ["target_year = ?"]
        params: list[Any] = [int(target_year)]
        if exclude_abstain:
            where.append("abstain_reason IS NULL")
        if exclude_swap and "subj_change_2027" in cols_present:
            where.append("COALESCE(subj_change_2027, '') <> '换课'")
        if mp:
            where.append("major_code LIKE ?")
            params.append(f"{mp}%")
        if area_s:
            where.append("nat_line_region = ?")
            params.append(area_s)
        if int(min_plan or 0) > 0:
            where.append("COALESCE(plan_count_next, plan_count_latest, 0) >= ?")
            params.append(int(min_plan))
        tie_parts = []
        if "completeness_score" in cols_present:
            tie_parts.append("COALESCE(completeness_score, 0) DESC")
        if "plan_count_next" in cols_present or "plan_count_latest" in cols_present:
            tie_parts.append("COALESCE(plan_count_next, plan_count_latest, 0) DESC")
        tie_parts.append("school_name ASC")
        tie_sql = ", ".join(tie_parts)
        if m_norm == "bust":
            where.append("p_bust IS NOT NULL")
            if exclude_suspect and "reversion_tag" in cols_present:
                where.append("COALESCE(reversion_tag, '') <> 'revert_down'")
            order_sql = f"ORDER BY p_bust DESC, {tie_sql}"
        elif m_norm == "boom":
            where.append("p_boom IS NOT NULL")
            order_sql = f"ORDER BY p_boom DESC, {tie_sql}"
        else:
            where.append("w_iqr IS NOT NULL")
            order_sql = f"ORDER BY w_iqr DESC, (COALESCE(p_boom, 0) + COALESCE(p_bust, 0)) DESC, {tie_sql}"

        sql = f"SELECT {', '.join(sel_cols)} FROM forecast_snapshots WHERE {' AND '.join(where)} {order_sql}"
        items: list[dict[str, Any]] = []
        matched_cnt = 0
        suspect_skipped = 0
        seen_keys: set[tuple[int, str, str]] = set()
        for row in con.execute(sql, params):
            uid = int(row["university_id"])
            mc = str(row["major_code"])
            sch_s = str(row["subject_scheme"] or "")
            ukey = (uid, mc, sch_s)
            if ukey in seen_keys:
                continue
            sm = school_meta.get(uid, {})
            if tier_s == "985" and not sm.get("is_985"):
                continue
            if tier_s == "211" and not (sm.get("is_211") or sm.get("is_985")):
                continue
            if tier_s in ("self_line", "self", "zihuaxian") and not sm.get("is_self_line"):
                continue
            if tier_s in ("dycl", "双一流") and not (sm.get("is_dycl") or sm.get("is_985") or sm.get("is_211")):
                continue

            is_408_pair = (uid, mc) in pairs_408
            if exam_408 is True and not is_408_pair:
                continue
            if exam_408 is False and is_408_pair:
                continue

            d = _row_to_dict(row)
            cold_kind, cold_reason, is_suspect = _classify_cold_pick(d)
            if m_norm in ("bust", "boom") and exclude_suspect and is_suspect:
                suspect_skipped += 1
                continue
            seen_keys.add(ukey)
            matched_cnt += 1
            if len(items) < lim:
                d["province"] = sm.get("province") or ""
                tiers = []
                if sm.get("is_985"):
                    tiers.append("985")
                if sm.get("is_211"):
                    tiers.append("211")
                if sm.get("is_dycl"):
                    tiers.append("双一流")
                if sm.get("is_self_line"):
                    tiers.append("自划线")
                d["school_tiers"] = tiers
                d["is_408"] = is_408_pair
                d["exam_subjects"] = subj_by_pair.get((uid, mc), "")
                lw = d.get("latest_w")
                q50 = d.get("w_q50")
                pred_delta = round(float(q50) - float(lw), 1) if (lw is not None and q50 is not None) else None
                d["pred_delta"] = pred_delta
                d["latest_raw_ref"] = (
                    round(float(d["nat_line_ref"]) + float(lw), 1)
                    if (d.get("nat_line_ref") is not None and lw is not None)
                    else None
                )
                if m_norm == "boom":
                    d["cold_kind"] = "rise_risk" if (pred_delta is not None and pred_delta >= 15.0) else "rise_watch"
                    d["cold_reason"] = (
                        f"较去年上涨 {pred_delta:.0f} 分" if (pred_delta is not None and pred_delta > 0) else "上行涨分风险"
                    )
                else:
                    d["cold_kind"] = cold_kind
                    d["cold_reason"] = cold_reason
                d["is_suspect_drop"] = is_suspect
                d["rank"] = len(items) + 1
                items.append(d)

        result = {
            "status": "ok" if items else "empty",
            "mode": m_norm,
            "discipline_scope": scope,
            "target_year": int(target_year),
            "total_matched": matched_cnt,
            "suspect_skipped": suspect_skipped,
            "definitions": {
                "bust": "真爆冷 = 跌破本校历史常态中位下沿 μ - max(12, 1.5σ_EB)（已剔除单纯高位回归均值）",
                "boom": "真暴热 = 突破本校历史常态中位上沿 μ + max(12, 1.5σ_EB)（高分撞车风险）",
                "volatile": "剧震 = 预测区间宽度（IQR）最大，上下双尾均不确定",
            },
            "filters": {
                "mode": m_norm,
                "exam_408": exam_408,
                "major_prefix": mp or None,
                "tier": tier_s or None,
                "province_area": area_s or None,
                "min_plan": int(min_plan or 0),
                "exclude_abstain": bool(exclude_abstain),
                "exclude_swap": bool(exclude_swap),
                "exclude_suspect": bool(exclude_suspect),
            },
            "identity": ident,
            "disclaimer": DISCLAIMER,
            "items": items,
        }
        with _RANKING_LOCK:
            _RANKING_RESULT_CACHE[cache_key] = result
            _RANKING_RESULT_CACHE.move_to_end(cache_key)
            while len(_RANKING_RESULT_CACHE) > _RANKING_RESULT_CACHE_MAX:
                _RANKING_RESULT_CACHE.popitem(last=False)
        return dict(result)
    finally:
        if con is not None:
            con.close()
        if leader and ev is not None:
            with _RANKING_LOCK:
                if _RANKING_INFLIGHT.get(cache_key) is ev:
                    _RANKING_INFLIGHT.pop(cache_key, None)
            ev.set()


query_forecast = query_forecast_snapshots


def prewarm_rankings_async() -> None:
    """后台预热默认榜单与首页爆冷速查筛选缓存（仅生产 KY_PREWARM_RANKINGS=1 启用）。"""
    def _run() -> None:
        try:
            for kw in (
                {"mode": "bust", "limit": 10},
                {"mode": "boom", "limit": 10},
                {"mode": "bust", "limit": 4},
                {"mode": "bust", "exam_408": True, "limit": 4},
                {"mode": "bust", "tier": "985", "limit": 4},
                {"mode": "bust", "major_prefix": "08", "limit": 4},
            ):
                query_boom_bust_rankings(**kw)
        except Exception:
            pass
    t = threading.Thread(target=_run, name="ky-prewarm-rankings", daemon=True)
    t.start()
