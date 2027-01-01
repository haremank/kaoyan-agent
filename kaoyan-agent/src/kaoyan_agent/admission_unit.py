# -*- coding: utf-8 -*-
"""P0 / F2-F3：2027 招生单元级候选适配（只读，纯 SQL + Python）。

旧实现把 `(school, major_code)` 当一个候选，把 2027 目录里同专业所有方向行
`SUM(plan_count)`，再用校级复录比兜底；结果 408/809/853、全日制/非全、
不同学院被混成一个“校专业”。本模块按招生单元取样：

    (university_id, department_key, major_code, study_mode,
     exam_signature, direction)

历史线只在同单元可比键内成序列；无法证明的维度保留“未知/待核实”，不当作
满足硬约束，也不把组内多行名额相加。P0 只对 08* 生效；非 08* 仍走旧路径。
"""
from __future__ import annotations

import statistics
import sqlite3
from collections import defaultdict
from typing import Any, Iterable

# 只在这些列存在时才启用单元路径；小夹具/旧 release 自动退回旧逻辑。
_REQUIRED_PLAN_COLS = {
    "department_key", "department_name", "plan_count", "plan_scope",
    "plan_excludes_exempt", "total_plan_count", "exempt_count",
    "exam_subject_codes", "direction_code", "direction_total",
    "direction_truncated", "plan_overlap_risk", "plan_group_key",
}


def has_unit_schema(con) -> bool:
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(fact_plan_2027)")}
    except Exception:
        return False
    return _REQUIRED_PLAN_COLS.issubset(cols)


def _latest3_median(rows: Iterable[tuple[int, float]]) -> float | None:
    by_year: dict[int, list[float]] = defaultdict(list)
    for year, ratio in rows:
        by_year[int(year)].append(float(ratio))
    latest = sorted(by_year, reverse=True)[:3]
    if not latest:
        return None
    return float(statistics.median([statistics.median(by_year[y]) for y in latest]))


def _codes(raw: Any) -> tuple[str, ...]:
    return tuple(sorted(x.strip() for x in str(raw or "").split(",") if x.strip()))


def _has_408(raw: Any) -> bool | None:
    codes = _codes(raw)
    if not codes:
        return None
    return "408" in codes


def _degree_from_code(code: str) -> str | None:
    """2027 目录 degree_type 列可能整列为空；按专业代码首位兜底推断。"""
    c = str(code or "")
    if c[:3] in ("085", "086"):
        return "专业学位"
    if c[:3] in ("080", "081", "082", "083", "087", "089"):
        return "学术学位"
    return None


def _unit_key(uid: int, dept: Any, code: str, mode: Any, exam: Any, direction: Any) -> str:
    return "|".join((
        str(int(uid)), str(dept or "*"), str(code), str(mode or "*"),
        ",".join(_codes(exam)) or "*", str(direction or "*"),
    ))


def _median_line(rows: list[dict]) -> tuple[float | None, int, list[dict]]:
    """按年先中位、再对年中位取中位；返回 (中位, 年数, 引用行)。"""
    if not rows:
        return None, 0, []
    by_year: dict[int, list[float]] = defaultdict(list)
    for r in rows:
        by_year[int(r["year"])].append(float(r["total"]))
    years = sorted(by_year, reverse=True)[:3]
    med = float(statistics.median([statistics.median(by_year[y]) for y in years]))
    picked = [r for r in rows if int(r["year"]) in set(years)]
    picked.sort(key=lambda r: (int(r["year"]), -float(r["total"])))
    return med, len(years), picked


