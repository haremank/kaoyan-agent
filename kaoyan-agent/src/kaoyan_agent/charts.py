"""图表 payload 由数据库、已复核的历史分数或引擎因子生成。

- trend_chart：info 查询行含 ≥3 个年份 → 分专业折线序列（y=院线 yuanxian）
- bar_chart：无 ≥3 年序列但 ≥2 个院线行 → 单年多序列对比条形图（R58c，
  修复「追问两校对比被规划成单年 → trend 返回 None → 无图」的断档）
- radar_chart：score_card 的 factors（L1-L5/B1-B5，值域 0/0.5/1）→ 雷达
输出结构由前端 ChartCard 直接消费；source 字段标记数据出处。
"""
from __future__ import annotations


def _yuanxian_series_with_meta(rows: list[dict]) -> tuple[dict[str, list[dict]], dict[str, dict]]:
    """行 → 序列映射与元信息（校名、专业名）。"""
    series: dict[str, list[dict]] = {}
    meta: dict[str, dict] = {}
    schools = {r.get("school") for r in rows} - {None}
    # 多校时系列名带校名前缀，防同名专业码（081200）跨校混线
    multi = len(schools) > 1
    for r in rows:
        yx = r.get("yuanxian")
        yr = r.get("year")
        if yx is None or yr is None:
            continue
        code = str(r.get("major_code") or r.get("raw_key") or "未知")
        sch = r.get("school")
        name = f"{sch} {code}" if (multi and sch) else code
        point = {"year": yr, "value": yx}
        if r.get("source_label"):
            point["source_label"] = r["source_label"]
        series.setdefault(name, []).append(point)
        if name not in meta:
            m: dict = {}
            if sch:
                m["school"] = sch
            if r.get("major_name"):
                m["major_name"] = r["major_name"]
            meta[name] = m
        elif r.get("major_name") and not meta[name].get("major_name"):
            meta[name]["major_name"] = r["major_name"]
    for pts in series.values():
        pts.sort(key=lambda x: x["year"])
    return series, meta


def _yuanxian_series(rows: list[dict]) -> dict[str, list[dict]]:
    """行 → 序列映射（与 trend_chart 同一切分规则，避免两处口径漂移）。"""
    series, _ = _yuanxian_series_with_meta(rows)
    return series


def _select_representative_series(series: dict[str, list[dict]], cap: int = 16) -> dict[str, list[dict]]:
    """系列数超出画布上限时，按校际覆盖优先 + 最新分高者精选代表系列（不直接空白）。"""
    if len(series) <= cap:
        return series
    items = sorted(
        series.items(),
        key=lambda kv: (kv[1][-1].get("value") or 0, len(kv[1]), kv[0]),
        reverse=True,
    )
    picked: list[tuple[str, list[dict]]] = []
    seen_schools: set[str] = set()
    leftovers: list[tuple[str, list[dict]]] = []
    for k, pts in items:
        sch = k.split(" ", 1)[0] if " " in k else k
        if sch not in seen_schools and len(picked) < cap:
            seen_schools.add(sch)
            picked.append((k, pts))
        else:
            leftovers.append((k, pts))
    for item in leftovers:
        if len(picked) >= cap:
            break
        picked.append(item)
    return dict(picked)


def trend_chart(rows: list[dict], *, min_years: int = 3, max_series: int = 24,
                truncate_to_cap: bool = False) -> dict | None:
    series, meta = _yuanxian_series_with_meta(rows)
    if not series or max(len(p) for p in series.values()) < min_years:
        return None
    truncated = False
    if len(series) > max_series:
        if not truncate_to_cap:
            return None
        series = _select_representative_series(series, cap=max_series)
        truncated = True
    schools = {r.get("school") for r in rows} - {None}
    title = "院线走势（精选对比）" if truncated else "院线走势"
    return {
        "type": "line",
        "title": title,
        **({"school": next(iter(schools))} if len(schools) == 1 else {}),
        "series": [{"name": k, **(meta.get(k) or {}), "points": v} for k, v in series.items()],
        "source": "panel",
    }


