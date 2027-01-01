# -*- coding: utf-8 -*-
"""Target Contract v1 与 Point-in-Time (PIT) 特征截断契约。

冻结口径（PLAN-KAOYAN-P0AB-20261202-01）：
1. 范围：08* 工学（含 08 学术与 0854 专硕），仅限 subject_scheme='常规'，
   剔除 special_plan、quarantine、ambiguous/unverified；
2. 有效院线优先级沿用 v_score_line_effective（dept_line_min > school_line > dept0_line），
   但强制输出 line_type、n_dept_lines、dept_spread 与原始 line_id 证据；
   ambiguous_only / no_visible_line 严禁混入训练真值，只走快照弃权；
3. 主目标 W = effective_line - nat_line_ref（按学校 province_area A/B 与
   08/08#细分/0854 精确对齐），另存 w_a_equiv 仅作跨区对照；
4. 严格 PIT 截断（预测 T+1 时仅消费 year <= T）：
   - fact_score_line / dim_national_line / fact_enrollment: year <= T
   - fact_subject_change: to_year <= T
   - fact_program_event: 基线全量禁用（无公布日期且含 score_derived/platform 回溯派生）。
"""
from __future__ import annotations

import sqlite3
from statistics import median
from typing import Any

TARGET_CONTRACT_VERSION = "v2"
FEATURE_VERSION = "pit_v3"

VALID_LINE_TYPES = ("dept_line", "school_line_only", "dept0_line")
ABSTAIN_LINE_TYPES = ("ambiguous_only", "no_visible_line")
ALL_ALLOWED_SCHEMES = ("常规", "300分制单科", "199管理类联考")
VALID_DISCIPLINE_PREFIXES = tuple(f"{i:02d}" for i in range(1, 15))


def macro_cluster_of(major_code: str, subject_scheme: str) -> str:
    if subject_scheme == "199管理类联考":
        return "mgmt300"
    mc = str(major_code or "")
    if mc.startswith(("07", "08")):
        return "eng_sci"
    if mc.startswith(("09", "10")):
        return "med_agr"
    if mc.startswith(("02", "03", "12")):
        return "econ_law_mgmt500"
    return "humanities_art"


class ContractViolationError(ValueError):
    """违反 Target Contract 或 PIT 时点截断时立即报错（fail-loud）。"""


def _load_national_lines(con: sqlite3.Connection, *, all_cats: bool = False) -> dict[tuple[int, str, str], int]:
    if all_cats:
        rows = con.execute(
            "SELECT year, region, category_key, line_total"
            " FROM dim_national_line"
            " WHERE line_total IS NOT NULL"
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT year, region, category_key, line_total"
            " FROM dim_national_line"
            " WHERE category_key IN ('08', '08#细分', '0854') AND line_total IS NOT NULL"
        ).fetchall()
    return {(int(y), str(reg), str(cat)): int(tot) for y, reg, cat, tot in rows}


def _fallback_nat_line(nat_map: dict[tuple[int, str, str], int],
                       year: int, area: str, major_code: str) -> int | None:
    mc = str(major_code or "")
    if len(mc) >= 4:
        hit4 = nat_map.get((year, area, mc[:4]))
        if hit4 is not None:
            return hit4
    if len(mc) >= 2:
        hit2 = nat_map.get((year, area, mc[:2]))
        if hit2 is not None:
            return hit2
    return None