def recommend_units(con, cons: dict, pairs: dict, areas: dict, stats: dict) -> tuple[list[dict], dict]:
    """pairs: {(school_name, major_code): [line,...]}，由旧 _fetch_pairs 提供。

    返回单元候选；stats 增加 unit_mode/unit_rows/unit_groups/no_plan_pairs 等。
    """
    # 只读查询统一按列名取值；调用方连接在函数返回后关闭。
    con.row_factory = sqlite3.Row
    # 只保留 08* 对；调用方已确认全为 08*，这里再兜底一次。
    pair_keys = {(str(name), str(code)) for name, code in pairs if str(code).startswith("08")}
    if not pair_keys:
        stats["unit_mode"] = True
        stats["unit_rows"] = 0
        stats["unit_groups"] = 0
        stats["no_plan_pairs"] = 0
        return [], stats

    # 校名 → uid；同名取最小 uid，保持确定性。
    uid_by_name: dict[str, int] = {}
    for uid, name in con.execute("SELECT university_id, name FROM dim_school ORDER BY university_id"):
        uid_by_name.setdefault(str(name), int(uid))
    uid_to_name = {v: k for k, v in uid_by_name.items()}
    uid_code = {(uid_by_name[n], c) for n, c in pair_keys if n in uid_by_name}
    if not uid_code:
        stats["unit_mode"] = True
        stats["unit_rows"] = 0
        stats["unit_groups"] = 0
        stats["no_plan_pairs"] = 0
        return [], stats

    # 审核 F11：候选集下推到 SQL（临时表 JOIN），避免全表拉取 08* 后再内存过滤；
    # 年份窗口从库内最大年份推导（回退 2026/2027），不再写死 2024-2026。
    con.execute("CREATE TEMP TABLE IF NOT EXISTS _cand_units("
                " uid INTEGER NOT NULL, code TEXT NOT NULL, name TEXT,"
                " PRIMARY KEY(uid, code))")
    con.execute("DELETE FROM _cand_units")
    con.executemany("INSERT OR IGNORE INTO _cand_units(uid, code, name) VALUES(?,?,?)",
                    [(uid, code, uid_to_name.get(uid, "")) for uid, code in sorted(uid_code)])
    try:
        _hi_row = con.execute("SELECT MAX(year) FROM fact_score_line").fetchone()
        hist_hi = int(_hi_row[0]) if _hi_row and _hi_row[0] is not None else 2026
    except Exception:
        hist_hi = 2026
    try:
        _py_row = con.execute("SELECT MAX(year) FROM fact_plan_2027").fetchone()
        plan_year = int(_py_row[0]) if _py_row and _py_row[0] is not None else 2027
    except Exception:
        plan_year = 2027
    hist_lo = hist_hi - 2

    plan_rows = []
    for r in con.execute(
        "SELECT p.university_id, p.department_key, p.department_name, p.major_code,"
        " p.major_name, p.degree_type, p.study_mode, p.plan_scope,"
        " p.plan_excludes_exempt, p.plan_count, p.total_plan_count, p.exempt_count,"
        " p.exam_subject_codes, p.direction_code, p.direction_name, p.direction_total,"
        " p.direction_truncated, p.plan_overlap_risk, p.plan_group_key, p.value_status"
        " FROM fact_plan_2027 p JOIN _cand_units c"
        " ON c.uid=p.university_id AND c.code=p.major_code"
        " WHERE p.year=? AND p.major_code LIKE '08%'", (plan_year,)
    ):
        plan_rows.append(dict(r))

    hist_by_pair: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for r in con.execute(
        "SELECT f.university_id, f.year, f.major_code, f.subject_scheme, f.total,"
        " f.department_key, f.dept_names, f.study_mode, f.special_plan,"
        " f.line_grain, f.value_status, f.evidence"
        " FROM fact_score_line f JOIN _cand_units c"
        " ON c.uid=f.university_id AND c.code=f.major_code"
        " WHERE f.major_code LIKE '08%'"
        " AND f.year BETWEEN ? AND ? AND f.total IS NOT NULL"
        " AND f.value_status <> 'unverified'", (hist_lo, hist_hi)
    ):
        d = dict(r)
        hist_by_pair[(int(d["university_id"]), str(d["major_code"]))].append(d)

    ratio_by_pair: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in con.execute(
        "SELECT v.university_name, v.major_code, v.department_name, v.year,"
        " v.retest_ratio, v.value_status"
        " FROM v_admission_difficulty v JOIN _cand_units c"
        " ON c.name=v.university_name AND c.code=v.major_code"
        " WHERE v.major_code LIKE '08%'"
        " AND v.retest_ratio IS NOT NULL AND v.year BETWEEN ? AND ?",
        (hist_lo, hist_hi)
    ):
        d = dict(r)
        ratio_by_pair[(str(d["university_name"]), str(d["major_code"]))].append(d)

    plan_by_pair: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for p in plan_rows:
        plan_by_pair[(int(p["university_id"]), str(p["major_code"]))].append(p)

    out: list[dict] = []
    unknown_n = 0
    no_plan_pairs = 0
    for (uid, code) in sorted(uid_code):
        name = uid_to_name.get(uid)
        if not name or (name, code) not in pairs:
            continue
        rows = plan_by_pair.get((uid, code)) or []
        if not rows:
            no_plan_pairs += 1
            continue
        # 按单元键分组：院系 + 专业 + 学习方式 + 考试组合 + 计划口径。
        groups: dict[str, list[dict]] = defaultdict(list)
        for p in rows:
            mode = p.get("study_mode")
            exam = p.get("exam_subject_codes")
            direction = p.get("direction_code") or p.get("direction_name")
            scope = p.get("plan_scope") or "未知"
            # 计划口径为“专业/一级学科”时，多方向行只是同一笔计划的分方向
            # 展示，不能把每行 plan_count 当成独立名额；按口径聚合为一个单元。
            direction_key = "*" if scope in ("专业", "一级学科") else direction
            k = _unit_key(uid, p.get("department_key") or p.get("department_name"),
                          code, mode, exam, f"{direction_key}|{scope}")
            groups[k].append(p)

        for ukey, grows in groups.items():
            # 全是 0 名额 → 停招/仅推免，剔除统考候选。
            positive = [p for p in grows if p.get("plan_count") not in (None, 0)]
            if not positive and all(p.get("plan_count") == 0 for p in grows):
                continue
            first = grows[0]
            g_scope = first.get("plan_scope") or "未知"
            modes = {str(p.get("study_mode") or "") for p in grows}
            exams = {str(p.get("exam_subject_codes") or "") for p in grows}
            degrees = {str(p.get("degree_type") or "") for p in grows}
            depts = {str(p.get("department_name") or "") for p in grows}
            dirs = {str(p.get("direction_code") or p.get("direction_name") or "") for p in grows}
            mode = next(iter(modes)) if len(modes) == 1 else "*"
            exam = next(iter(exams)) if len(exams) == 1 else "*"
            degree = next(iter(degrees)) if len(degrees) == 1 else "*"
            dept = next(iter(depts)) if len(depts) == 1 else "*"
            direction = (next(iter(dirs)) if len(dirs) == 1 and g_scope not in ("专业", "一级学科")
                         else None)
            directions = sorted(x for x in dirs if x)
            dept_key = first.get("department_key")
            needs_review: list[str] = []
            if mode in ("", "*"):
                needs_review.append("学习方式未知")
            if exam in ("", "*"):
                needs_review.append("考试科目组合未知")
            if not dept or dept == "*":
                needs_review.append("院系未知")
            flags: list[str] = []
            if degree in ("", "*"):
                inferred = _degree_from_code(code)
                if inferred:
                    degree = inferred
                else:
                    flags.append("学位类型未知")

            # ---- 硬约束：已知冲突直接剔除；未知进待核实 ----
            skip = False
            if cons.get("study_modes"):
                req = set(cons["study_modes"])
                if mode in ("全日制", "非全日制"):
                    if mode not in req:
                        skip = True
                elif mode in ("", "*"):
                    needs_review.append("学习方式与约束无法核对")
            if cons.get("degree_type"):
                req = cons["degree_type"]
                if degree in ("学术学位", "专业学位"):
                    if degree != req:
                        skip = True
                elif degree in ("", "*"):
                    needs_review.append("学位类型与约束无法核对")
            if cons.get("exam_408") is not None:
                has = _has_408(exam)
                if has is None:
                    needs_review.append("408 与约束无法核对")
                elif bool(has) != bool(cons["exam_408"]):
                    skip = True
            if skip:
                continue

            # ---- 名额：单行净额；多行/共享/截断只给组总额或未知 ----
            quota = None
            quota_scope = "unknown"
            quota_display = None
            if len(grows) == 1:
                p = grows[0]
                pc = p.get("plan_count")
                if pc is not None:
                    quota_display = int(pc)
                    if p.get("plan_excludes_exempt") == 1:
                        quota, quota_scope = int(pc), "unit_net"
                    elif (
                        p.get("exempt_count") is not None
                        and int(pc) >= int(p["exempt_count"])
                        and (
                            p.get("plan_excludes_exempt") == 0
                            or (p.get("total_plan_count") is not None and int(p["total_plan_count"]) == int(pc))
                        )
                    ):
                        quota, quota_scope = int(pc) - int(p["exempt_count"]), "unit_net_calc"
                    else:
                        quota_scope = "gross_unconfirmed"
                        flags.append("名额未扣推免·未确认")
            else:
                pcounts = {int(p["plan_count"]) for p in grows
                           if p.get("plan_count") is not None}
                totals = {int(p["direction_total"]) for p in grows if p.get("direction_total") is not None}
                tplan = {int(p["total_plan_count"]) for p in grows if p.get("total_plan_count") is not None}
                if g_scope in ("专业", "一级学科") and len(pcounts) == 1:
                    # 57 是专业级总计划，3 个方向行重复携带；只能展示一次组总额。
                    quota_display = next(iter(pcounts))
                elif len(totals) == 1 and next(iter(totals)) > 0:
                    quota_display = next(iter(totals))
                elif len(tplan) == 1 and next(iter(tplan)) > 0:
                    quota_display = next(iter(tplan))
                quota_scope = "group_total" if quota_display is not None else "unknown"
                flags.append("同组多方向行·净名额未确认")
            if any(p.get("plan_overlap_risk") == 1 for p in grows) or any(
                    p.get("direction_truncated") == 1 for p in grows):
                quota = None
                quota_scope = "group_total" if quota_display is not None else "unknown"
                flags.append("计划组共享/截断")
            if quota == 0:
                continue
            if quota is None:
                needs_review.append("净名额未确认")

            # ---- 历史线：同院系/同学习方式优先，缺失才退校专业口径 ----
            hist = hist_by_pair.get((uid, code)) or []
            unit_hist, pair_hist = [], []
            schemes: set[str] = set()
            dept_unverified = False
            for h in hist:
                hmode = str(h.get("study_mode") or "")
                if mode in ("全日制", "非全日制"):
                    if hmode in ("全日制", "非全日制") and hmode != mode:
                        continue
                    if hmode not in ("全日制", "非全日制", "不限", "未列", ""):
                        continue
                hdept = h.get("department_key")
                hdept_ok = False
                if dept_key in (None, 0, ""):
                    hdept_ok = True
                elif hdept not in (None, 0, ""):
                    hdept_ok = str(hdept) == str(dept_key)
                else:
                    dept_unverified = True
                sp = str(h.get("special_plan") or "")
                if sp and sp not in ("普通", "无", "None"):
                    continue
                pair_hist.append(h)
                schemes.add(str(h.get("subject_scheme") or "常规"))
                if hdept_ok:
                    unit_hist.append(h)
            # F1/F2：历史分制不得混算。多套分制时优先取最新年份的“常规”；
            # 最新年也只有多套且无“常规” → 不给数值中位，进待核实。
            if len(schemes) > 1 and pair_hist:
                latest_year = max(int(h["year"]) for h in pair_hist)
                latest_schemes = {
                    str(h.get("subject_scheme") or "常规")
                    for h in pair_hist if int(h["year"]) == latest_year
                }
                chosen = ("常规" if "常规" in latest_schemes
                          else next(iter(latest_schemes)) if len(latest_schemes) == 1
                          else None)
                if chosen:
                    unit_hist = [h for h in unit_hist
                                 if str(h.get("subject_scheme") or "常规") == chosen]
                    pair_hist = [h for h in pair_hist
                                 if str(h.get("subject_scheme") or "常规") == chosen]
                    flags.append(f"历史分制多套·取{chosen}")
                else:
                    unit_hist, pair_hist = [], []
                    flags.append("历史分制混合·未算中位")
            median, hist_years, picked = _median_line(unit_hist)
            hist_scope = "unit"
            # 同院系历史不足 3 年时，若校专业口径年数更多则退口径并明示；
            # 单年院系线不足以支撑“同单元 3 年”结论。
            if median is None or hist_years < 3:
                pmed, pyears, ppicked = _median_line(pair_hist)
                if pmed is not None and (median is None or pyears > hist_years):
                    median, hist_years, picked = pmed, pyears, ppicked
                    hist_scope = "pair"
                    flags.append("历史为校专业口径")
            if median is None:
                hist_scope = "none"
                needs_review.append("缺同口径历史院线")
            elif hist_scope == "unit" and dept_unverified:
                flags.append("历史院系未证实")

            # ---- 复录比：同年同院系优先；不用校级值填专业级 ----
            rr = None
            rr_scope = "none"
            rr_rows = ratio_by_pair.get((name, code)) or []
            unit_rr, pair_rr = [], []
            for d in rr_rows:
                rd = str(d.get("department_name") or "")
                if dept and dept != "*" and rd:
                    if rd != dept:
                        continue
                    unit_rr.append((int(d["year"]), float(d["retest_ratio"])))
                elif dept and dept != "*" and not rd:
                    pair_rr.append((int(d["year"]), float(d["retest_ratio"])))
                else:
                    pair_rr.append((int(d["year"]), float(d["retest_ratio"])))
            if unit_rr:
                rr = _latest3_median(unit_rr)
                rr_scope = "unit"
            elif pair_rr:
                rr = _latest3_median(pair_rr)
                rr_scope = "school_major"
                flags.append("复录比院系未证实")

            # ---- 覆盖度：显式证据加权，不再用 0.88 兜底 ----
            cov = 0.0
            if hist_scope == "unit":
                cov += 0.35 if hist_years >= 3 else 0.22 if hist_years == 2 else 0.08
            elif hist_scope == "pair":
                cov += 0.15
            if quota is not None:
                cov += 0.20
            elif quota_display is not None:
                cov += 0.05
            if rr_scope == "unit":
                cov += 0.20
            elif rr_scope == "school_major":
                cov += 0.10
            if str(first.get("value_status") or "") == "observed":
                cov += 0.15
            if exam not in ("", "*"):
                cov += 0.10
            if dept and dept != "*":
                cov += 0.05
            cov = round(min(1.0, cov), 2)

            safe_eligible = bool(
                hist_scope == "unit" and hist_years >= 3 and quota is not None
                and str(first.get("value_status") or "") == "observed"
                and exam not in ("", "*") and dept and dept != "*"
                and not needs_review
            )
            for reason in needs_review:
                if reason not in flags:
                    flags.append("待核实：" + reason)

            out.append({
                "school": name,
                "university_id": uid,
                "major_code": code,
                "major_name": str(first.get("major_name") or ""),
                "year": hist_hi,
                "quota_year": plan_year,
                "unit_key": ukey,
                "department": dept if dept != "*" else None,
                "department_key": dept_key,
                "direction": direction if direction not in ("", "*") else None,
                "directions": directions,
                "study_mode": mode if mode not in ("", "*") else None,
                "exam_signature": exam if exam not in ("", "*") else None,
                "degree_type": degree if degree not in ("", "*") else None,
                "plan_scope": first.get("plan_scope"),
                "plan_status": str(first.get("value_status") or "unknown"),
                "median_line": median,
                "history_years": hist_years,
                "history_scope": hist_scope,
                "history_lines": [
                    {"year": int(h["year"]), "line": float(h["total"]),
                     "department_key": h.get("department_key"),
                     "study_mode": h.get("study_mode")}
                    for h in picked
                ],
                "quota": quota,
                "quota_display": quota_display,
                "quota_scope": quota_scope,
                "retest_ratio": rr,
                "retest_scope": rr_scope,
                "area": areas.get((name, code)),
                "coverage": cov,
                "safe_eligible": safe_eligible,
                "unit_mode": True,
                "needs_review": bool(needs_review),
                "review_reason": "；".join(needs_review) if needs_review else None,
                "risk_flags": flags,
                "evidence": [],
            })
            if needs_review:
                unknown_n += 1

    stats["unit_mode"] = True
    stats["unit_rows"] = len(plan_rows)
    stats["unit_groups"] = len(out)
    stats["no_plan_pairs"] = no_plan_pairs
    stats["unknown_units"] = unknown_n
    stats["school_quota_fallback"] = []
    return out, stats