def bar_chart(rows: list[dict], *, max_series: int = 24, min_series: int = 2,
              min_trend_years: int = 3, truncate_to_cap: bool = False) -> dict | None:
    """单年/短序列对比条形图：trend_chart 不可用时的对比视图。"""
    series, meta = _yuanxian_series_with_meta(rows)
    if len(series) < min_series:
        return None
    truncated = False
    if len(series) > max_series:
        if not truncate_to_cap:
            return None
        series = _select_representative_series(series, cap=max_series)
        truncated = True
    if max(len(p) for p in series.values()) >= min_trend_years:
        return None  # 有走势可用，不出 bar，避免同一消息两张图
    out = [{"name": k, **(meta.get(k) or {}), "points": pts[-1:]} for k, pts in series.items()]
    years = sorted({p["year"] for s in out for p in s["points"]})
    schools = {r.get("school") for r in rows} - {None}
    base_title = (f"{years[-1]} 年院线对比" if len(years) == 1 else "最新年院线对比")
    title = f"{base_title}（精选前 {len(out)} 项）" if truncated else base_title
    return {
        "type": "bar",
        "title": title,
        **({"school": next(iter(schools))} if len(schools) == 1 else {}),
        "series": out,
        "source": "panel",
    }


def auto_chart(rows: list[dict], *, max_series: int = 16) -> dict | None:
    """FEAT-20261125-02 统一图表匹配：单年份→柱状图，≥2 多年份→折线图；超限自动精选代表序列。"""
    series = _yuanxian_series(rows)
    if not series:
        return None
    all_years = {p["year"] for pts in series.values() for p in pts if p.get("year") is not None}
    max_pts = max(len(pts) for pts in series.values())
    if len(all_years) >= 2 and max_pts >= 2:
        return trend_chart(rows, min_years=2, max_series=max_series, truncate_to_cap=True)
    # 单年份或每序列均仅有 1 个年份点 → 柱状对比图（至少 1 序列可出图对比）
    return bar_chart(rows, max_series=max_series, min_series=1, min_trend_years=2,
                     truncate_to_cap=True)


def radar_chart(factors: dict) -> dict | None:
    keys = sorted(factors)
    if len(keys) < 4:
        return None
    return {"type": "radar", "title": "判断因子（值域 0-1）",
            "indicators": [{"name": k, "max": 1} for k in keys],
            "value": [factors[k] for k in keys],
            "source": "engine"}


def category_bar_chart(
    title: str,
    categories: list[str],
    values: list[float | int],
    *,
    unit: str = "",
    orientation: str = "horizontal",
    zero_baseline: bool = True,
    source: str = "panel",
    subtitle: str = "",
    series_name: str = "数量",
    items_meta: list[dict] | None = None,
    board: dict | None = None,
) -> dict | None:
    """通用类目柱状图（与院线 year-bar 解耦，支持横向排名/分布及零起点）。"""
    cats = [str(c) for c in (categories or [])]
    vals = []
    clean_cats = []
    clean_meta = []
    for idx, (c, v) in enumerate(zip(cats, values or [])):
        if v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        clean_cats.append(c)
        vals.append(int(fv) if fv.is_integer() else round(fv, 2))
        if items_meta and idx < len(items_meta):
            clean_meta.append(items_meta[idx])
    if not clean_cats:
        return None
    return {
        "type": "category_bar",
        "title": title,
        "subtitle": subtitle,
        "orientation": "vertical" if orientation == "vertical" else "horizontal",
        "unit": unit,
        "zero_baseline": bool(zero_baseline),
        "categories": clean_cats,
        "series": [{"name": series_name, "values": vals}],
        **({"items_meta": clean_meta} if clean_meta else {}),
        **({"board": board} if board else {}),
        "source": source,
    }


def pie_chart(
    title: str,
    slices: list[dict],
    *,
    unit: str = "所",
    source: str = "panel",
    subtitle: str = "",
    kpis: list[dict] | None = None,
) -> dict | None:
    """确定性环形占比图（过滤非正项，总和<=0返回 None）。"""
    clean = []
    total = 0.0
    for s in (slices or []):
        name = str(s.get("name") or "").strip()
        try:
            val = float(s.get("value") or 0)
        except (TypeError, ValueError):
            continue
        if not name or val <= 0:
            continue
        clean.append({
            "name": name,
            "value": int(val) if val.is_integer() else round(val, 1),
            **({"sub": str(s["sub"])} if s.get("sub") else {}),
        })
        total += val
    if not clean or total <= 0:
        return None
    return {
        "type": "pie",
        "title": title,
        "subtitle": subtitle,
        "unit": unit,
        "slices": clean,
        **({"kpis": kpis} if kpis else {}),
        "source": source,
    }


