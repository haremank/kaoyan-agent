# -*- coding: utf-8 -*-
"""W5g：择校推荐 MCDA 两阶段算分（PLAN-KAOYAN-W5G-20261129-01）。

诚实边界：不做个人录取概率（零 PII/不采集个人成绩）；用 MCDA 分档
（冲/稳/保）替代概率。算分全确定性（SQL+Python），LLM 只做叙述不算分。

阶段1 主分桶：Δ = 预估分 - 近3年院线真中位（强物理锚点）
  冲 Δ∈[-15,+5) / 稳 [+5,+20) / 保 ≥+20；
  Δ<-15 = 预估分低于中位 15 分以上（差距较大）→ 排除出冲/稳/保并单列说明
  （C0c 2026-11-30 与方案 §10 区间对齐；旧版「归冲档上游」与区间自述矛盾，已废）
阶段2 桶内 3 维 MCDA：安全余量 0.45 + 名额充足 0.30 + 竞争热度 0.25；
  缺 retest_ratio 时 0.25 按 0.45:0.30 分摊（→ 0.6:0.4），强制标
  「缺复录比·中置信度」；核心覆盖真<0.70 或缺历史院线 → 禁自动进「保」。
"""
from __future__ import annotations

import math

W_SAFETY, W_QUOTA, W_HEAT = 0.45, 0.30, 0.25
HEAT_LO, HEAT_HI = 1.0, 2.5
BUCKETS = ("冲", "稳", "保")
MAX_PER_BUCKET = 3
MIN_CORE_COVERAGE = 0.70
_RISK_TIER_PENALTY = {"高波动/高位风险": 6.0, "震荡观察": 2.5}


def _bucket(delta: float, scale: float = 500.0) -> str | None:
    """阶段1：Δ 分桶（按 full_score_scale/500 等比缩放；500 分制基线：冲[-15,+5)/稳[+5,+20)/保≥+20）。"""
    sf = max(0.2, float(scale or 500.0) / 500.0)
    if delta >= 20 * sf:
        return "保"
    if delta >= 5 * sf:
        return "稳"
    if delta >= -15 * sf:
        return "冲"
    return None       # Δ<-15*sf：差距较大，不进冲/稳/保


def _norm(v: float, lo: float, hi: float) -> float:
    """归一化到 0-100（缺值返回 None 由调用方按权重分摊）。"""
    if v is None or hi <= lo:
        return 0.0
    return max(0.0, min(100.0, (float(v) - lo) / (hi - lo) * 100.0))


