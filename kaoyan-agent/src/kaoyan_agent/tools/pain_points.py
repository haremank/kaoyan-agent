"""痛点指标装配（3.2'，PLAN-KAOYAN-PAINPTS-20261129-01）——确定性直查字段。

口径来源（方案 v3 §2/§5 3.2'，全部经 catalog_release_20261129 实证）：
- 复录比红绿灯：>1.8 红 / ≥1.2 黄 / 其余绿（>0 才判；产品默认阈值，可调）；
- 难度指标直出 avg_over_line / line_trust / value_status（非 observed 降级展示）；
- 统考净名额（口径 B'）：`fact_plan_2027.plan_excludes_exempt=1` 时 `plan_count`
  即统考净名额——**禁减 includes_exempt**（TEXT 枚举，数值减法=类型错误）；
  exempt_ratio 优先 total_plan_count 口径，回退 plan_count+exempt_count；
  双零 → None + 「仅公布统考名额，推免未单列」（62,757 行为此形态，禁算 0%）；
- 一志愿保护率/调剂依赖度：库内 `n_first_choice/n_transfer` 全 NULL
  （2026-11-29 审计六列全 0），诚实输出 `value_status='未采集'`，禁输出比率。
"""
from __future__ import annotations

import math
from typing import Any

from kaoyan_agent.tools.db import query_admission_difficulty, query_plan_2027

RED_THRESHOLD = 1.8
YELLOW_THRESHOLD = 1.2

FIRST_CHOICE_UNCOLLECTED: dict[str, Any] = {
    "n_first_choice": None,
    "n_transfer": None,
    "value_status": "未采集",
    "note": "一志愿/调剂录取人数库内未采集，保护率与调剂依赖度暂不可算",
}


def traffic_light(ratio: Any) -> dict | None:
    """复录比红绿灯。None/非法/非正值返回 None（不展示）。"""
    try:
        r = float(ratio)
    except (TypeError, ValueError):
        return None
    if r <= 0 or not math.isfinite(r):  # inf/nan 防御：非法 JSON 会在序列化层炸穿 fail-open
        return None
    if r > RED_THRESHOLD:
        return {"level": "red", "label": "复录比红灯：复试竞争激烈", "ratio": r}
    if r >= YELLOW_THRESHOLD:
        return {"level": "yellow", "label": "复录比黄灯：竞争适中", "ratio": r}
    return {"level": "green", "label": "复录比绿灯：竞争温和", "ratio": r}


def exempt_quota(plan_row: dict) -> dict:
    """口径 B'：单条 2027 计划行的统考净名额与推免占比。"""
    pc = plan_row.get("plan_count")
    tpc = plan_row.get("total_plan_count")
    ec = plan_row.get("exempt_count")
    pe = plan_row.get("plan_excludes_exempt")
    out: dict[str, Any] = {
        "unified_exam_quota": pc if pe == 1 else None,
        "total_plan_count": tpc,
        "exempt_count": ec,
        "plan_excludes_exempt": pe,
        "exempt_ratio": None,
        "note": None,
    }
    if pe != 1:
        # 审核修订 C3：对外用产品语言，内部口径细节见 plan_excludes_exempt 字段本身
        out["note"] = "2027 名额口径待核，暂不展示"
        return out
    try:
        if tpc is not None and ec is not None and int(tpc) > 0 and int(ec) > 0:
            out["exempt_ratio"] = round(int(ec) / int(tpc), 3)
        elif pc is not None and ec is not None and int(ec) > 0:
            out["exempt_ratio"] = round(int(ec) / (int(pc) + int(ec)), 3)
        else:
            out["note"] = "仅公布统考名额，推免未单列"
    except (TypeError, ValueError, ZeroDivisionError):
        out["note"] = "推免占比数据异常，暂不展示"
    return out


def admission_pain_points(school: str, year: int | None = None,
                          major_code: str | None = None,
                          db_path=None) -> dict:
    """难度痛点块：复录比红绿灯 + 隐形门槛标签，unverified 诚实降级。"""
    res = query_admission_difficulty(school, major_code=major_code,
                                     year=year, db_path=db_path)
    if res.get("error"):
        # 查询层失败要如实透传，不得静默变空列表（观察性 + 调试性）
        return {"school": school, "year": year, "metrics": [],
                "error": res["error"],
                "first_choice": dict(FIRST_CHOICE_UNCOLLECTED)}
    rows = res.get("rows") or []
    metrics = []
    for r in rows[:20]:
        vs = r.get("value_status")
        ratio = r.get("retest_ratio")
        metrics.append({
            "major_code": r.get("major_code"),
            "year": r.get("year"),
            "retest_ratio": ratio,
            "traffic_light": (traffic_light(ratio)
                              if vs in (None, "observed") else None),
            "value_status": vs,
            "avg_over_line": r.get("avg_over_line"),
            "line_trust": r.get("line_trust"),
        })
    return {"school": school, "year": year, "metrics": metrics,
            "first_choice": dict(FIRST_CHOICE_UNCOLLECTED)}


def plan_pain_points(school: str, major_code: str,
                     db_path=None) -> dict:
    """统考净名额块（审核修订 C2：前缀码/零行不再静默，带产品语言 note）。"""
    note = None
    if major_code and len(str(major_code)) != 6:
        note = "2027 名额查询仅支持 6 位专业码"
        res: dict = {"rows": []}
    else:
        res = query_plan_2027(school, major_code=major_code, db_path=db_path)
    rows = res.get("rows") or []
    quotas = [exempt_quota(r) for r in rows[:10]]
    if not quotas:
        note = note or "2027 计划库内暂无该院该专业行"
    return {"school": school, "major_code": major_code,
            "quotas": quotas, "n_rows": len(rows),
            "note": note, "error": res.get("error")}


def pain_points_block(school: str, year: int | None = None,
                      major_code: str | None = None,
                      db_path=None) -> dict:
    """/api/query 单校路径的痛点聚合块。"""
    return {
        "admission": admission_pain_points(school, year=year,
                                           major_code=major_code,
                                           db_path=db_path),
        "plan_2027": (plan_pain_points(school, major_code, db_path=db_path)
                      if major_code else None),
        "first_choice": dict(FIRST_CHOICE_UNCOLLECTED),
    }