def recommend_scatter_chart(
    items: list[dict],
    *,
    buckets: dict | None = None,
    constraints_summary: str = "",
    thresholds: dict | None = None,
) -> dict | None:
    """F-10：MCDA 冲稳保象限散点气泡图，阈值由后端 mcda 常量下发。"""
    pts = []
    for it in (items or []):
        d = it.get("delta")
        sc = it.get("score")
        if d is None or sc is None:
            continue
        try:
            pts.append({
                "school": str(it.get("school") or ""),
                "major_code": str(it.get("major_code") or ""),
                "bucket": str(it.get("bucket") or "稳"),
                "delta": round(float(d), 1),
                "score": round(float(sc), 1),
                "median_line": round(float(it["median_line"]), 1) if it.get("median_line") is not None else None,
                "quota": int(it["quota_raw"]) if it.get("quota_raw") is not None else None,
                "retest_ratio": round(float(it["retest_ratio"]), 2) if it.get("retest_ratio") is not None else None,
                "risk_tier": it.get("risk_tier"),
                "qualitative_signal": it.get("qualitative_signal"),
                "p_boom": round(float(it["p_boom"]), 4) if isinstance(it.get("p_boom"), (int, float)) else None,
                "p_bust": round(float(it["p_bust"]), 4) if isinstance(it.get("p_bust"), (int, float)) else None,
                "url": it.get("url"),
            })
        except (TypeError, ValueError):
            continue
    if not pts:
        return None
    return {
        "type": "scatter",
        "title": "MCDA 择校冲稳保象限图",
        "subtitle": constraints_summary or "横轴为预估分差（Δ），纵轴为 MCDA 综合分，气泡大小反映招生名额",
        "x_label": "预估分差 Δ (分)",
        "y_label": "MCDA 综合分",
        "thresholds": thresholds or {"rush_min": -15, "stable_min": 5, "safe_min": 20},
        "points": pts,
        "board": {
            "kind": "recommend",
            "buckets": buckets or {},
            "items": pts,
        },
        "source": "engine",
    }


