"""T007a: 判断引擎机制层（打分卡 v1.2，与《多因素综合评判体系与回测报告》对齐）。

规则预算 12 条（校准治理条款 §七）：L5+B5 十因子 + 事件直通 + 传播消解；
层级修正子与迁移旗标并入直通与 B1 适用条件，作披露项不作判定依据。

铁律：因子只从 DB 溯源行计算；定性输入（传播度/报考激增）经参数显式传入，
缺省为 0（缺输入不打满分，绝不插值）；小池 k≤10 输出"不可识别"；
事件年不走加权卡直通专用行（先验为【经验估计】区间并带层级修正子披露）。
"""
from __future__ import annotations

import json
from datetime import date as _date
from pathlib import Path

from .config import DEFAULT_DB as _DB, connect_catalog_ro, resolve_catalog_db  # A1 + 三库分离
from . import lineage as _lineage      # LINEAGE-20261122-02 R4：血缘池候选

L_WEIGHTS = {"L1": 25, "L2": 20, "L3": 20, "L4": 20, "L5": 15}
B_WEIGHTS = {"B1": 30, "B2": 15, "B3": 10, "B4": 20, "B5": 25}
W_LOW = 10          # 贴线阈值：W≤+10
K_BIG = 60          # L2 大池阈值
K_SMALL = 10        # 小池弃权阈值
K_OK = 40           # L5 盘子充裕阈值
B2_GAP = 60         # B2 与同层同科目中位悬殊阈值
B3_DROP = -15       # B3 上年爆冷阈值
MIGRATE_SYNC = 15   # 迁移贝塔：同池 W 同步变动阈值
STRUCT_MIN_YEARS = 4   # 结构性贴线最少年数
STRUCT_W_MAX = 13      # 结构性贴线 W 上限（判例 12：W≈0-13）

# 层级修正子【待检验假说】：改考校为 CS 强校 → 流入/走平风险（判例 13 语境）
STRONG_SCHOOLS = frozenset({
    "清华大学", "北京大学", "上海交通大学", "浙江大学", "中国科学技术大学",
    "复旦大学", "南京大学", "东南大学", "西安交通大学", "哈尔滨工业大学",
    "北京航空航天大学", "同济大学", "华中科技大学", "电子科技大学",
    "西安电子科技大学", "北京邮电大学",
})

_EVENT_ROW = {
    "prior_fall": [0.70, 0.85],      # P(显著回落)【经验估计】
    "prior_cold": [0.40, 0.55],      # P(爆冷级)【经验估计】
}


def _w_seq(rows: list[dict]) -> dict[int, int]:
    return {r["year"]: r["score_w"] for r in rows}


def _deltas(w: dict[int, int | None]) -> dict[int, int]:
    # W=NULL（该年无行级 ref，诚实空）的年份不产 ΔW——与 None 相减会
    # TypeError（P6 golden 实测：底座约 0.8% 行缺年度 ref 时触发）。
    ys = sorted(w)
    out: dict[int, int] = {}
    for prev, y in zip(ys, ys[1:]):
        if w[prev] is None or w[y] is None:
            continue
        out[y] = w[y] - w[prev]
    return out