def extract_target_panel(
    con: sqlite3.Connection,
    *,
    major_prefix: str = "08",
    max_year: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """从只读库抽取 Target Contract 面板（支持 '08' 单前缀或 'all' 全 14 门类）。

    返回 (valid_rows, abstain_rows)：
    - valid_rows：满足口径的观测行（含完整 W、line_type 与 line_id 证据）；
    - abstain_rows：ambiguous_only / no_visible_line / 分制异常行（供快照标记弃权，不入训练）。
    """
    is_all = str(major_prefix or "").strip().lower() in ("", "all", "*")
    allowed_schemes = ALL_ALLOWED_SCHEMES if is_all else ("常规",)
    nat_map = _load_national_lines(con, all_cats=is_all)
    year_cond = " AND v.year <= ?" if max_year is not None else ""

    if is_all:
        eff_params: list[Any] = ([int(max_year)] if max_year is not None else [])
        eff_where = " WHERE 1=1" + year_cond
        f_params: list[Any] = []
        f_year_cond = ""
        if max_year is not None:
            f_year_cond = " AND year <= ?"
            f_params.append(int(max_year))
        f_prefix_cond = ""
    else:
        eff_params = [len(major_prefix), major_prefix]
        if max_year is not None:
            eff_params.append(int(max_year))
        eff_where = " WHERE substr(v.major_code, 1, ?) = ?" + year_cond
        f_params = [len(major_prefix), major_prefix]
        f_year_cond = ""
        if max_year is not None:
            f_year_cond = " AND year <= ?"
            f_params.append(int(max_year))
        f_prefix_cond = "substr(major_code, 1, ?) = ? AND "

    # 1) 从 v_score_line_effective 取标准聚合骨架（含 caliber、dept 跨度与无效口径标记）
    eff_rows = con.execute(
        "SELECT v.university_id, v.year, v.major_code, v.subject_scheme,"
        " v.dept_line_min, v.dept_line_max, v.n_dept_lines,"
        " v.school_line, v.dept0_line, v.caliber,"
        " d.name, COALESCE(d.province_area, 'A'),"
        " COALESCE(d.is_985, 0), COALESCE(d.is_211, 0), COALESCE(d.is_self_line, 0),"
        " COALESCE(m.canonical_name, v.major_code)"
        " FROM v_score_line_effective v"
        " JOIN dim_school d ON d.university_id = v.university_id"
        " LEFT JOIN dim_major m ON m.code = v.major_code"
        + eff_where,
        eff_params,
    ).fetchall()

    # 2) 从 fact_score_line 预载合格明细行，精确还原胜出层级的 national_total_ref 与 line_id 证据
    scheme_ph = ",".join("?" * len(allowed_schemes))
    fact_rows = con.execute(
        "SELECT line_id, university_id, year, major_code, subject_scheme,"
        " department_key, line_grain, total, national_total_ref, w_value,"
        " source_id, evidence"
        " FROM fact_score_line"
        f" WHERE {f_prefix_cond}subject_scheme IN ({scheme_ph})"
        " AND special_plan IS NULL"
        " AND value_status IN ('observed', 'derived')"
        " AND (note IS NULL OR note NOT LIKE '%quarantine_%')" + f_year_cond,
        [*f_params[: (2 if not is_all else 0)], *allowed_schemes, *f_params[(2 if not is_all else 0) :]],
    ).fetchall()

    fact_idx: dict[tuple[int, int, str, str], list[tuple]] = {}
    for fr in fact_rows:
        key = (int(fr[1]), int(fr[2]), str(fr[3]), str(fr[4]))
        fact_idx.setdefault(key, []).append(fr)

    valid_rows: list[dict[str, Any]] = []
    abstain_rows: list[dict[str, Any]] = []

    for r in eff_rows:
        (uid, year, code, scheme, d_min, d_max, n_dept, s_line, d0_line,
         caliber, school_name, area, is_985, is_211, is_self, major_name) = r
        year = int(year)
        uid = int(uid)
        code = str(code)
        scheme = str(scheme)
        caliber = str(caliber)
        area = "B" if str(area).upper() == "B" else "A"

        # 不属于当前口径分制或非正规 01-14 门类代码（剔除 00/19/57 等异常脏代码）直接跳过
        if scheme not in allowed_schemes or code[:2] not in VALID_DISCIPLINE_PREFIXES:
            continue

        scale = 300 if scheme == "199管理类联考" else 500
        base = {
            "university_id": uid,
            "school_name": str(school_name),
            "major_code": code,
            "major_name": str(major_name),
            "year": year,
            "subject_scheme": scheme,
            "full_score_scale": scale,
            "macro_cluster": macro_cluster_of(code, scheme),
            "line_type": caliber,
            "nat_line_region": area,
            "is_985": 1 if int(is_985 or 0) == 1 else 0,
            "is_211": 1 if int(is_211 or 0) == 1 else 0,
            "is_self_line": 1 if int(is_self or 0) == 1 else 0,
            "n_dept_lines": int(n_dept or 0),
        }

        if caliber in ABSTAIN_LINE_TYPES:
            abstain_rows.append({
                **base,
                "effective_line": None,
                "nat_line_ref": None,
                "w_value": None,
                "w_a_equiv": None,
                "dept_spread": None,
                "evidence_refs": [],
            })
            continue

        if caliber not in VALID_LINE_TYPES:
            raise ContractViolationError(f"未知 caliber={caliber!r} at {(uid, year, code)}")

        cands = fact_idx.get((uid, year, code, scheme), [])
        if caliber == "dept_line":
            eff_line = int(d_min)
            spread = int(d_max) - int(d_min) if d_max is not None else 0
            # 当同一专业下存在多个院系且分差>=25分时（如南航/东南 卓越工程师学院/国际学院低线 vs 主学院高线），
            # 改取主招生线（非国际/中外合作/卓越工程师的常规院系中位线），避免单学院低线把暴热概率虚假抬高。
            if spread >= 25 and int(n_dept or 0) >= 2:
                dept_best: dict[int, int] = {}
                for fr in cands:
                    dk_i = int(fr[5] or 0)
                    if dk_i != 0 and fr[6] != "校线" and fr[7] is not None:
                        v = int(fr[7])
                        if dk_i not in dept_best or v > dept_best[dk_i]:
                            dept_best[dk_i] = v
                if len(dept_best) >= 2:
                    # Prefer median across departments (for 2 depts, take higher/main college rather than extreme low)
                    vals_sorted = sorted(dept_best.values())
                    med_idx = len(vals_sorted) // 2
                    eff_line = int(vals_sorted[med_idx])
                    winners = [fr for fr in cands
                               if int(fr[5] or 0) != 0 and fr[6] != "校线" and int(fr[7]) == eff_line]
                else:
                    winners = [fr for fr in cands
                               if int(fr[5] or 0) != 0 and fr[6] != "校线" and int(fr[7]) == eff_line]
            else:
                winners = [fr for fr in cands
                           if int(fr[5] or 0) != 0 and fr[6] != "校线" and int(fr[7]) == eff_line]
        elif caliber == "school_line_only":
            eff_line = int(s_line)
            spread = 0
            winners = [fr for fr in cands
                       if int(fr[5] or 0) == 0 and fr[6] == "校线" and int(fr[7]) == eff_line]
        else:  # dept0_line
            eff_line = int(d0_line)
            spread = 0
            winners = [fr for fr in cands
                       if int(fr[5] or 0) == 0 and fr[6] != "校线" and int(fr[7]) == eff_line]

        if (scale == 500 and not (200 <= eff_line <= 460)) or (
            scale == 300 and not (110 <= eff_line <= 285)
        ):
            abstain_rows.append({
                **base,
                "abstain_reason_override": "scale_mismatch",
                "effective_line": None,
                "nat_line_ref": None,
                "w_value": None,
                "w_a_equiv": None,
                "dept_spread": None,
                "evidence_refs": [],
            })
            continue

        nat_ref = None
        for fr in winners:
            if fr[8] is not None:
                nat_ref = int(fr[8])
                break
        if nat_ref is None:
            nat_ref = _fallback_nat_line(nat_map, year, area, code)
        if nat_ref is None:
            if is_all:
                abstain_rows.append({
                    **base,
                    "abstain_reason_override": "missing_nat_line",
                    "effective_line": None,
                    "nat_line_ref": None,
                    "w_value": None,
                    "w_a_equiv": None,
                    "dept_spread": None,
                    "evidence_refs": [],
                })
                continue
            raise ContractViolationError(f"缺少国家线映射: {(uid, year, code, area)}")

        if scheme == "199管理类联考" and int(nat_ref) > 300:
            abstain_rows.append({
                **base,
                "abstain_reason_override": "nat_line_scale_mismatch",
                "effective_line": None,
                "nat_line_ref": None,
                "w_value": None,
                "w_a_equiv": None,
                "dept_spread": None,
                "evidence_refs": [],
            })
            continue
        w_val = eff_line - nat_ref
        nat_a = _fallback_nat_line(nat_map, year, "A", code)
        w_a_equiv = (eff_line - nat_a) if nat_a is not None else None

        ev_refs = [
            {
                "table": "fact_score_line",
                "line_id": int(fr[0]),
                "source_id": int(fr[10]) if fr[10] is not None else None,
                "year": year,
                "nat_line_ref": nat_ref,
                "evidence": str(fr[11] or "")[:160],
            }
            for fr in winners[:3]
        ]

        row = {
            **base,
            "effective_line": eff_line,
            "nat_line_ref": nat_ref,
            "w_value": w_val,
            "w_a_equiv": w_a_equiv,
            "dept_spread": spread,
            "evidence_refs": ev_refs,
        }
        validate_target_row(row, cutoff_year=max_year, allowed_schemes=allowed_schemes)
        valid_rows.append(row)

    # 1b) 4->6 位专业码父级历史年份无损继承（严格限制：仅补齐早于本码最早年份 py < min_own_year 的历史）
    # 原因：同一年里 4 位校线常比 6 位热门专业线低 10–34 分（非自划线 gt15=44.8%），
    # 绝不能把低校线插在 2023/2026 高分专业线之间造成假暴跌与虚假宽带（如电子科大/西工大 085405/085406）。
    # 例：兰州大学 081200 (min=2021) 补齐 0812 (2018-2020) -> 8年；085404 (min=2023) 补齐 0854 (2020-2021) -> 4年。
    by_pair_valid: dict[tuple[int, str, str], dict[int, dict[str, Any]]] = {}
    for vr in valid_rows:
        pk = (int(vr["university_id"]), str(vr["major_code"]), str(vr["subject_scheme"]))
        by_pair_valid.setdefault(pk, {})[int(vr["year"])] = vr

    inherited_rows: list[dict[str, Any]] = []
    for (uid, mc, sch), yr_map in list(by_pair_valid.items()):
        if len(mc) != 6 or not mc[:4].isdigit():
            continue
        p4_key = (uid, mc[:4], sch)
        p4_map = by_pair_valid.get(p4_key)
        if not p4_map:
            continue
        min_own_year = min(yr_map.keys())
        sample_child = next(iter(yr_map.values()))
        # Only inherit earlier years strictly before min_own_year (never overwrite or sandwich between own years!)
        for py, prow in sorted(p4_map.items()):
            if py >= min_own_year or py in yr_map:
                continue
            if prow.get("full_score_scale") != sample_child.get("full_score_scale"):
                continue
            # Prefer college/major parent lines; allow school_line_only only for early history (<2024)
            # or self-line schools where school_line is close to major_line.
            if prow.get("line_type") == "school_line_only" and py >= 2024 and not sample_child.get("is_self_line"):
                continue
            evs = []
            for e in (prow.get("evidence_refs") or [])[:2]:
                e2 = dict(e)
                e2["inherited_from_parent"] = mc[:4]
                evs.append(e2)
            inh = {
                **prow,
                "major_code": mc,
                "major_name": sample_child["major_name"],
                "line_type": "school_line_only" if prow.get("line_type") == "school_line_only" else "dept0_line",
                "inherited_from_parent": mc[:4],
                "evidence_refs": evs,
            }
            validate_target_row(inh, cutoff_year=max_year, allowed_schemes=allowed_schemes)
            inherited_rows.append(inh)
            yr_map[py] = inh

    if inherited_rows:
        valid_rows.extend(inherited_rows)

    return valid_rows, abstain_rows


def validate_target_row(
    row: dict[str, Any],
    *,
    cutoff_year: int | None = None,
    allowed_schemes: tuple[str, ...] = ("常规",),
) -> None:
    """对单行目标面板执行契约与 PIT 硬校验，异常立即抛 ContractViolationError。"""
    if row.get("subject_scheme") not in allowed_schemes:
        raise ContractViolationError(f"非常规分制禁止入模: {row.get('subject_scheme')!r}")
    if row.get("line_type") not in VALID_LINE_TYPES:
        raise ContractViolationError(f"非法训练 line_type: {row.get('line_type')!r}")
    if cutoff_year is not None and int(row["year"]) > int(cutoff_year):
        raise ContractViolationError(
            f"PIT 泄漏: 行年份 {row['year']} > cutoff_year {cutoff_year}"
        )
    eff = row.get("effective_line")
    nat = row.get("nat_line_ref")
    w = row.get("w_value")
    if eff is None or nat is None or w is None:
        raise ContractViolationError("Target Contract 缺少 effective_line/nat_line_ref/w_value")
    if int(w) != int(eff) - int(nat):
        raise ContractViolationError(
            f"W 口径不一致: w={w} != effective_line({eff}) - nat_line_ref({nat})"
        )


def _tier_code(row: dict[str, Any]) -> int:
    if row.get("is_985"):
        return 3
    if row.get("is_211"):
        return 2
    if row.get("is_self_line"):
        return 2
    return 1


def build_pit_features(
    valid_rows: list[dict[str, Any]],
    con: sqlite3.Connection,
    *,
    cutoff_year: int,
    include_known_shocks_for_year: int | None = None,
) -> dict[tuple[int, str, str], dict[str, Any]]:
    """构造截至 cutoff_year (含) 的严格 PIT 特征字典（用于预测 cutoff_year + 1）。

    强制校验：任何年份 > cutoff_year 的分数行均被硬拒绝/拦截；
    当显式传 `include_known_shocks_for_year` 时，附加招简已知期外生冲击特征
    （如 T+1 扩缩招、推免占比、改考方向），绝不读取 T+1 分数线。
    """
    cutoff_year = int(cutoff_year)
    allowed_for_rows = ALL_ALLOWED_SCHEMES if any(
        r.get("subject_scheme") != "常规" for r in valid_rows
    ) else ("常规",)

    # 仅取 <= cutoff_year 的历史分数线（若调用方传入越界行直接截断+校验）
    by_pair: dict[tuple[int, str, str], list[dict[str, Any]]] = {}
    for r in valid_rows:
        y = int(r["year"])
        if y > cutoff_year:
            continue
        validate_target_row(r, cutoff_year=cutoff_year, allowed_schemes=allowed_for_rows)
        key = (int(r["university_id"]), str(r["major_code"]), str(r["subject_scheme"]))
        by_pair.setdefault(key, []).append(r)

    # 严格 PIT 招生计划（year <= cutoff_year）及推免口径标记（兼容无扩展列的最小夹具库）
    enr_cols = {
        r[1] for r in con.execute("PRAGMA table_info(fact_enrollment)").fetchall()
    }
    has_ex_col = "includes_exempt" in enr_cols
    has_src_col = "source_id" in enr_cols
    has_exam_col = "exam_type" in enr_cols
    has_mode_col = "study_mode" in enr_cols
    ex_expr = "COALESCE(MAX(includes_exempt), '未知')" if has_ex_col else "'未知'"
    enr_map: dict[tuple[int, str, int], int] = {}
    enr_caliber_map: dict[tuple[int, str, int], str] = {}
    # 先读全量作兜底，再用 src=2 统考全日制口径覆盖（避免 2025 src=2 与 src=14 重复相加）
    for uid, yr, code, pcnt, ex_flag in con.execute(
        f"SELECT university_id, year, major_code, SUM(plan_count), {ex_expr}"
        " FROM fact_enrollment"
        " WHERE year <= ? AND plan_count IS NOT NULL AND plan_count >= 0"
        " GROUP BY university_id, year, major_code",
        (cutoff_year,),
    ).fetchall():
        k3 = (int(uid), str(code), int(yr))
        enr_map[k3] = int(pcnt)
        enr_caliber_map[k3] = str(ex_flag or "未知")
    if has_src_col and has_exam_col and has_mode_col:
        for uid, yr, code, pcnt, ex_flag in con.execute(
            f"SELECT university_id, year, major_code, SUM(plan_count), {ex_expr}"
            " FROM fact_enrollment"
            " WHERE year <= ? AND plan_count IS NOT NULL AND plan_count >= 0"
            "   AND source_id = 2 AND exam_type = '统考' AND study_mode = '全日制'"
            " GROUP BY university_id, year, major_code",
            (cutoff_year,),
        ).fetchall():
            k3 = (int(uid), str(code), int(yr))
            enr_map[k3] = int(pcnt)
            enr_caliber_map[k3] = str(ex_flag or "未知")

    # 严格 PIT 科目变更（to_year <= cutoff_year，剔除复核未改考行）
    sc_cols = {r[1] for r in con.execute("PRAGMA table_info(fact_subject_change)").fetchall()}
    sc_sub_flt = " AND COALESCE(subtype, '') <> 'catalog_recheck_unchanged'" if "subtype" in sc_cols else ""
    subj_chg_pairs: set[tuple[int, str]] = {
        (int(uid), str(code or ""))
        for uid, code in con.execute(
            f"SELECT university_id, major_code FROM fact_subject_change WHERE to_year <= ?{sc_sub_flt}",
            (cutoff_year,),
        ).fetchall()
    }

    # 读取口径桥接表（跨口径 26→27 跳变，兼容无该表的最小夹具库）
    bridge_masked_pairs: set[tuple[int, str]] = set()
    if include_known_shocks_for_year == 2027:
        try:
            bridge_masked_pairs = {
                (int(uid), str(code))
                for uid, code in con.execute(
                    "SELECT university_id, major_code FROM enrollment_caliber_bridge"
                    " WHERE jump_verdict = 'cross_caliber_not_comparable_mask_shock'"
                ).fetchall()
            }
        except sqlite3.Error:
            bridge_masked_pairs = set()

    # 复录比与拟录取难度台账（仅 <= cutoff_year）
    diff_map: dict[tuple[str, str], tuple[float | None, float | None]] = {}
    try:
        for sname, mcode, rr, adm_avg in con.execute(
            "SELECT university_name, major_code, retest_ratio, admitted_avg"
            " FROM mv_admission_difficulty WHERE year <= ?"
            " ORDER BY year ASC",
            (cutoff_year,),
        ).fetchall():
            diff_map[(str(sname), str(mcode))] = (
                float(rr) if rr is not None else None,
                float(adm_avg) if adm_avg is not None else None,
            )
    except sqlite3.Error:
        pass

    # 卷型签名（22408 / 11408 / 408 / 199 / self）
    exam_type_map: dict[tuple[int, str], str] = {}
    try:
        for uid, mcode, h11, h22, h408, h199 in con.execute(
            "SELECT university_id, major_code, has_11408, has_22408, has_408, has_199"
            " FROM mv_program_subject_summary"
        ).fetchall():
            if h22:
                et = "22408"
            elif h11:
                et = "11408"
            elif h408:
                et = "408_other"
            elif h199:
                et = "199"
            else:
                et = "self"
            exam_type_map[(int(uid), str(mcode))] = et
    except sqlite3.Error:
        pass

    # 学科评估等级（供风险参考卡使用，不进回归防过拟合）
    _grade_rank = {"A+": 9, "A": 8, "A-": 7, "B+": 6, "B": 5, "B-": 4, "C+": 3, "C": 2, "C-": 1}
    disc_grade_map: dict[tuple[int, str], str] = {}
    disc_rank_map: dict[tuple[int, str], int] = {}
    try:
        for uid, dcode, grd in con.execute(
            "SELECT university_id, discipline_code, grade FROM t_discipline_eval"
        ).fetchall():
            gs = str(grd or "").strip()
            rk = _grade_rank.get(gs, 0)
            k2 = (int(uid), str(dcode or "")[:4])
            if rk > disc_rank_map.get(k2, 0):
                disc_rank_map[k2] = rk
                disc_grade_map[k2] = gs
    except sqlite3.Error:
        pass

    # 一志愿保护率（仅 <= cutoff_year，供风险参考卡使用）
    fc_ratio_map: dict[tuple[int, str], float] = {}
    try:
        for uid, mcode, n_adm, n_fc in con.execute(
            "SELECT university_id, major_code, n_admitted, n_first_choice"
            " FROM v_admission_clean"
            " WHERE year <= ? AND n_admitted > 0 AND n_first_choice IS NOT NULL"
            " ORDER BY year ASC",
            (cutoff_year,),
        ).fetchall():
            r_fc = float(n_fc) / float(n_adm)
            if 0.0 <= r_fc <= 1.2:
                fc_ratio_map[(int(uid), str(mcode))] = round(r_fc, 3)
    except sqlite3.Error:
        pass

    # 可选加载 T+1 招简期外生冲击（仅招生计划、推免占比与改考公告，绝不含分数线）
    shock_enr_next: dict[tuple[int, str], int] = {}
    shock_caliber_next: dict[tuple[int, str], str] = {}
    shock_exempt_next: dict[tuple[int, str], tuple[int, int]] = {}
    shock_subj_next: dict[tuple[int, str], str] = {}
    if include_known_shocks_for_year is not None:
        ty = int(include_known_shocks_for_year)
        for uid, code, pcnt, ex_flag in con.execute(
            f"SELECT university_id, major_code, SUM(plan_count), {ex_expr}"
            " FROM fact_enrollment"
            " WHERE year = ? AND plan_count IS NOT NULL AND plan_count >= 0"
            " GROUP BY university_id, major_code",
            (ty,),
        ).fetchall():
            k2 = (int(uid), str(code))
            shock_enr_next[k2] = int(pcnt)
            shock_caliber_next[k2] = str(ex_flag or "未知")
        if has_src_col and has_exam_col and has_mode_col:
            for uid, code, pcnt, ex_flag in con.execute(
                f"SELECT university_id, major_code, SUM(plan_count), {ex_expr}"
                " FROM fact_enrollment"
                " WHERE year = ? AND plan_count IS NOT NULL AND plan_count >= 0"
                "   AND source_id = 2 AND exam_type = '统考' AND study_mode = '全日制'"
                " GROUP BY university_id, major_code",
                (ty,),
            ).fetchall():
                k2 = (int(uid), str(code))
                shock_enr_next[k2] = int(pcnt)
                shock_caliber_next[k2] = str(ex_flag or "未知")
        if ty == 2027:
            try:
                for uid, code, psum, ex_sum, tot_sum in con.execute(
                    "SELECT university_id, major_code,"
                    " SUM(plan_count),"
                    " SUM(COALESCE(exempt_count, 0)),"
                    " SUM(CASE WHEN total_plan_count IS NOT NULL THEN total_plan_count"
                    "          ELSE COALESCE(plan_count, 0) + COALESCE(exempt_count, 0) END)"
                    " FROM fact_plan_2027"
                    " GROUP BY university_id, major_code",
                ).fetchall():
                    k2 = (int(uid), str(code))
                    if k2 not in shock_enr_next and psum is not None:
                        shock_enr_next[k2] = int(psum)
                    shock_exempt_next[k2] = (int(ex_sum or 0), int(tot_sum or 0))
            except sqlite3.Error:
                pass
        for uid, code, ctype in con.execute(
            f"SELECT university_id, major_code, change_type"
            f" FROM fact_subject_change WHERE to_year = ?{sc_sub_flt}",
            (ty,),
        ).fetchall():
            k2 = (int(uid), str(code or ""))
            if k2 not in shock_subj_next:
                shock_subj_next[k2] = str(ctype or "科目变更")

    # 严格 PIT 检测整校级系统性 ~2× 翻倍异常（如 2026 年 29 所高校整体翻倍，2027 回归常态）
    doubled_schools_cutoff: set[int] = set()
    if include_known_shocks_for_year is not None:
        sch_tot: dict[int, int] = {}
        sch_dbl: dict[int, int] = {}
        for (uid_e, code_e, yr_e), p_cur in enr_map.items():
            if yr_e != cutoff_year or p_cur < 10:
                continue
            p_prev = enr_map.get((uid_e, code_e, cutoff_year - 1))
            p_nxt = shock_enr_next.get((uid_e, code_e))
            if p_prev is None or p_prev < 5 or p_nxt is None or p_nxt < 1:
                continue
            sch_tot[uid_e] = sch_tot.get(uid_e, 0) + 1
            if (1.70 <= p_cur / p_prev <= 2.35) and (0.42 <= p_nxt / p_cur <= 0.59):
                sch_dbl[uid_e] = sch_dbl.get(uid_e, 0) + 1
        doubled_schools_cutoff = {
            u for u, tot in sch_tot.items() if tot >= 5 and sch_dbl.get(u, 0) / tot >= 0.25
        }

    # 严格 PIT 同 4 位专业友校改考 408 溢出压力（仅 <= cutoff_year 或显式已知的 T+1 公告期）
    peer_408_year = int(include_known_shocks_for_year) if include_known_shocks_for_year is not None else cutoff_year
    peer_408_by_prefix4: dict[str, int] = {}
    try:
        for code_r, ctype_r in con.execute(
            f"SELECT major_code, change_type FROM fact_subject_change WHERE to_year = ?{sc_sub_flt}",
            (peer_408_year,),
        ).fetchall():
            ct_s = str(ctype_r or "")
            mc_s = str(code_r or "")
            if "改考408" in ct_s and len(mc_s) >= 4:
                peer_408_by_prefix4[mc_s[:4]] = peer_408_by_prefix4.get(mc_s[:4], 0) + 1
    except sqlite3.Error:
        pass

    # 计算 cutoff_year 同层（degree × tier × area）宏观水位中位、同校同门类成熟中位及配对交集变动 pool_dw_T
    pool_buckets: dict[tuple[int, int, str], list[float]] = {}
    sch_cat_mature_buckets: dict[tuple[int, str], list[float]] = {}
    parent4_first_year: dict[tuple[int, str], int] = {}
    global_t_vals: list[float] = []
    pool_dw_buckets: dict[tuple[int, int, str], list[float]] = {}
    global_dws: list[float] = []
    for rows in by_pair.values():
        if not rows:
            continue
        p_fy = min(int(x["year"]) for x in rows)
        p_uid = int(rows[0]["university_id"])
        p_code = str(rows[0]["major_code"])
        pk4 = (p_uid, p_code[:4])
        if pk4 not in parent4_first_year or p_fy < parent4_first_year[pk4]:
            parent4_first_year[pk4] = p_fy
        rows_t = [x for x in rows if int(x["year"]) == cutoff_year]
        if not rows_t:
            continue
        x = rows_t[0]
        is_0854 = 1 if str(x["major_code"]).startswith("0854") else 0
        tcode = _tier_code(x)
        area = str(x["nat_line_region"])
        pool_buckets.setdefault((is_0854, tcode, area), []).append(float(x["w_value"]))
        if p_fy <= cutoff_year - 2:
            sch_cat_mature_buckets.setdefault((p_uid, p_code[:2]), []).append(float(x["w_value"]))
        global_t_vals.append(float(x["w_value"]))
        rows_prev = [p for p in rows if int(p["year"]) == cutoff_year - 1]
        if rows_prev:
            dw_pair = float(x["w_value"]) - float(rows_prev[0]["w_value"])
            pool_dw_buckets.setdefault((is_0854, tcode, area), []).append(dw_pair)
            global_dws.append(dw_pair)

    sch_cat_mature_med: dict[tuple[int, str], float] = {
        k: float(median(v)) for k, v in sch_cat_mature_buckets.items() if len(v) >= 2
    }
    _HOT_NEW_CODES = {"085410", "085411", "085412", "140500", "085413"}
    _PRIOR_SIGMA_MAP = {
        (3, 1): 11.9, (3, 0): 11.9,
        (2, 1): 14.8, (2, 0): 8.9,
        (1, 1): 6.0, (1, 0): 6.0,
    }

    pool_med: dict[tuple[int, int, str], float] = {
        k: float(median(v)) for k, v in pool_buckets.items() if v
    }
    global_med = float(median(global_t_vals)) if global_t_vals else 30.0
    global_dw = float(median(global_dws)) if global_dws else 0.0
    pool_dw: dict[tuple[int, int, str], float] = {}
    for k, dws in pool_dw_buckets.items():
        if dws:
            raw_dw = float(median(dws))
            w_sh = len(dws) / (len(dws) + 20.0)
            pool_dw[k] = w_sh * raw_dw + (1.0 - w_sh) * global_dw

    feats: dict[tuple[int, str, str], dict[str, Any]] = {}
    for key, rows in by_pair.items():
        rows.sort(key=lambda x: int(x["year"]))
        if max(int(x["year"]) for x in rows) > cutoff_year:
            raise ContractViolationError("特征构建检测到未来年份泄漏")
        latest = rows[-1]
        ws = [float(x["w_value"]) for x in rows]
        w_last3 = ws[-3:]
        w_med3 = float(median(w_last3))
        w_lag1 = ws[-1]
        w_lag2 = ws[-2] if len(ws) >= 2 else ws[-1]
        dw_lag1 = (ws[-1] - ws[-2]) if len(ws) >= 2 else 0.0
        mean3 = sum(w_last3) / len(w_last3)
        w_vol3 = (sum((v - mean3) ** 2 for v in w_last3) / len(w_last3)) ** 0.5
        w_last5 = ws[-5:]
        mean5 = sum(w_last5) / len(w_last5)
        w_vol5 = (sum((v - mean5) ** 2 for v in w_last5) / len(w_last5)) ** 0.5
        w_ewma = ws[0]
        for wv in ws[1:]:
            w_ewma = 0.55 * wv + 0.45 * w_ewma
        caliber_changed = 1 if (len(rows) >= 2 and rows[-1]["line_type"] != rows[-2]["line_type"]) else 0

        uid, code, scheme = key
        is_0854 = 1 if code.startswith("0854") else 0
        tcode = _tier_code(latest)
        area = str(latest["nat_line_region"])
        p_med = pool_med.get((is_0854, tcode, area), global_med)
        p_dw = pool_dw.get((is_0854, tcode, area), global_dw)
        w_rel_pool = w_lag1 - p_med
        sigma_tilde = max(
            5.0,
            0.65 * w_vol3 + 0.35 * abs(dw_lag1) + 0.12 * max(0.0, w_lag1 - 25.0) + (5.0 if tcode == 3 else 0.0),
        )

        # 仅在 cutoff_year 或紧邻前一年查找最新统考/招生计划，绝不看 cutoff_year+1
        plan_latest = enr_map.get((uid, code, cutoff_year))
        plan_prev = enr_map.get((uid, code, cutoff_year - 1))
        plan_missing = 1 if plan_latest is None else 0
        plan_delta = (
            float(plan_latest - plan_prev)
            if (plan_latest is not None and plan_prev is not None)
            else 0.0
        )

        # 取最近 3 条证据指针 + 贴国家线检测 + T+1 招简已知冲击特征
        ev_refs: list[dict[str, Any]] = []
        for x in rows[-3:]:
            ev_refs.extend(x.get("evidence_refs") or [])
        pegged = 1 if (len(rows[-3:]) >= 2 and all(float(x["w_value"]) == 0.0 for x in rows[-3:])) else 0
        scale = int(latest.get("full_score_scale") or (300 if scheme == "199管理类联考" else 500))
        sc_f = 0.6 if scale == 300 else 1.0
        # 稳健基准中位 μ（最近 5 年中位）+ 经验贝叶斯收缩 MAD 波动率 σ_EB（防尖峰 masking 与小样本塌陷）
        w_base_med = float(median(w_last5))
        _devs = sorted(abs(v - w_base_med) for v in w_last5)
        _mad = 1.4826 * float(median(_devs)) if _devs else 0.0
        _std = (sum((v - w_base_med) ** 2 for v in w_last5) / max(1, len(w_last5) - 1)) ** 0.5
        _loc_s = max(_mad, 0.7 * _std) if _mad == 0.0 else (0.65 * _mad + 0.35 * _std)
        _sig0 = _PRIOR_SIGMA_MAP.get((tcode, is_0854), 7.4) * sc_f
        _n_loc = len(w_last5)
        _w_loc = (_n_loc - 1) / ((_n_loc - 1) + 3.0) if _n_loc >= 2 else 0.0
        w_sigma_eb = max(5.0 * sc_f, min(35.0 * sc_f, (_w_loc * (_loc_s ** 2) + (1.0 - _w_loc) * (_sig0 ** 2)) ** 0.5))
        eb_band_thr = max(12.0 * sc_f, 1.5 * w_sigma_eb)
        exam_t = exam_type_map.get((uid, code), "199" if scheme == "199管理类联考" else "self")
        first_y_self = int(rows[0]["year"])
        p4_fy = parent4_first_year.get((uid, code[:4]), first_y_self)
        if len(rows) <= 1 and first_y_self >= cutoff_year - 1:
            if p4_fy < first_y_self:
                new_prog_cls = "split_rename"
            elif code in _HOT_NEW_CODES:
                new_prog_cls = "true_new_hot"
            else:
                new_prog_cls = "true_new_std"
        else:
            new_prog_cls = "mature"
        peer_w_school = sch_cat_mature_med.get((uid, code[:2]), p_med)
        cluster = str(latest.get("macro_cluster") or macro_cluster_of(code, scheme))
        rr, adm_avg = diff_map.get((str(latest["school_name"]), code), (None, None))

        plan_next = shock_enr_next.get((uid, code))
        plan_cal_latest = enr_caliber_map.get((uid, code, cutoff_year), "未知")
        plan_cal_next = shock_caliber_next.get((uid, code), "未知")
        ex_cnt, tot_cnt = shock_exempt_next.get((uid, code), (0, 0))
        exempt_ratio = (ex_cnt / tot_cnt) if tot_cnt > 0 else None
        plan_caliber_suspect = 0
        if plan_next is not None and plan_latest is not None and plan_latest >= 0:
            import math as _math
            plan_ratio_next = (plan_next + 1.0) / (plan_latest + 1.0)
            raw_r = (plan_next / plan_latest) if plan_latest > 0 else 1.0
            prev_spike_2x = (
                plan_prev is not None and plan_prev >= 5 and plan_latest >= 10
                and 1.70 <= (plan_latest / plan_prev) <= 2.35
                and 0.42 <= raw_r <= 0.59
            )
            # 检测跨口径伪缩招/伪扩招：含 bridge_masked、整校 2× 翻倍、单专业 2× 反弹回落及口径切换
            if (uid, code) in bridge_masked_pairs or prev_spike_2x or (
                uid in doubled_schools_cutoff and 0.35 <= raw_r <= 0.65
            ):
                plan_caliber_suspect = 1
            elif plan_latest >= 20 and (plan_ratio_next <= 0.30 or plan_ratio_next >= 3.0):
                plan_caliber_suspect = 1
            elif (
                plan_latest >= 10
                and plan_cal_latest != plan_cal_next
                and ("未知" in (plan_cal_latest, plan_cal_next) or "含推免" in plan_cal_latest)
                and (plan_ratio_next <= 0.59 or plan_ratio_next >= 1.70)
            ):
                plan_caliber_suspect = 1
            log_plan_ratio = 0.0 if plan_caliber_suspect else _math.log(plan_ratio_next)
        else:
            plan_ratio_next = None
            log_plan_ratio = 0.0
        subj_next_type = shock_subj_next.get((uid, code), "")
        peer_cnt = max(0, peer_408_by_prefix4.get(code[:4], 0) - (1 if "改考408" in subj_next_type else 0))
        peer_408_pressure = round(min(1.0, peer_cnt / 12.0), 4)
        retest_ratio_norm = round(min(1.0, max(0.0, (float(rr) - 1.0) / 2.0)), 4) if rr is not None else 0.0

        feats[key] = {
            "university_id": uid,
            "school_name": latest["school_name"],
            "major_code": code,
            "major_name": latest["major_name"],
            "subject_scheme": scheme,
            "full_score_scale": scale,
            "macro_cluster": cluster,
            "national_line_pegged": pegged,
            "retest_ratio": rr,
            "retest_ratio_norm": retest_ratio_norm,
            "peer_408_pressure": peer_408_pressure,
            "admitted_avg": adm_avg,
            "cutoff_year": cutoff_year,
            "latest_year": int(latest["year"]),
            "hist_years": [int(x["year"]) for x in rows],
            "n_hist": len(rows),
            "w_lag1": w_lag1,
            "w_lag2": w_lag2,
            "w_med3": w_med3,
            "w_ewma": round(w_ewma, 4),
            "dw_lag1": dw_lag1,
            "w_vol3": w_vol3,
            "w_vol5": round(w_vol5, 4),
            "caliber_changed": caliber_changed,
            "pool_dw_T": round(p_dw, 4),
            "w_rel_pool": round(w_rel_pool, 4),
            "sigma_tilde": round(sigma_tilde, 4),
            "line_type": latest["line_type"],
            "is_school_line_only": 1 if latest["line_type"] == "school_line_only" else 0,
            "is_dept0_line": 1 if latest["line_type"] == "dept0_line" else 0,
            "n_dept_lines": int(latest["n_dept_lines"]),
            "dept_spread": float(latest["dept_spread"] or 0.0),
            "nat_line_region": area,
            "area_is_B": 1 if area == "B" else 0,
            "nat_line_ref_latest": int(latest["nat_line_ref"]),
            "degree_is_0854": is_0854,
            "tier_code": tcode,
            "is_985": int(latest["is_985"]),
            "is_211": int(latest["is_211"]),
            "is_self_line": int(latest["is_self_line"]),
            "pool_w_med_T": p_med,
            "plan_count_latest": plan_latest,
            "plan_missing": plan_missing,
            "plan_delta": plan_delta,
            "plan_count_next": plan_next,
            "plan_ratio_next": round(plan_ratio_next, 3) if plan_ratio_next is not None else None,
            "plan_caliber_suspect": plan_caliber_suspect,
            "plan_caliber_latest": plan_cal_latest,
            "plan_caliber_next": plan_cal_next,
            "log_plan_ratio_next": round(log_plan_ratio, 4),
            "exempt_ratio": round(exempt_ratio, 4) if exempt_ratio is not None else None,
            "subj_change_next_type": subj_next_type,
            "has_subj_change_past": 1 if (uid, code) in subj_chg_pairs else 0,
            "w_base_med": round(w_base_med, 4),
            "w_sigma_eb": round(w_sigma_eb, 4),
            "eb_band_thr": round(eb_band_thr, 4),
            "dev_mu": round(w_lag1 - w_base_med, 4),
            "is_peg_lag1": 1 if w_lag1 == 0.0 else 0,
            "exam_type": exam_t,
            "is_22408": 1 if exam_t == "22408" else 0,
            "is_11408": 1 if exam_t == "11408" else 0,
            "is_199": 1 if exam_t == "199" else 0,
            "discipline_grade": disc_grade_map.get((uid, code[:4])),
            "first_choice_ratio": fc_ratio_map.get((uid, code)),
            "new_prog_class": new_prog_cls,
            "peer_w_school": round(peer_w_school, 2),
            "evidence_refs": ev_refs[-3:],
        }

    return feats