def forecast_band_chart(
    school: str,
    major_code: str,
    subject_scheme: str,
    history: list[dict],
    forecast_item: dict,
    *,
    target_year: int = 2027,
    nat_line: float | None = None,
    subject_changes: list[dict] | None = None,
) -> dict | None:
    """F-09：Conformal 历史线 + q10~q90 置信扇形带（仅单专业单方案且非拒答）。"""
    if not school or not major_code or not isinstance(forecast_item, dict):
        return None
    if forecast_item.get("abstain_reason"):
        return None
    try:
        q10 = float(forecast_item.get("raw_q10_ref"))
        q50 = float(forecast_item.get("raw_q50_ref"))
        q90 = float(forecast_item.get("raw_q90_ref"))
    except (TypeError, ValueError):
        return None
    if not (q10 <= q50 <= q90):
        return None
    hist_pts = []
    seen_y = set()
    for r in sorted(history or [], key=lambda x: int(x.get("year") or 0)):
        try:
            y = int(r["year"])
            v = float(r["value"])
        except (KeyError, TypeError, ValueError):
            continue
        if y >= int(target_year) or y in seen_y:
            continue
        seen_y.add(y)
        hist_pts.append({"year": y, "value": round(v, 1)})
    wq10 = forecast_item.get("w_q10")
    wq50 = forecast_item.get("w_q50")
    wq90 = forecast_item.get("w_q90")
    # 优先使用后端真实校准的 50% 核心带 (raw_q25_ref/raw_q75_ref)，旧快照缺失时再按分位比近似
    _q25 = forecast_item.get("raw_q25_ref")
    _q75 = forecast_item.get("raw_q75_ref")
    has_exact_iqr = isinstance(_q25, (int, float)) and isinstance(_q75, (int, float))
    q25_out = round(float(_q25), 1) if has_exact_iqr else round(q50 - 0.5263 * (q50 - q10), 1)
    q75_out = round(float(_q75), 1) if has_exact_iqr else round(q50 + 0.5263 * (q90 - q50), 1)
    q25_out = max(round(q10, 1), min(round(q50, 1), q25_out))
    q75_out = min(round(q90, 1), max(round(q50, 1), q75_out))
    _wq25 = forecast_item.get("w_q25")
    _wq75 = forecast_item.get("w_q75")
    u_score = forecast_item.get("user_score")
    # 合并同一年份重复改考记录（如「自命题→408未定」与「自命题→11408」保留更具体的签名）
    clean_changes = []
    _by_chg_key: dict[tuple, dict] = {}
    for sc in (subject_changes or []):
        if not isinstance(sc, dict) or sc.get("to_year") is None:
            continue
        fy = int(sc["from_year"])
        ty = int(sc["to_year"])
        ct = str(sc.get("change_type") or "科目变更")
        fs = str(sc.get("from_signature") or "")
        ts = str(sc.get("to_signature") or "")
        key = (fy, ty, ct)
        prev = _by_chg_key.get(key)
        is_better = prev is None or ("未定" in prev["to_signature"] and "未定" not in ts and ts != "")
        if is_better:
            _by_chg_key[key] = {
                "from_year": fy,
                "to_year": ty,
                "change_type": ct,
                "from_signature": fs,
                "to_signature": ts,
            }
    clean_changes = sorted(_by_chg_key.values(), key=lambda x: x["to_year"])
    _base_ref = forecast_item.get("raw_base_ref")
    _sig_eb = forecast_item.get("w_sigma_eb")
    _rev_tag = forecast_item.get("reversion_tag")
    _exam_type = forecast_item.get("exam_type")
    _disc_grade = forecast_item.get("discipline_grade")
    _fc_ratio = forecast_item.get("first_choice_ratio")
    return {
        "type": "forecast_band",
        "title": f"{school} {major_code}（{subject_scheme or '常规'}）{target_year} 分数线预测置信带",
        "school": school,
        "major_code": major_code,
        "subject_scheme": subject_scheme or "常规",
        "history": hist_pts,
        **({"subject_changes": clean_changes} if clean_changes else {}),
        "target": {
            "year": int(target_year),
            "q10": round(q10, 1),
            "q25": q25_out,
            "q50": round(q50, 1),
            "q75": q75_out,
            "q90": round(q90, 1),
            "exact_core_band": bool(has_exact_iqr),
            "w_q10": round(float(wq10), 1) if isinstance(wq10, (int, float)) else None,
            "w_q25": round(float(_wq25), 1) if isinstance(_wq25, (int, float)) else None,
            "w_q50": round(float(wq50), 1) if isinstance(wq50, (int, float)) else None,
            "w_q75": round(float(_wq75), 1) if isinstance(_wq75, (int, float)) else None,
            "w_q90": round(float(wq90), 1) if isinstance(wq90, (int, float)) else None,
            "plan_count_latest": forecast_item.get("plan_count_latest"),
            "plan_count_next": forecast_item.get("plan_count_next"),
            "model_version": forecast_item.get("model_version"),
            "risk_tier": str(forecast_item.get("risk_tier") or "常规"),
            "qualitative_signal": forecast_item.get("qualitative_signal"),
            "p_boom": round(float(forecast_item["p_boom"]), 4) if isinstance(forecast_item.get("p_boom"), (int, float)) else None,
            "p_bust": round(float(forecast_item["p_bust"]), 4) if isinstance(forecast_item.get("p_bust"), (int, float)) else None,
            "shock_drivers": list(forecast_item.get("shock_drivers") or [])[:4],
            "nat_ref_year": forecast_item.get("nat_line_ref_year"),
            "nat_line": round(float(nat_line), 1) if isinstance(nat_line, (int, float)) else None,
            **({"base_line": round(float(_base_ref), 1)} if isinstance(_base_ref, (int, float)) else {}),
            **({"sigma_eb": round(float(_sig_eb), 1)} if isinstance(_sig_eb, (int, float)) else {}),
            **({"reversion_tag": str(_rev_tag)} if _rev_tag else {}),
            **({"exam_type": str(_exam_type)} if _exam_type else {}),
            **({"discipline_grade": str(_disc_grade)} if _disc_grade else {}),
            **({"first_choice_ratio": round(float(_fc_ratio), 3)} if isinstance(_fc_ratio, (int, float)) else {}),
            **({"user_score": round(float(u_score), 1)} if isinstance(u_score, (int, float)) else {}),
        },
        "source": "engine",
    }