def score(candidates: list[dict], *, estimate: int, user_scale: int | None = None) -> dict:
    """ candidates 每项：{school, major_code, year, median_line, quota,
    retest_ratio, area, risk_flags:[str], evidence:[dict], coverage:float}
    返回 {"冲": [...], "稳": [...], "保": [...], "uncertain":[...],
    "out_of_range":[...], "out_of_range_total": int}（冲/稳/保各 ≤3；
    out_of_range = Δ<-15 差距较大项，列表截存 ≤3 但 total 记全量，供上层披露）。
    """
    out: dict[str, list[dict]] = {k: [] for k in BUCKETS}
    uncertain: list[dict] = []
    oor: list[dict] = []
    oor_total = 0
    scales_present = {int(float(c.get("full_score_scale") or 500)) for c in candidates}
    mixed_scales = (300 in scales_present and 500 in scales_present)
    for c in candidates:
        reason = str(c.get("review_reason") or "")
        # 与用户显式约束无法核对、或缺同口径历史院线 → 不能进入任何档；
        # 其余“净名额/院系/学位类型未知”只禁自动进保，仍可在冲/稳并带风险标。
        hard_unknown = ("与约束无法核对" in reason
                        or "缺同口径历史院线" in reason)
        if c.get("needs_review") and hard_unknown:
            uncertain.append({**c, "reason": reason or "关键证据待核实"})
            continue
        median = c.get("median_line")
        if median is None:                  # 缺历史院线 → 禁止自动分档
            uncertain.append({**c, "reason": "缺历史院线"})
            continue
        f_scale = float(c.get("full_score_scale") or 500.0)
        eff_user_scale = user_scale if user_scale is not None else c.get("user_scale")
        if eff_user_scale is not None and int(float(eff_user_scale)) != int(f_scale):
            uncertain.append({**c, "reason": f"分制不匹配（考生 {int(float(eff_user_scale))} 分制 vs 专业 {int(f_scale)} 分制）"})
            continue
        if float(estimate) > f_scale:  # 500分制估分禁混入300分制管综「保」档
            uncertain.append({**c, "reason": f"分制不匹配（估分 {estimate} 高于该专业满分 {int(f_scale)}）"})
            continue
        if mixed_scales and eff_user_scale is None and int(f_scale) == 300 and 200 <= float(estimate) <= 300:
            uncertain.append({**c, "reason": "混合300/500分制且未指定满分制，暂禁300分制自动入档"})
            continue
        sf = max(0.2, f_scale / 500.0)
        q_raw = c.get("quota")
        if q_raw is not None and math.isfinite(float(q_raw)) and float(q_raw) <= 0:
            uncertain.append({**c, "reason": "2027统考名额为0（疑似停招或全推免）"})
            continue
        fc_q50 = c.get("forecast_raw_q50")
        has_valid_fc = (
            fc_q50 is not None
            and not c.get("forecast_abstain_reason")
            and math.isfinite(float(fc_q50))
        )
        delta = float(estimate) - float(median)   # C0c：真中位可为 x.5，Δ 不截断
        anchor_delta = (float(estimate) - max(float(median), float(fc_q50))) if has_valid_fc else delta
        b = _bucket(anchor_delta, f_scale)
        if b is None:                       # Δ<-15*sf：差距较大，单列不推荐
            oor_total += 1
            if len(oor) < MAX_PER_BUCKET:
                oor.append({**c, "reason": f"预估分低于参考线 {round(15 * sf)} 分以上，"
                                           "差距较大，暂不列入冲/稳/保"})
            continue
        # 阶段2 三维（融合预测安全边际、对数名额缩放与不确定性风险罚分）
        eff_delta = (0.65 * delta + 0.35 * (float(estimate) - float(fc_q50))) if has_valid_fc else delta
        s_safety = _norm(eff_delta, -15 * sf, 40 * sf)
        q = q_raw
        s_quota = (
            _norm(math.log1p(max(0.0, float(q))), 0.0, math.log1p(120.0))
            if (q is not None and math.isfinite(float(q))) else None
        )
        rr = c.get("retest_ratio")
        # 复录比越低竞争越温和；[1.0, 2.5] 反向归一，避免 >=1.0 全饱和。
        s_heat = (
            _norm(HEAT_HI - float(rr), 0, HEAT_HI - HEAT_LO)
            if (rr is not None and math.isfinite(float(rr))) else None
        )
        flags = list(c.get("risk_flags") or [])
        # 按实际有效维度动态归一化权重，缺 quota 不再白扣 30 分
        parts: list[tuple[float, float]] = [(W_SAFETY, s_safety)]
        if s_quota is not None:
            parts.append((W_QUOTA, s_quota))
        else:
            flags.append("缺净名额·中置信度")
        if s_heat is not None:
            parts.append((W_HEAT, s_heat))
        else:
            flags.append("缺复录比·中置信度")
        w_sum = sum(w for w, _ in parts) or 1.0
        total = sum((w / w_sum) * v for w, v in parts)
        _cov = c.get("coverage")
        if _cov is not None:
            coverage = float(_cov)
        elif s_heat is None:
            coverage = 0.75 if s_quota is not None else 0.55
        else:
            coverage = 0.85 if s_quota is not None else 0.65
        scale_factor = float(c.get("full_score_scale") or 500) / 500.0
        fc_iqr = c.get("forecast_w_iqr")
        iqr_pen = (
            min(6.0, max(0.0, (float(fc_iqr) - 25.0 * scale_factor) * (0.20 / max(0.4, scale_factor))))
            if (fc_iqr is not None and math.isfinite(float(fc_iqr))) else 0.0
        )
        tier_pen = _RISK_TIER_PENALTY.get(str(c.get("forecast_risk_tier") or ""), 0.0)
        p_boom = c.get("forecast_p_boom")
        p_bust = c.get("forecast_p_bust")
        boom_pen = 0.0
        bust_bonus = 0.0
        if (
            b in ("稳", "保")
            and p_boom is not None
            and not c.get("forecast_abstain_reason")
            and math.isfinite(float(p_boom))
            and float(p_boom) >= 0.18
        ):
            boom_pen = min(5.0, (float(p_boom) - 0.15) * 18.0)
            if float(p_boom) >= 0.22 and "高涨分冲高风险" not in flags:
                flags.append("高涨分冲高风险")
        elif (
            b == "冲"
            and p_bust is not None
            and not c.get("forecast_abstain_reason")
            and (p_boom is None or not math.isfinite(float(p_boom)) or float(p_boom) < 0.22)
            and math.isfinite(float(p_bust))
            and float(p_bust) >= 0.20
            and not c.get("forecast_mcda_forbid_safe")
        ):
            bust_bonus = min(4.0, (float(p_bust) - 0.18) * 15.0)
            if "潜在大小年爆冷" not in flags:
                flags.append("潜在大小年爆冷")
        if (
            b == "冲"
            and p_boom is not None
            and not c.get("forecast_abstain_reason")
            and math.isfinite(float(p_boom))
            and float(p_boom) >= 0.22
            and "高涨分冲高风险" not in flags
        ):
            flags.append("高涨分冲高风险")
        total = max(0.0, min(100.0, total - iqr_pen - tier_pen - boom_pen + bust_bonus))
        # 缺数据反红利护栏：核心覆盖<0.70 或缺中位数 → 禁自动进「保」
        if b == "保" and coverage < MIN_CORE_COVERAGE:
            uncertain.append({**c, "reason": "核心覆盖不足，数据不完整待核",
                              "bucket_candidate": "保"})
            continue
        # P0 / F3：单元候选给保必须同时满足“同口径历史≥3 年、净名额确认、
        # 2027 关键条件有证据”。任一未确认 → 不自动进保，留待核实。
        if b == "保" and c.get("unit_mode") and not c.get("safe_eligible"):
            uncertain.append({**c, "reason": "同口径历史不足3年或净名额/关键条件未确认",
                              "bucket_candidate": "保"})
            continue
        # M5 / W2 + Wave 6: 恢复单调性——硬阻断入 uncertain，可降级软风险从「保」降档至「稳/冲」并附真实原因文案。
        _adm_avg = c.get("admitted_avg")
        _below_adm = (
            _adm_avg is not None and math.isfinite(float(_adm_avg)) and float(estimate) < float(_adm_avg)
        )
        _small_quota = q is not None and math.isfinite(float(q)) and 0 < float(q) <= 3
        _boom_high = (
            p_boom is not None
            and not c.get("forecast_abstain_reason")
            and math.isfinite(float(p_boom))
            and float(p_boom) >= 0.22
        )
        _hard_risk_reasons: list[str] = []
        if c.get("forecast_mcda_forbid_safe"):
            _hard_risk_reasons.append("改考或模型标注禁保")
        if c.get("forecast_abstain_reason"):
            _hard_risk_reasons.append(f"预测弃权({c.get('forecast_abstain_reason')})")
        if _small_quota:
            _hard_risk_reasons.append("统考名额极小(≤3)")
        _soft_risk_reasons: list[str] = []
        if _below_adm:
            _soft_risk_reasons.append("估分低于近一年录取均分")
        if _boom_high:
            _soft_risk_reasons.append("高涨分冲击风险")
        _any_risk = bool(_hard_risk_reasons or _soft_risk_reasons)
        if b == "保" and _hard_risk_reasons:
            uncertain.append({**c, "reason": "存在" + "、".join(_hard_risk_reasons) + "，暂禁自动进「保」",
                              "bucket_candidate": "保"})
            continue
        if b == "保" and _soft_risk_reasons:
            b = "稳"
            if "软风险从保降稳" not in flags:
                flags.append("软风险降档：" + "、".join(_soft_risk_reasons))
        elif b == "稳" and (_hard_risk_reasons or _below_adm):
            b = "冲"
            if "高波动/风险降档" not in flags:
                flags.append("高波动/风险降档：" + "、".join(_hard_risk_reasons + _soft_risk_reasons))
        q_sig = str(c.get("forecast_qualitative_signal") or "").strip()
        if q_sig and q_sig != "历年走势平稳" and q_sig not in flags:
            flags.append(q_sig)
        item = {**c,
                "bucket": b,
                "delta": round(delta, 1),
                "anchor_delta": round(anchor_delta, 1),
                "anchor_line": round(max(float(median), float(fc_q50)) if has_valid_fc else float(median), 1),
                "anchor_source": ("forecast" if (has_valid_fc and float(fc_q50) > float(median)) else "history_median"),
                "raw_quota": q_raw,
                "score": round(total, 1), "safety": round(s_safety, 1),
                # 注意：quota/heat 为历史兼容保留的归一化分；新消费者请用 quota_score / heat_score 与 raw_quota。
                "quota": round(s_quota or 0.0, 1),
                "heat": round(s_heat or 0.0, 1),
                "quota_score": round(s_quota or 0.0, 1),
                "heat_score": round(s_heat or 0.0, 1),
                "risk_flags": flags, "evidence": c.get("evidence") or [],
                "coverage": round(coverage, 2)}
        out[b].append(item)
    for b in BUCKETS:
        out[b].sort(key=lambda x: x["score"], reverse=True)
        picked: list[dict] = []
        picked_ids: set[int] = set()
        seen_schools: set[str] = set()
        # 二阶段去重多样性：每校先取最高分 1 项，不足 MAX_PER_BUCKET 再回填（兼容单校多单元查询）
        for idx, item in enumerate(out[b]):
            sch = str(item.get("school") or "")
            if sch not in seen_schools:
                seen_schools.add(sch)
                picked.append(item)
                picked_ids.add(idx)
                if len(picked) >= MAX_PER_BUCKET:
                    break
        if len(picked) < MAX_PER_BUCKET:
            for idx, item in enumerate(out[b]):
                if idx in picked_ids:
                    continue
                picked.append(item)
                if len(picked) >= MAX_PER_BUCKET:
                    break
        picked.sort(key=lambda x: x["score"], reverse=True)
        out[b] = picked
    out["uncertain"] = uncertain[:MAX_PER_BUCKET]
    out["uncertain_total"] = len(uncertain)
    out["out_of_range"] = oor
    out["out_of_range_total"] = oor_total
    return out