def _quota_k(v) -> int | None:
    """统考名额解析：core 视图（db.py）输出 int；历史 JSON 串（{"统考": n}）兼容。

    终审 P0：db.py 已改输出 SUM(plan_count) 为 int，本处仍 json.loads(int)
    → TypeError 被吞 → k 恒 None → 小池弃权（<=10→不可识别）与 L2/L5 全失真。
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())          # G-08：纯数字串历史行不再静默 None
    if isinstance(v, str) and v.strip():
        try:
            q = json.loads(v)
        except (ValueError, TypeError):
            return None
        k = q.get("统考") if isinstance(q, dict) else None
        return k if isinstance(k, int) else None
    return None


def _k_from_quota(rows: list[dict], target_year: int) -> int | None:
    """统考名额：取目标年 统考；缺 → None（不插值）。"""
    for r in rows:
        if r["year"] == target_year and r.get("quota"):
            k = _quota_k(r["quota"])
            if k is not None:
                return k
    return None


def _prev_year(rows: list[dict], target_year: int) -> dict | None:
    cands = [r for r in rows if r["year"] < target_year]
    return max(cands, key=lambda r: r["year"]) if cands else None


def l1_water(rows: list[dict], target_year: int, pool_w_median: float | None,
             pool_w_sd: float | None) -> float:
    cur = next((r["score_w"] for r in rows if r["year"] == target_year), None)
    if cur is None:
        return 0.0
    if cur <= W_LOW:
        return 1.0
    if pool_w_median is not None and pool_w_sd is not None and cur < pool_w_median - pool_w_sd:
        return 1.0
    return 0.0


def l2_pool(k: int | None) -> float:
    if k is None:
        return 0.5   # 盘子缺输入（v1.1 北邮行口径）
    return 1.0 if k >= K_BIG else 0.0


def l5_pan(k: int | None, prev_k: int | None) -> float:
    if k is None:
        return 0.5
    if k >= K_OK:
        return 1.0
    if prev_k is not None and k > prev_k:
        return 1.0   # 当年扩招
    return 0.0


def b2_gap(cur_w: int | None, pool_w_median: float | None) -> float:
    if cur_w is None or pool_w_median is None:
        return 0.0
    return 1.0 if cur_w - pool_w_median > B2_GAP else 0.0


def b3_prev_cold(rows: list[dict], target_year: int) -> float:
    dw = _deltas(_w_seq(rows)).get(target_year)
    return 1.0 if (dw is not None and dw <= B3_DROP) else 0.0


def structural_line(rows: list[dict], as_of_year: int | None = None) -> bool:
    # W=NULL（该年无行级国家线参照）不参与结构线判定——None 与阈值比较会
    # TypeError（agy 深审对源核实，与 _deltas 同款缺口）。
    # FEAT-20261125-01 审核修复：取消 year <= 2026 硬编码，默认取当年。
    cutoff = int(as_of_year) if as_of_year is not None else _date.today().year
    ws = [r["score_w"] for r in rows
          if r["year"] <= cutoff and r.get("score_w") is not None]
    return len(ws) >= STRUCT_MIN_YEARS and all(w <= STRUCT_W_MAX for w in ws)


def _input_year(rows: list[dict], target_year: int) -> int | None:
    """打分输入年 = 目标年有行则目标年，否则最近可得历史年（打分表口径：
    用 2026 已核数据判 2027 周期）。无任何历史行 → None。"""
    years = sorted(r["year"] for r in rows)
    if not years:
        return None
    if target_year in years:
        return target_year
    hist = [y for y in years if y < target_year]
    return hist[-1] if hist else None


def _detect_change_event(breaks: list | None, change_year: int | None,
                         target_year: int) -> bool:
    """改考 408 事件：①科目口径「断点」登记（年份==目标年 且 改到 408 系）；或
    ②显式 change_year==目标年。混合→408 等口径漂移不算事件（防东华型误报）。"""
    _408 = ("11408", "22408", "408未定", "408")
    if change_year == target_year:
        return True
    for b in breaks or []:
        try:
            if int(b.get("年份")) == target_year and any(
                    k in str(b.get("到", "")) for k in _408):
                return True
        except (TypeError, ValueError):
            continue
    return False


def run_checks(rows: list[dict], target_year: int,
               qualitative: dict | None = None,
               change_year: int | None = None,
               pool: dict | None = None,
               school: str | None = None,
               breaks: list | None = None) -> dict:
    """因子计算 + 旗标。输入年 = 最近可得年（目标年有行则用目标年）。
    qualitative: {L4, B1_spread, B4_spread, B5_uplift}（定性输入，缺省 0/None=缺）；
    pool: pool_prior 输出（pool_w_median/sd/dw_median[_recent]/n）。"""
    q = qualitative or {}
    w = _w_seq(rows)
    input_year = _input_year(rows, target_year)
    cur = w.get(input_year) if input_year is not None else None
    prev_dw = _deltas(w).get(input_year) if input_year is not None else None
    k = _k_from_quota(rows, input_year) if input_year is not None else None
    prev_row = _prev_year(rows, input_year) if input_year is not None else None
    prev_k = None
    if prev_row is not None and prev_row.get("quota"):
        prev_k = _quota_k(prev_row["quota"])
    change_event = _detect_change_event(breaks, change_year, target_year)
    pool_w_median = (pool or {}).get("pool_w_median")
    pool_w_sd = (pool or {}).get("pool_w_sd")
    pool_dw_median = (pool or {}).get("pool_dw_median")
    pool_dw_recent = (pool or {}).get("pool_dw_median_recent")

    migrate = bool(pool_dw_recent is not None and pool_dw_recent >= MIGRATE_SYNC)
    structural = structural_line(rows, as_of_year=input_year)
    l1 = l1_water(rows, input_year, pool_w_median, pool_w_sd) if input_year is not None else 0.0
    factors = {
        "L1": l1,
        "L2": l2_pool(k),
        "L3": 1.0 if (change_year is not None and change_year == target_year + 1) else 0.0,
        "L4": min(max(float(q.get("L4", 0.0)), 0.0), 1.0),
        "L5": l5_pan(k, prev_k),
        "B1": 1.0 if (cur is not None and cur <= W_LOW
                      and (prev_k is None or (k is not None and k > prev_k))
                      and q.get("B1_spread")) else 0.0,
        "B2": b2_gap(cur, pool_w_median),
        "B3": b3_prev_cold(rows, input_year) if input_year else 0.0,
        "B4": 1.0 if (cur is not None and cur <= W_LOW and q.get("B4_spread")) else 0.0,
        "B5": 1.0 if (q.get("B5_uplift") is not None and q["B5_uplift"] >= 0.30) else 0.0,
    }
    strong = school in STRONG_SCHOOLS
    return {
        "school": school,
        "target_year": target_year, "input_year": input_year, "cur_w": cur,
        "prev_dw": prev_dw,
        "k": k, "prev_k": prev_k, "factors": factors,
        "flags": {"migrate_beta": migrate, "structural_line": structural,
                  "event_year": bool(change_event),
                  "input_year": input_year,
                  "strong_school": strong},
        "notes": ["宏观报名数为背景板不进打分卡（v1.2 条件化）",
                  "CI 为构成不变前提下限，非预测区间（v1.2 噪声表降格）"],
    }


def pool_prior(school: str, major_code: str | None, target_year: int,
               db_path: Path | None = None) -> dict:
    """同科目大池先验（Phase 0 池 = 同 major_code 全库；层细分 Phase 1）。
    返回 point(ΔW 中位)/ci(p25,p75)/n + 池 W 中位/σ（目标年前一年）。"""
    db = Path(db_path) if db_path is not None else resolve_catalog_db(_DB)
    out = {"point": None, "ci": None, "n": 0, "pool_w_median": None,
           "pool_w_sd": None, "pool_dw_median": None, "pool_dw_median_recent": None,
           "input_year": target_year - 1, "tool": "pool_prior"}
    if not db.exists():
        return out
    con = connect_catalog_ro(db)
    try:
        # R51：一次取回同池全部 (raw_key, year, score_w)，内存分组——原实现对每个
        # raw_key 单独 SELECT（审计 D4-F3：65 keys → 65 查询）。
        # AGENT-CORE：池样本走 v_score_line_effective 权威口径（dept_line_max 优先，
        # 无院线回退 school_line——校线也是真实线值），W=线值-国家线。
        # national_total_ref 是**行级（按学科门类）**参照——必须按 major_code 对齐
        # 取 MAX，全校聚合会把 400 分制/医学门类的 ref 污染进工学码（实测 260→351）。
        # 分组键含 subject_scheme：同码跨制式（300分制/199管综）不得混池。
        # nref 聚合还须含 year：漏年维度会把跨年 MAX 当国家线（实测经济学门类
        # 各年全显示 360=2022 线；ΔW 也就混入伪变动）。
        has_mvp = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mv_score_panel'"
        ).fetchone() is not None
        if has_mvp:
            base = (
                "SELECT e.university_id || '|' || e.major_code || '|' || e.subject_scheme"
                " AS raw_key, e.year, e.score_w"
                " FROM mv_score_panel e"
                " WHERE e.has_nref = 1 AND e.score_raw IS NOT NULL"
            )
        else:
            base = (
                "SELECT e.university_id || '|' || e.major_code || '|' || e.subject_scheme"
                " AS raw_key, e.year,"
                " COALESCE(e.dept_line_max, e.school_line) - f.nref AS score_w"
                " FROM v_score_line_effective e JOIN ("
                "  SELECT fs.university_id, fs.major_code, fs.year,"
                "         MAX(fs.national_total_ref) AS nref"
                "  FROM fact_score_line fs"
                "  WHERE fs.value_status IN ('observed','derived')"
                "    AND fs.national_total_ref IS NOT NULL"
                "  GROUP BY fs.university_id, fs.major_code, fs.year) f"
                "  ON f.university_id = e.university_id AND f.major_code = e.major_code"
                " AND f.year = e.year"
                " WHERE COALESCE(e.dept_line_max, e.school_line) IS NOT NULL"
            )
        school_ne = ("e.university_id!="
                     "(SELECT university_id FROM dim_school WHERE name=?)")

        def _collect(rws: list[tuple]) -> tuple[list, list, list]:
            groups: dict[str, list[tuple[int, int]]] = {}
            for k, y, w in rws:
                # PIT：目标年及未来行不得进入先验，即使脏库已提前写入。
                if y >= target_year:
                    continue
                groups.setdefault(k, []).append((y, w))
            dw_list, w_prev_list, dw_recent = [], [], []
            input_year = target_year - 1
            for ys in groups.values():
                wmap = dict(ys)
                if input_year in wmap:
                    w_prev_list.append(wmap[input_year])
                for (y1, w1), (y2, w2) in zip(ys, ys[1:]):
                    if y2 == y1 + 1:
                        dw_list.append(w2 - w1)
                        if y2 == input_year:
                            dw_recent.append(w2 - w1)
            return dw_list, w_prev_list, dw_recent

        def _apply_stats(dw_list: list, w_prev_list: list,
                         dw_recent: list) -> int:
            dw_list.sort()
            n = len(dw_list)
            if n:
                med = dw_list[n // 2] if n % 2 else (dw_list[n // 2 - 1] + dw_list[n // 2]) / 2
                out["point"] = med
                out["ci"] = [dw_list[max(0, int(n * 0.25))], dw_list[min(n - 1, int(n * 0.75))]]
                out["n"] = n
                out["pool_dw_median"] = med
            if dw_recent:
                dw_recent.sort()
                m = len(dw_recent)
                out["pool_dw_median_recent"] = (
                    dw_recent[m // 2] if m % 2 else (dw_recent[m // 2 - 1] + dw_recent[m // 2]) / 2)
            if w_prev_list:
                w_prev_list.sort()
                m = len(w_prev_list)
                med_w = w_prev_list[m // 2] if m % 2 else (w_prev_list[m // 2 - 1] + w_prev_list[m // 2]) / 2
                out["pool_w_median"] = med_w
                var = sum((x - med_w) ** 2 for x in w_prev_list) / m
                out["pool_w_sd"] = var ** 0.5
            return n

        if major_code is not None:
            rws = con.execute(
                base + " AND e.major_code=? AND " + school_ne
                + " ORDER BY raw_key, e.year", (major_code, school)).fetchall()
        else:
            rws = con.execute(
                base + " AND " + school_ne + " ORDER BY raw_key, e.year",
                (school,)).fetchall()
        dw_list, w_prev_list, dw_recent = _collect(rws)
        n = _apply_stats(dw_list, w_prev_list, dw_recent)
        # LINEAGE-20261122-03 ②（白名单档，用户 2026-11-22 裁定）：
        # - n==0：02 批行为不变（pool_codes 全阶梯兜底）；
        # - n<K_SMALL：仅电子信息大类核心族码（core_pool_codes 白名单，
        #   候选=核心族 4 位码，不含混合父前缀 0854 与临近族）。审计依据：
        #   全量放宽可达 737 码/10.3 万样本（见 _staging/reports/
        #   pool_upgrade_diff_20261122.md），白名单面 ~15 码。
        if major_code is not None and n == 0:
            lin_codes = _lineage.pool_codes(major_code)
            if lin_codes and lin_codes != [major_code]:
                likes = " OR ".join("e.major_code LIKE ?" for _ in lin_codes)
                rws2 = con.execute(
                    base + " AND (" + likes + ") AND e.major_code != ? AND "
                    + school_ne + " ORDER BY raw_key, e.year",
                    [f"{c}%" for c in lin_codes] + [major_code, school]).fetchall()
                dw2, w_prev2, dw_recent2 = _collect(rws2)
                added = len(dw2) + len(w_prev2) + len(dw_recent2)
                if added:
                    n2 = _apply_stats(dw_list + dw2, w_prev_list + w_prev2,
                                      dw_recent + dw_recent2)
                    out["lineage_pool"] = {
                        "codes": lin_codes, "n": n2 or len(w_prev_list),
                        "added": added}
        elif major_code is not None and n < K_SMALL:
            lin_codes = _lineage.core_pool_codes(major_code)
            if lin_codes:
                likes = " OR ".join("e.major_code LIKE ?" for _ in lin_codes)
                rws2 = con.execute(
                    base + " AND (" + likes + ") AND e.major_code != ? AND "
                    + school_ne + " ORDER BY raw_key, e.year",
                    [f"{c}%" for c in lin_codes] + [major_code, school]).fetchall()
                dw2, w_prev2, dw_recent2 = _collect(rws2)
                added = len(dw2) + len(w_prev2) + len(dw_recent2)
                if added:
                    n2 = _apply_stats(dw_list + dw2, w_prev_list + w_prev2,
                                      dw_recent + dw_recent2)
                    out["lineage_pool"] = {
                        "codes": lin_codes, "n": n2 or len(w_prev_list),
                        "added": added, "whitelist": True}
    finally:
        con.close()
    return out


def score_card(checks: dict, prior: dict) -> dict:
    """v1.2 判定：小池弃权 → 事件直通 → 结构性贴线 → 加权 L/B → 阈值五类。
    置信与档位解耦：n<50 只禁"高置信"，可进稳档但带徽标（v3.4 §1）。"""
    f = checks["factors"]
    k = checks["k"]
    out = {"tool": "score_card", "class": None, "L": None, "B": None,
           "confidence": None, "disclosures": [], "prior_event": None}
    if checks.get("cur_w") is None and checks.get("prev_dw") is None:
        # 无任何输入年数据：Tier C 不打分只定性（打分顺序 §六.2）
        out["class"] = "数据不足"
        out["disclosures"].append("无可得输入年 W 观测：Tier C 定性，不打分不插值")
        return out
    if k is not None and k <= K_SMALL:
        out["class"] = "不可识别"
        out["disclosures"].append(f"小池 k={k}≤{K_SMALL}，弃权不做预测（判例 8）")
        return out
    if checks["flags"].get("event_year"):
        out["class"] = "事件年直通"
        out["prior_event"] = dict(_EVENT_ROW, grade="经验估计")
        out["disclosures"].append(
            "事件年直通行（先验【经验估计】，无干净锚点样本——校准治理 §六结果一）")
        if checks["flags"].get("strong_school"):
            out["disclosures"].append(
                "层级修正子【待检验假说】：CS 强校改考年可能流入/走平而非分流"
                "（判例 13，经验格局未定，2027-03 北邮实验点开奖）")
        else:
            out["disclosures"].append(
                "层级修正子【待检验假说】中位侧：改考年分流爆冷风险"
                "（对照样本已失效，仅待检验假说）")
        return out
    if k is None:
        out["disclosures"].append(
            "目标年名额缺失：L2/L5 按缺省 0.5 计入，名额趋势不可核验")
        if f.get("B1") == 1.0:
            out["disclosures"].append(
                "名额缺失，B1 由定性 spread 支撑（名额门无法核验上升，判例 8 例外披露）")
    L = sum(L_WEIGHTS[name] * f[name] for name in L_WEIGHTS)
    B = sum(B_WEIGHTS[name] * f[name] for name in B_WEIGHTS)
    if checks["flags"].get("structural_line"):
        L = min(L, 30.0)
        out["disclosures"].append(
            f"结构性贴线（≥{STRUCT_MIN_YEARS} 年 W≤{STRUCT_W_MAX}）：捡漏分上限 30，"
            "输出稳定性本身（判例 12）")
        out["class"] = "结构性贴线"
        out["L"], out["B"] = round(L, 1), round(B, 1)
        return out
    if f["B4"] == 1.0:
        L *= 0.5
        out["disclosures"].append("传播消解：B4=1 → L×0.5（洼地已填平一半）")
    if checks["flags"].get("migrate_beta"):
        out["disclosures"].append(
            f"迁移贝塔旗标：同池 ΔW 中位 ≥+{MIGRATE_SYNC}，单校均值回复先验暂停（判例 5）")
    if checks.get("prev_dw") is not None and checks["prev_dw"] <= B3_DROP:
        out["disclosures"].append(
            f"上年爆冷 ΔW={checks['prev_dw']}：均值回复预期，回复目标=前平台非新高（判据 3）")
    if B >= 30:
        out["class"] = "避让"
    elif L > 60:
        out["class"] = "捡漏候选"
    elif L >= 40:
        out["class"] = "观察"
    else:
        out["class"] = "稳健"
    out["L"], out["B"] = round(L, 1), round(B, 1)
    n = prior.get("n") or 0
    if n < 50:
        out["confidence"] = f"中等样本置信（n={n}，先验 CI {prior.get('ci')}）"
        out["disclosures"].append("n<50：可进稳档但禁挂高置信徽标（v3.4 梯度与置信解耦）")
    else:
        out["confidence"] = f"样本 n={n}，先验 CI {prior.get('ci')}"
    return out


def run_checks_tool(rows: list[dict], target_year: int,
                    qualitative: dict | None = None,
                    change_year: int | None = None,
                    pool: dict | None = None,
                    school: str | None = None,
                    breaks: list | None = None) -> dict:
    return run_checks(rows, target_year, qualitative, change_year, pool, school, breaks)


def pool_prior_tool(school: str, major_code: str | None, target_year: int,
                    db_path: Path | None = None) -> dict:
    return pool_prior(school, major_code, target_year, db_path)


def score_card_tool(checks: dict, prior: dict) -> dict:
    return score_card(checks, prior)
