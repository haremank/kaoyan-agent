# -*- coding: utf-8 -*-
"""graph_recommend: W5g 择校推荐 MCDA 与推荐节点（从 graph.py 拆分）。"""
from __future__ import annotations

import os
import re

from .graph_text import _alias_hits, _norm_question
from .state import AgentState
from .regions import (
    PROVINCE_KEYS as _PROVINCE_KEYS,
    PROVINCES as _SUBJ_PROVINCES,
    REGION_PROVINCES as _RP,
    REGION_SCHOOLS as _REGION_SCHOOLS_MAP,
)


def _g():
    from . import graph
    return graph

_SUBJ_CODE_NEG = r"(?!(?:199|201|204|301|302|303|306|307|311|312|313|314|315|396|397|398|408|431|432|434)(?!\d))"
_TOTAL_ANCHOR_RE = re.compile(r"(?:总分|初试总分|估分|估了|预估|考到|考了)\s*(?:大概|大约|约)?\s*(1\d{2}|[2-4]\d{2}|500)(?!\d|院校|学校|高校|大学|人|名|个|所|年|专业|数学|英语|政治|联考|综合|统考)")
_SINGLE_SUBJ_PREFIX_RE = re.compile(r"(?:政治|英语|英一|英二|数学|数一|数二|数三|专业课|管综|408|396|301|302)\s*$")
_SCORE_GIVEN_RE = re.compile(r"(?<!\d)(1\d{2}|[2-4]\d{2}|500)\s*分(?!数线)|(?:考了|考到|估分|估了|预估|大概|大约|预计|约)\s*(?!211(?!\d)|985(?!\d))" + _SUBJ_CODE_NEG + r"(1\d{2}|[2-4]\d{2}|500)(?!\d|院校|学校|高校|大学|人|名|个|所|年|专业|数学|英语|联考|综合|统考)")


# ============ W5g：择校推荐 MCDA（PLAN-KAOYAN-W5G-20261129-01） ============
def _recommend_flag() -> bool:
    return os.environ.get("KY_SCHOOL_RECOMMEND", "0").strip().lower() in ("1", "true", "on")


def _year_bounds(con) -> tuple[int, int, int]:
    """审核 F11：从库内最大年份推导 (近三年起, 近三年止, 计划年)，缺失时回退 2024/2026/2027。

    性能修复：优先查询基表 fact_score_line（覆盖索引快百倍），仅当基表不存在
    （如轻量单元测试夹具只建 v_score_line_effective 时）回退到视图查询。
    """
    hi = None
    try:
        row = con.execute(
            "SELECT MAX(year) FROM fact_score_line"
            " WHERE value_status IN ('observed','derived')"
            " AND (note IS NULL OR note NOT LIKE '%quarantine_%')"
        ).fetchone()
        if row and row[0] is not None:
            hi = int(row[0])
    except Exception:
        hi = None
    if hi is None:
        try:
            row = con.execute("SELECT MAX(year) FROM v_score_line_effective").fetchone()
            hi = int(row[0]) if row and row[0] is not None else 2026
        except Exception:
            hi = 2026
    try:
        row = con.execute("SELECT MAX(year) FROM fact_plan_2027").fetchone()
        plan_year = int(row[0]) if row and row[0] is not None else 2027
    except Exception:
        plan_year = 2027
    return hi - 2, hi, plan_year


_BOOM_BUST_KW = ("爆冷", "暴热", "爆热", "涨分", "大小年", "回调", "捡漏", "冲高")
_RANKING_CUE_RE = re.compile(r"(最大|最高|最易|最容易|最多|排前|排名|排行|榜单|前\d+|前几|几个|哪几所|哪些|筛选|推荐|列出)")


def _is_boom_bust_ranking_intent(q: str) -> bool:
    """识别「408院校里爆冷概率最大的几个」等无需预估分的爆冷/暴热排行筛选请求（防劫持单校查询）。"""
    q0 = str(q or "")
    if not any(k in q0 for k in _BOOM_BUST_KW):
        return False
    if not _RANKING_CUE_RE.search(q0):
        return False
    try:
        from ._alias import iter_school_names_sorted
        hits = _alias_hits(_norm_question(q0), iter_school_names_sorted())
        if hits:
            return False
    except Exception:
        pass
    return True


def _is_recommend_intent(q: str) -> bool:
    """择校意图信号（含 MCDA 冲稳保推荐 与 爆冷/暴热概率筛选排行）。"""
    if _is_boom_bust_ranking_intent(q):
        return True
    return any(h in q for h in (
        "择校", "推荐学校", "推荐几所", "哪些学校", "哪个好考", "冲稳保",
        "保底", "能上哪些", "报考建议", "选学校"))


def _parse_recommend_constraints(q: str) -> dict:
    """C0c①：择校硬约束解析——**只复用既有解析件**，未提及维度不过滤。

    - 指定院校：graph_text._alias_hits 别名/全名精确层（含华科/武大等别名，
      返回全名）。**不用** extract_school_multi——它的地域泛称层会把
      「北京的…学校」展开成 regions 静态白名单校名清单，把推荐集合缩到
      75 校白名单、丢掉库内同省其他校；地域诉求由省/大区/城市键承担。
      （extract_school_multi 的库外机构名护栏不复制：本节点不做单校问答，
      未收录校名只会不产生约束，不会错答他校）；先剥校名再匹配其余词，
      防「山东大学」误命中省词「山东」（与 _subject_filters_from_q 同纪律）；
    - 地区：省词（regions.PROVINCES，经 tools.subject 同源导入）→ 大区词
      （regions.REGION_PROVINCES）→ 城市键（regions.REGION_SCHOOLS 的非省/
      大区键；省份归并延迟到 SQL 侧由 dim_school 反查，不新造静态映射）；
    - A/B 区：问句「A区/B区」（resgions.parse_province_areas 面向结构化入参，
      自由文本用词面检测，规范值仍取 A/B）；
    - 专业：graph._major_query 目录词表（复用 info/judgment 同一识别）+ 裸
      6 位专业码；
    - 学硕/专硕：词面 → fact_plan_2027.degree_type 规范值（学术学位/专业学位），
      双双出现视为未定不过滤；
    - 全日制/非全日制：词面 → regions.STUDY_MODES 规范值，两种都要不约束；
    - 408：科目码 token；先用 _SCORE_GIVEN_RE 同款两条分支剥掉分数语境
      （「考了408分」是分数不是科目），「不考/避开408」=排除 408。

    返回 dict 字段即全部可过滤维度，值 None=未提及不过滤。
    """
    cons: dict = {"school_names": None, "provinces": None, "city": None,
                  "area": None, "major_label": None, "major_terms": None,
                  "major_code": None, "degree_type": None,
                  "study_modes": None, "exam_408": None}
    q0 = str(q or "")
    rest = q0
    try:
        from ._alias import iter_school_names_sorted
        names = _alias_hits(_norm_question(q0), iter_school_names_sorted())
        names = [str(n).strip() for n in names if str(n).strip()]
        for n in names:
            rest = rest.replace(n, "\x00")
        if names:
            cons["school_names"] = names
    except Exception:
        pass
    m = re.search(r"(?<![A-Za-z0-9])([ABab])区", rest)
    if m:
        cons["area"] = m.group(1).upper()
    all_modes = {"全日制", "非全日制"}
    included, excluded = set(), set()
    for match in re.finditer(r"(不要|排除|不考虑|不接受|不选|不读|不报|不想读)?\s*(非全(?:日制)?|全日制)", rest):
        mode = "非全日制" if match[2].startswith("非全") else "全日制"
        (excluded if match[1] else included).add(mode)
    allowed = (included or all_modes) - excluded
    if allowed != all_modes:
        cons["study_modes"] = sorted(allowed)
    has_pro = bool(re.search(r"专硕|专业学位|专业型", rest))
    has_aca = bool(re.search(r"学硕|学术学位|学术型", rest))
    if has_pro and not has_aca:
        cons["degree_type"] = "专业学位"
    elif has_aca and not has_pro:
        cons["degree_type"] = "学术学位"
    noscore = _SCORE_GIVEN_RE.sub(" ", rest)
    if re.search(r"(?:不考|不用考|无需考|避开|别考|不想考)\s*408(?!\d)", noscore):
        cons["exam_408"] = False
    elif re.search(r"(?<!\d)408(?!\d)", noscore):
        cons["exam_408"] = True
    label, terms = _g()._major_query(rest)
    if label:
        cons["major_label"] = label
        cons["major_terms"] = [str(t) for t in terms]
    m = re.search(r"(?<!\d)(\d{6})(?!\d)", rest)
    if m:
        cons["major_code"] = m.group(1)
    else:
        # F2：允许 2-6 位 08* 专业码前缀（如「08」「0854」），供单元级推荐。
        m = re.search(r"(?<!\d)(08\d{0,4})(?!\d)", noscore)
        if m:
            cons["major_code"] = m.group(1)
    mentioned = [p for p in _SUBJ_PROVINCES if p in rest]
    if mentioned:
        cons["provinces"] = sorted(mentioned, key=rest.index)
    if cons["provinces"] is None:
        for r in sorted(_RP, key=len, reverse=True):
            if r in rest:
                cons["provinces"] = list(_RP[r])
                break
    if cons["provinces"] is None:
        region_keys = set(_RP) | set(_PROVINCE_KEYS)
        for c in sorted((k for k in _REGION_SCHOOLS_MAP if k not in region_keys),
                        key=len, reverse=True):
            if c in rest:
                cons["city"] = c
                break
    return cons


def _latest3_median(rows: list[tuple[int, float]]) -> float:
    """按最近 3 个年份先逐年取中位，再对年份中位取中位，避免历年 MAX 失真。"""
    import statistics as _stat
    by_year: dict[int, list[float]] = {}
    for year, ratio in rows:
        by_year.setdefault(int(year), []).append(float(ratio))
    latest = sorted(by_year, reverse=True)[:3]
    if not latest:
        raise ValueError("empty retest ratio rows")
    return float(_stat.median([_stat.median(by_year[y]) for y in latest]))


def _recommend_candidates(q: str, estimate: int | None) -> tuple[list[dict], dict]:
    """C0c W5g 数据适配（2026-11-30 返工六项之①②③④）：

    ① 硬约束过滤：_parse_recommend_constraints 解析 → SQL/Python 真过滤；
    ② 去截断：去掉 ORDER BY d.name/LIMIT 800/out[:200]，约束过滤后确定性
       全集全量算分（实测库内上限 41,033 个 校×专业 对，纯 Python 可承受）；
    ③ 真中位：statistics.median（偶数个取两中值均值，Δ 与展示口径一致）；
    ④ 专业级口径：quota/retest_ratio 按 (university_name, major_code) 取；
       缺专业级复录比时校级兜底，fallback 校名回传供披露「校级口径」；
    ⑤ Δ<-15 由 mcda.score 排除出冲/稳/保并单列（out_of_range）；
    ⑥ 引用卡直链不在 41k 候选上携带（防内存放大），由节点对入选校经
       _recommend_line_evidence 补齐。

    返回 (candidates, stats)；stats 携带 constraints/pairs_total/pairs_after/
    school_quota_fallback/major_family_fallback 供节点披露与 checks 对账。
    """
    import sqlite3 as _sq
    import statistics as _stat
    from .config import catalog_db_path
    stats: dict = {"constraints": _parse_recommend_constraints(q),
                   "pairs_total": 0, "pairs_after": 0,
                   "school_quota_fallback": [], "major_family_fallback": False,
                   "city_provinces": None, "db_error": None,
                   "unit_mode": False, "unit_rows": 0, "unit_groups": 0,
                   "no_plan_pairs": 0, "unknown_units": 0,
                   "plan_only_fallback": False}
    if estimate is None:                  # 无预估分 → 不进 MCDA（诚实边界）
        return [], stats
    cons = dict(stats["constraints"])
    if cons.get("study_modes") == []:
        return [], stats
    con = None
    hist_lo, hist_hi, plan_year = 2024, 2026, 2027
    try:
        con = _sq.connect(f"file:{catalog_db_path()}?mode=ro", uri=True)
        hist_lo, hist_hi, plan_year = _year_bounds(con)
        stats["hist_lo"], stats["hist_hi"], stats["plan_year"] = hist_lo, hist_hi, plan_year
        # 城市键 → 省份：经 regions.REGION_SCHOOLS 该城院校清单到 dim_school
        # 反查（库内推导，零新增静态映射表）。
        if cons.get("city"):
            _city_schools = _REGION_SCHOOLS_MAP.get(cons["city"]) or []
            if _city_schools:
                _ph = ",".join("?" * len(_city_schools))
                provs = [r[0] for r in con.execute(
                    f"SELECT DISTINCT province FROM dim_school"
                    f" WHERE name IN ({_ph})", _city_schools) if r[0]]
                if provs:
                    cons["provinces"] = sorted(provs)
                    stats["city_provinces"] = provs
                    stats["constraints"] = dict(cons)
        base_where = [f"v.year>={hist_lo}", f"v.year<={hist_hi}",
                      "COALESCE(v.dept_line_min, v.school_line, v.dept0_line)"
                      " IS NOT NULL"]
        base_params: list = []
        if cons.get("school_names"):
            base_where.append("d.name IN ("
                              + ",".join("?" * len(cons["school_names"])) + ")")
            base_params.extend(cons["school_names"])
        if cons.get("provinces"):
            base_where.append("d.province IN ("
                              + ",".join("?" * len(cons["provinces"])) + ")")
            base_params.extend(cons["provinces"])
        if cons.get("area"):
            base_where.append("d.province_area = ?")
            base_params.append(cons["area"])
        if cons.get("major_code"):
            _mc = str(cons["major_code"])
            if len(_mc) < 6:
                base_where.append("v.major_code LIKE ?")
                base_params.append(_mc + "%")
            else:
                base_where.append("v.major_code = ?")
                base_params.append(_mc)

        def _fetch_pairs(terms: list[str] | None):
            """近3年有效院线行 → (校×专业 对 → [线值], 对 → A/B 区)。无排序
            无 LIMIT（C0c②：校名字节序不再决定谁被看到）。"""
            where = list(base_where)
            params = list(base_params)
            major_join = ""
            if terms:
                major_join = " LEFT JOIN dim_major m ON m.code = v.major_code"
                where.append("(" + " OR ".join(
                    ["m.canonical_name LIKE ?"] * len(terms)) + ")")
                params.extend("%" + t + "%" for t in terms)
            rows = con.execute(
                "SELECT d.name, v.year, v.major_code,"
                " COALESCE(v.dept_line_min, v.school_line, v.dept0_line) AS line,"
                " d.province_area"
                " FROM v_score_line_effective v JOIN dim_school d"
                " ON v.university_id=d.university_id" + major_join
                + " WHERE " + " AND ".join(where), params).fetchall()
            prs: dict[tuple[str, str], list[int]] = {}
            ars: dict[tuple[str, str], str | None] = {}
            for name, _y, code, line, parea in rows:
                key = (str(name), str(code))
                prs.setdefault(key, []).append(int(line))
                if key not in ars or ars[key] is None:
                    ars[key] = parea
            return prs, ars

        pairs, areas = _fetch_pairs(cons.get("major_terms"))
        # C15（2026-12-01 用户批准）：用户点名院校（school_names 非空）时
        # 不做同族词回退——回退会自我放宽硬约束、拿同族别专业充数（如石河子
        # 大学计算机→电子信息/网安），走下方 no_candidates 诚实路径。不指定
        # 院校的全国推荐保留回退（R63 行为不变）。
        if (not pairs and cons.get("major_terms")
                and not cons.get("school_names")):
            # 与 info_node 同规则：主目录词 0 命中 → 同族词回退（R63 词表复用）
            fam = _g()._MAJOR_FAMILY.get(cons.get("major_label") or "") or ()
            fam_terms = [t for t in fam if t not in cons["major_terms"]]
            if fam_terms:
                pairs, areas = _fetch_pairs(fam_terms)
                if pairs:
                    cons["major_terms"] = fam_terms
                    stats["major_family_fallback"] = True
                    stats["constraints"] = dict(cons)
        # P0 / F2：有 2027 目录计划但近三年无院线的校专业对，不再直接
        # no_candidates；展开为单元候选进入「待核实」，保留目录证据。
        if not pairs and cons.get("major_code") and str(cons["major_code"]).startswith("08"):
            try:
                pwhere = [f"p.year={int(plan_year)}", "p.major_code LIKE ?"]
                pparams: list = [str(cons["major_code"]) + "%"]
                if cons.get("school_names"):
                    pwhere.append("d.name IN ("
                                  + ",".join("?" * len(cons["school_names"])) + ")")
                    pparams.extend(cons["school_names"])
                if cons.get("provinces"):
                    pwhere.append("d.province IN ("
                                  + ",".join("?" * len(cons["provinces"])) + ")")
                    pparams.extend(cons["provinces"])
                if cons.get("area"):
                    pwhere.append("d.province_area = ?")
                    pparams.append(cons["area"])
                prows = con.execute(
                    "SELECT DISTINCT d.name, p.major_code, d.province_area FROM fact_plan_2027 p"
                    " JOIN dim_school d ON d.university_id=p.university_id"
                    " WHERE " + " AND ".join(pwhere), pparams).fetchall()
                if prows:
                    pairs = {(str(n), str(c)): [] for n, c, _a in prows}
                    for n, c, parea in prows:
                        k = (str(n), str(c))
                        if k not in areas or areas[k] is None:
                            areas[k] = parea
                    stats["plan_only_fallback"] = True
            except Exception as exc:
                stats["plan_only_error"] = str(exc)[:200]
        stats["pairs_total"] = len(pairs)
        # P0 / F2-F3：08* 且目录具备单元列时，按招生单元取样；非 08* 或旧库
        # 自动退回下方 legacy pair 路径（保持既有专业/院校行为）。
        if pairs and all(str(code).startswith("08") for _n, code in pairs):
            try:
                from .admission_unit import has_unit_schema, recommend_units
                if has_unit_schema(con):
                    out, stats = recommend_units(con, cons, pairs, areas, stats)
                    stats["pairs_after"] = len(out)
                    return out, stats
            except Exception as exc:
                stats["unit_error"] = str(exc)[:200]
                # 单元层失败时保持旧路径，绝不返回空集冒充成功。
        # ④ 专业级 quota（study_mode 约束同步作用在名额行上，口径一致）
        # D2-b 兼容层：支持已移除 v_plan_2027_major 的 release DB（如 r8+）自动退回直查 fact_plan_2027 JOIN dim_school
        quotas: dict[tuple[str, str], int] = {}
        mode_ok: set[tuple[str, str]] | None = None
        _has_plan_view = bool(con.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('view','table') AND name='v_plan_2027_major'"
        ).fetchone())
        _plan_from = (
            "v_plan_2027_major p"
            if _has_plan_view else
            "fact_plan_2027 p JOIN dim_school s ON p.university_id=s.university_id"
        )
        _plan_sch = "p.university_name" if _has_plan_view else "s.name"
        if cons.get("study_modes"):
            # 约束生效时：只有存在匹配模式计划行的对才算满足约束（与
            # degree/408 过滤同纪律——无计划数据不得视为满足约束）。
            mode_ok = set()
            for name, code in con.execute(
                    f"SELECT DISTINCT {_plan_sch}, p.major_code"
                    f" FROM {_plan_from} WHERE p.study_mode IN ("
                    + ",".join("?" * len(cons["study_modes"])) + ")",
                    list(cons["study_modes"])):
                mode_ok.add((str(name), str(code)))
            for name, code, total_cnt in con.execute(
                    f"SELECT {_plan_sch}, p.major_code, SUM(p.plan_count)"
                    f" FROM {_plan_from} WHERE p.plan_count IS NOT NULL"
                    " AND p.study_mode IN ("
                    + ",".join("?" * len(cons["study_modes"])) + ")"
                    f" GROUP BY {_plan_sch}, p.major_code",
                    list(cons["study_modes"])):
                quotas[(str(name), str(code))] = int(total_cnt)
        else:
            for name, code, total_cnt in con.execute(
                    f"SELECT {_plan_sch}, p.major_code, SUM(p.plan_count)"
                    f" FROM {_plan_from} WHERE p.plan_count IS NOT NULL"
                    f" GROUP BY {_plan_sch}, p.major_code"):
                quotas[(str(name), str(code))] = int(total_cnt)
        degrees: set[tuple[str, str]] = set()
        if cons.get("degree_type"):
            for name, code in con.execute(
                    "SELECT d.name, f.major_code FROM fact_plan_2027 f"
                    " JOIN dim_school d ON f.university_id=d.university_id"
                    " WHERE f.degree_type = ? GROUP BY d.name, f.major_code",
                    (cons["degree_type"],)):
                degrees.add((str(name), str(code)))
        has408: set[tuple[str, str]] = set()
        if cons.get("exam_408") is not None:
            for name, code in con.execute(
                    "SELECT d.name, f.major_code FROM fact_plan_2027 f"
                    " JOIN dim_school d ON f.university_id=d.university_id"
                    " WHERE (',' || COALESCE(f.exam_subject_codes,'') || ',')"
                    " LIKE '%,408,%' GROUP BY d.name, f.major_code"):
                has408.add((str(name), str(code)))
        ratio_cols = {str(r[1]) for r in con.execute(
            "PRAGMA table_info(v_admission_difficulty)")}
        if "year" in ratio_cols:
            ratios_pair_rows: dict[tuple[str, str], list[tuple[int, float]]] = {}
            for name, code, year, rr in con.execute(
                    "SELECT university_name, major_code, year, retest_ratio"
                    " FROM v_admission_difficulty WHERE retest_ratio IS NOT NULL"):
                ratios_pair_rows.setdefault((str(name), str(code)), []).append((int(year), float(rr)))
            ratios_pair = {k: _latest3_median(v) for k, v in ratios_pair_rows.items()}
            ratios_school_rows: dict[str, list[tuple[int, float]]] = {}
            for name, year, rr in con.execute(
                    "SELECT university_name, year, retest_ratio"
                    " FROM v_admission_difficulty WHERE retest_ratio IS NOT NULL"):
                ratios_school_rows.setdefault(str(name), []).append((int(year), float(rr)))
            ratios_school = {k: _latest3_median(v) for k, v in ratios_school_rows.items()}
        else:
            # 旧版兼容视图没有年份，保留旧 MAX 口径；新版视图才使用近三年中位数。
            ratios_pair = {(str(name), str(code)): float(rr) for name, code, rr in con.execute(
                "SELECT university_name, major_code, MAX(retest_ratio)"
                " FROM v_admission_difficulty WHERE retest_ratio IS NOT NULL"
                " GROUP BY university_name, major_code")}
            ratios_school = {str(name): float(rr) for name, rr in con.execute(
                "SELECT university_name, MAX(retest_ratio) FROM v_admission_difficulty"
                " WHERE retest_ratio IS NOT NULL GROUP BY university_name")}
        risks: dict[str, list[str]] = {}
        for name, ctype in con.execute(
                "SELECT DISTINCT d.name, f.change_type FROM fact_subject_change f"
                " JOIN dim_school d ON f.university_id=d.university_id"
                " WHERE f.to_year>=?", (max(hist_lo, hist_hi - 1),)).fetchall():
            risks.setdefault(str(name), []).append(str(ctype))
    except Exception as exc:
        stats["db_error"] = str(exc)[:200]
        return [], stats
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    school_fb: list[str] = []
    out: list[dict] = []
    for (name, code), vals in pairs.items():
        if cons.get("degree_type") and (name, code) not in degrees:
            continue
        if mode_ok is not None and (name, code) not in mode_ok:
            continue
        if cons.get("exam_408") is not None \
                and ((name, code) in has408) != bool(cons["exam_408"]):
            continue
        rr = ratios_pair.get((name, code))
        if rr is None:
            # ④ 校级兜底：显式标注，不伪装专业级口径
            rr = ratios_school.get(name)
            if rr is not None and name not in school_fb:
                school_fb.append(name)
        out.append({"school": name, "major_code": code, "year": hist_hi,
                    "quota_year": plan_year,
                    "median_line": _stat.median(vals),   # C0c③ 真中位（可 x.5）
                    "quota": quotas.get((name, code)),
                    "retest_ratio": rr,
                    "area": areas.get((name, code)),     # C0c①：真实 A/B 区
                    # P1-1：缺 rr 不硬编码 coverage=0.6（会误触禁保护栏）——
                    # 留 None 让 mcda 用分摊后的核心覆盖≈0.88 + 强制「缺复录比」标
                    "coverage": 1.0 if rr is not None else None,
                    "risk_flags": risks.get(name, []),
                    # C0c⑥：空列表占位，入选校由 _recommend_line_evidence 补卡
                    "evidence": []})
    stats["pairs_after"] = len(out)
    stats["school_quota_fallback"] = sorted(school_fb)
    return out, stats


# C0c⑥：官方直链白名单——同 tools/fts.py R2.2 _extract_source_url 的正则口径
# （evidence 形态「url=…; quote=…」，排除集含 ;| 与引号/括号/反斜杠防尾部污染）。
_SRC_URL_RE = re.compile(
    r"https?://[^\s|\"'\);\\]+?\.(?:edu\.cn|ac\.cn|gov\.cn|chsi\.com\.cn)"
    r"(?:[/?#][^\s|\"'\);\\]*)?")


def _recommend_line_evidence(name: str, code: str,
                             department_key: int | None = None,
                             study_mode: str | None = None) -> dict:
    """C0c⑥：入选校的院线证据——按年取线值 + 从 fact_score_line.evidence 抽
    官方直链（白名单见 _SRC_URL_RE）。库内行确实无直链时 has_url/url 如实为
    None，由节点标注「库内行·无直链」，不伪装可点验。

    P0：传入 department_key/study_mode 时，证据子查询优先同院系/同学习方式；
    主查询仍走 v_score_line_effective 的校专业有效线（跨院线口径由展示层标注）。
    """
    import sqlite3 as _sq
    from .config import catalog_db_path
    out: dict = {"rows": [], "url": None}
    fe_where = ("fe.university_id=v.university_id AND fe.year=v.year"
                " AND fe.major_code=v.major_code AND fe.evidence LIKE '%http%'")
    fe_params: list = []
    if department_key not in (None, 0, ""):
        fe_where += " AND fe.department_key=?"
        fe_params.append(department_key)
    if study_mode:
        fe_where += " AND (fe.study_mode=? OR fe.study_mode IN ('不限','未列'))"
        fe_params.append(study_mode)
    con = None
    try:
        con = _sq.connect(f"file:{catalog_db_path()}?mode=ro", uri=True)
        lo, hi, _plan_year = _year_bounds(con)
        rows = con.execute(
            "SELECT v.year, COALESCE(v.dept_line_min, v.school_line, v.dept0_line),"
            f" (SELECT MAX(fe.evidence) FROM fact_score_line fe WHERE {fe_where})"
            " FROM v_score_line_effective v JOIN dim_school d"
            " ON v.university_id=d.university_id"
            " WHERE d.name=? AND v.major_code=? AND v.year>=? AND v.year<=?"
            " AND COALESCE(v.dept_line_min, v.school_line, v.dept0_line)"
            " IS NOT NULL"
            " ORDER BY v.year, 2 DESC",
            [*fe_params, str(name), str(code), lo, hi]).fetchall()
    except Exception:
        return out
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    for year, line, evidence in rows:
        m = _SRC_URL_RE.search(str(evidence or ""))
        if m and out["url"] is None:
            out["url"] = m.group(0)
        out["rows"].append({"year": int(year), "line": int(line),
                            "has_url": bool(m)})
    return out


def _describe_constraints(cons: dict, stats: dict | None = None) -> str:
    """约束人话化：生效维度逐项列出（含口径来源）；未提及=明确说不过滤。"""
    parts: list[str] = []
    if cons.get("school_names"):
        parts.append("指定院校=" + "/".join(cons["school_names"]))
    if cons.get("provinces"):
        txt = "地区=" + "/".join(cons["provinces"])
        if (stats or {}).get("city_provinces"):
            txt += "（由城市「%s」经库内院校反查省份）" % cons.get("city")
        parts.append(txt)
    if cons.get("area"):
        parts.append(cons["area"] + "区（国家线分区）")
    if cons.get("major_label"):
        txt = "专业=" + cons["major_label"]
        if (stats or {}).get("major_family_fallback"):
            txt += "（目录词0命中，同族词回退）"
        parts.append(txt)
    if cons.get("major_code"):
        parts.append("专业码=" + cons["major_code"])
    if cons.get("degree_type"):
        parts.append("学位类型=" + ("专硕" if cons["degree_type"] == "专业学位"
                                    else "学硕"))
    if cons.get("study_modes") == []:
        parts.append("培养方式=全部已排除")
    elif cons.get("study_modes"):
        parts.append("培养方式=" + "/".join(cons["study_modes"]))
    if cons.get("exam_408") is True:
        parts.append("408=仅限考408科目组合")
    elif cons.get("exam_408") is False:
        parts.append("408=排除考408的组合")
    if not parts:
        parts.append("未提及硬约束（地区/专业/学硕专硕/全日制/408 均不过滤）")
    return "；".join(parts)


def _write_recommend_asset(md_text: str, stats: dict, result: dict,
                           owner: str | None = None,
                           thread_id: str | None = None) -> dict | None:
    """C1（PLAN-W5-REMAINING-20261130-01）：冲稳保对比表落 assets（W5d 端到端）。

    - **fail-open**：资产是增强不是依赖——任何异常（表缺失/落盘失败/超限）
      一律返回 None，答案与引用卡不受影响（调用方据此决定是否插标记）。
    - owner/thread_id：C1b 接线后由 api 层经 AgentState 注入（owner/thread_id
      键，三路径：JSON invoke / SSE stream / continue 重跑），school_recommend_node
      从 state 取真实归属传入；state 未带（既有 C1 单测直调 node、图外调用）
      时保持 None 语义（三列均可空，读端 404 边界不变）。msg_id：图执行先于
      _finish_state 落库，无法取得助手消息 id → 恒 None（读守卫只看 thread）。
    - 独立小事务 + 显式 commit（write_asset 只 execute 不 commit；此处不经
      api._db，避免 graph→api 循环导入，同 _react_cost_writer 先例）。"""
    try:
        import sqlite3 as _sq
        from .config import runtime_db_path
        from . import assets_store
        payload = md_text.encode("utf-8")
        if len(payload) > assets_store.MAX_BYTES:
            return None                # 超限不硬塞（诚实降级：不写也不报错）
        summary = ("冲稳保对比表（冲%d/稳%d/保%d，候选 %d 项）"
                   % (len(result["冲"]), len(result["稳"]), len(result["保"]),
                      stats.get("pairs_after", 0)))
        con = _sq.connect(str(runtime_db_path()))
        try:
            item = assets_store.write_asset(
                con, owner=owner or None, thread_id=thread_id or None,
                msg_id=None,
                kind="table", mime="text/markdown", payload=payload,
                summary=summary)
            con.commit()
            return item
        except Exception:
            try:
                con.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                con.close()
            except Exception:
                pass
    except Exception:
        return None


_ABSTAIN_LABEL = {
    "small_pool_k<=10": "小池名额少",
    "n_hist<2": "历史样本少",
    "ambiguous_or_no_visible_line": "口径待核",
    "subject_change_huanke": "改考换课",
    "plan_next<=3": "统考名额极少",
}


def _recommend_risk_badge(school: str, major_code: str) -> tuple[str | None, str | None]:
    """D2-b：forecast.db 就位时附加离散风险档位徽章（fail-open，不改 MCDA 分档）。"""
    mc = str(major_code or "").strip()
    if not mc:
        return None, None
    try:
        from .forecast.query import query_forecast_snapshots
        res = query_forecast_snapshots(school=school, major_code=mc)
        items = res.get("items") or []
        if not items:
            return None, None
        it = items[0]
        return it.get("risk_tier"), it.get("abstain_reason")
    except Exception:
        return None, None


def school_recommend_node(state: AgentState) -> AgentState:
    """W5g deep lane 节点：MCDA 两阶段算分（零 LLM 算分），冲/稳/保各≤3。

    C0c 返工：约束解析真过滤、去截断全集、真中位、专业级口径、Δ<-15 单列、
    引用卡官方直链；checks 不再带 deterministic——verifier 对本路径照常跑
    evidence_check，median/Δ/MCDA 分等数字经 citation values 与 checks 载荷
    全量入对账（unmatched 只 advisory，不阻断——R53 语义）。"""
    from . import mcda
    w = _g()._writer()
    q = state.get("question", "")
    # 估分提取优先级：显式总分/估分锚点（放行 301/302/312/408）> 排除单科前缀的裸「XXX分」。
    est = state.get("score") or state.get("estimate")
    if est is None:
        m_hi = _TOTAL_ANCHOR_RE.search(q)
        if m_hi: est = int(m_hi.group(1))
        else:
            for m in _SCORE_GIVEN_RE.finditer(q):
                if m.group(1) and _SINGLE_SUBJ_PREFIX_RE.search(q[max(0, m.start() - 6):m.start()]): continue
                est = int(m.group(1) or m.group(2)); break
        if est is None:
            m = re.search(r"我考\s*" + _SUBJ_CODE_NEG + r"(1\d{2}|[2-4]\d{2}|500)(?!\d|数学|英语|联考|综合|统考)", q)
            est = int(m.group(1)) if m else None
    if est is None and _is_boom_bust_ranking_intent(q):
        from .forecast.query import query_boom_bust_rankings
        cons = dict(_parse_recommend_constraints(q))
        if cons.get("exam_408") is None and re.search(r"(?<!\d)408(?!\d)", _SCORE_GIVEN_RE.sub(" ", q or "")): cons["exam_408"] = True
        tier_req = next((_tv for _tk, _tv in (("985", "985"), ("211", "211"), ("自划线", "self_line"), ("双一流", "dycl")) if _tk in q and not re.search(r"(?:非|不[是要含看考虑])\s*" + _tk, q)), "")
        has_boom, has_bust = any(k in q for k in ("暴热", "爆热", "涨分", "冲高")), any(k in q for k in ("爆冷", "捡漏", "回调"))
        rank_mode = "boom" if (has_boom and not has_bust) else ("volatile" if "波动" in q and not has_bust and not has_boom else "bust")
        k_m = re.search(r"(?:前|选|推荐|列出)\s*(\d{1,2})\s*(?:个|所|家|名)?|(\d{1,2})\s*(?:个|所)", q)
        top_k = max(3, min(20, int(k_m.group(1) or k_m.group(2)))) if k_m else 10
        res_rk = query_boom_bust_rankings(mode=rank_mode, exam_408=cons.get("exam_408"), major_prefix=str(cons.get("major_code") or ""), tier=tier_req, province_area=str(cons.get("area") or ""), limit=top_k)
        items_rk = res_rk.get("items") or []
        if not items_rk: return {"rows": [], "citations": [], "charts": [], "answer": "暂未检索到满足该条件的 2027 爆冷/暴热有效预测候选（可尝试放宽学科或层次限制，或在「数据直查 → 爆冷/爆热榜」查看全量榜单）。", "checks": {"school_recommend": "boom_bust_empty", "constraints": cons}}
        mode_lbl = {"bust": "爆冷（高位回调/降分空间）", "boom": "暴热（涨分/冲高风险）", "volatile": "双尾剧烈波动"}[rank_mode]
        cond_parts = [f"排序维度={mode_lbl}"]
        if cons.get("exam_408") is True: cond_parts.append("初试科目=含408统考")
        elif cons.get("exam_408") is False: cond_parts.append("初试科目=不含408")
        if cons.get("major_code"): cond_parts.append(f"专业前缀={cons['major_code']}")
        if tier_req: cond_parts.append(f"院校层次={tier_req}")
        if cons.get("area"): cond_parts.append(f"分区={cons['area']}区")
        unapplied = [lbl for cond, lbl in ((cons.get("provinces") or cons.get("city"), "省市"), (cons.get("degree_type"), "学位类型"), (cons.get("study_modes"), "学习方式")) if cond]
        unapplied_note = (f"\n> 注：当前榜单暂未按 **{'/'.join(unapplied)}** 过滤，如需精确筛选请前往「数据直查」页。" if unapplied else "")
        lines_rk = [f"**筛选口径**：{'；'.join(cond_parts)}（共命中 **{res_rk.get('total_matched', len(items_rk))}** 个有效预测单元，按 2027 历史规律与招简变动综合测算的涨/降分倾向排序列前 {len(items_rk)} 项）：{unapplied_note}", ""]
        cits_rk: list[dict] = []
        for idx_rk, it in enumerate(items_rk, 1):
            sch_i = str(it.get("school_name") or "")
            mc_i = str(it.get("major_code") or "")
            mn_i = str(it.get("major_name") or "")
            pb_p = round(float(it.get("p_boom") or 0.0) * 100.0, 1)
            pu_p = round(float(it.get("p_bust") or 0.0) * 100.0, 1)
            q10_r, q50_r, q90_r = it.get("raw_q10_ref"), it.get("raw_q50_ref"), it.get("raw_q90_ref")
            band_s = f"{q10_r}~{q90_r}（中位 {q50_r}）" if (q10_r is not None and q90_r is not None) else f"超线中位 {it.get('w_q50')}"
            tier_tag = "/".join(it.get("school_tiers") or [])
            tier_s = f"[{tier_tag}·{it.get('nat_line_region')}区]" if tier_tag else f"[{it.get('nat_line_region')}区]"
            subj_s = f" · 科目 {it['exam_subjects']}" if it.get("exam_subjects") else ""
            drv_s = f" ｜ 动因：{'；'.join((it.get('shock_drivers') or [])[:2])}" if it.get("shock_drivers") else ""
            lines_rk.append(
                f"{idx_rk}. **{sch_i}** {tier_s} `{mc_i} {mn_i}`：爆冷参考 **{pu_p:.1f}%** · 暴热 **{pb_p:.1f}%**（{it.get('qualitative_signal') or it.get('risk_tier')}）｜ 2027预测区间 {band_s}{subj_s}{drv_s}"
            )
            cits_rk.append({
                "evidence_ref": f"v_score_line_effective/{mc_i}#{sch_i}|{mc_i}",
                "school": sch_i,
                "major_code": mc_i,
                "values": [pu_p, pb_p] + ([float(q50_r)] if q50_r is not None else []),
            })
        lines_rk.append("\n> 说明：爆冷/暴热参考概率基于全门类历史 Platt 校准与大小年回归特征估算，仅作风险筛选参考；你可在「数据直查 → 爆冷/爆热榜」交互筛选或结合预估分进一步做冲/稳/保分档。")
        return {
            "rows": items_rk,
            "citations": cits_rk,
            "charts": [],
            "answer": "\n".join(lines_rk),
            "checks": {
                "school_recommend": "boom_bust_ranking",
                "mode": rank_mode,
                "total_matched": res_rk.get("total_matched", len(items_rk)),
                "constraints": cons,
            },
        }
    if est is None:
        return {"rows": [], "answer": "择校推荐需要先告诉我你的预估分数（如「我考 350 分，帮我推荐学校」），"
                "我才好按近三年院线中位给你冲/稳/保分档。"
                "可一并补充① 目标地区/院校层次；② 考统考专业课或学硕/专硕/全日制（跳过默认不限）。",
                "citations": [],
                "charts": [], "checks": {"school_recommend": "need_estimate"}}
    cands, stats = _recommend_candidates(q, est)
    if not cands:
        cons = dict(stats.get("constraints") or {})
        if stats.get("db_error"):
            return {"rows": [], "citations": [], "charts": [],
                    "answer": "数据库暂时不可用，请稍后重试",
                    "checks": {"school_recommend": "db_error",
                               "db_error": stats["db_error"]}}
        # C15（2026-12-01 用户批准）：指定院校命中 no_candidates 时补一句
        # 相近专业改问引导（不列举该校实际有什么专业——未查库不作无依据
        # 主张；电子信息/网安仅为通用相近专业示例，非该校库存主张）。
        _no_hit_guid = ""
        if cons.get("school_names"):
            _no_hit_guid = ("该校库内无该专业近三年院线；"
                            "如可接受相近专业（如电子信息/网安），请明确说明，"
                            "我再按相近专业为你推荐。")
        return {"rows": [], "citations": [], "charts": [],
                "answer": "**生效约束**：" + _describe_constraints(cons, stats)
                + "\n在库内近三年院线数据中没有找到可推荐的校×专业组合；"
                  "请放宽地区/专业等条件后重试。" + _no_hit_guid,
                "checks": {"school_recommend": "no_candidates",
                           "constraints": cons,
                           "pairs_total": stats.get("pairs_total", 0)}}
    fc_by_pair: dict[tuple[str, str], dict] = {}
    if _recommend_flag():
        try:
            from .forecast.query import query_forecast_batch
            fc_by_pair = query_forecast_batch(
                [(str(c.get("school") or ""), str(c.get("major_code") or "")) for c in cands]
            )
            for c in cands:
                fc_info = fc_by_pair.get((str(c.get("school") or ""), str(c.get("major_code") or "")))
                if fc_info:
                    c["forecast_risk_tier"] = fc_info.get("risk_tier")
                    c["forecast_abstain_reason"] = fc_info.get("abstain_reason")
                    c["forecast_raw_q50"] = fc_info.get("raw_q50_ref")
                    c["forecast_w_iqr"] = fc_info.get("w_iqr")
                    c["forecast_qualitative_signal"] = fc_info.get("qualitative_signal")
                    c["forecast_mcda_forbid_safe"] = fc_info.get("mcda_forbid_safe")
                    c["forecast_shock_drivers"] = fc_info.get("shock_drivers")
                    c["forecast_p_boom"] = fc_info.get("p_boom")
                    c["forecast_p_bust"] = fc_info.get("p_bust")
        except Exception:
            fc_by_pair = {}
    result = mcda.score(cands, estimate=int(est))
    _g()._step(w, "MCDA 择校分档", f"冲{len(result['冲'])}/稳{len(result['稳'])}/"
          f"保{len(result['保'])}，待核{len(result['uncertain'])}，"
          f"差距较大{result.get('out_of_range_total', 0)}")
    # 中位/名额/复录比原始值按单元回查（mcda item 里是归一化分，展示用原始口径）
    def _ck(c: dict) -> str:
        return str(c.get("unit_key") or f"{c.get('school')}|{c.get('major_code')}")

    med_by = {_ck(c): c.get("median_line") for c in cands}
    quota_by = {_ck(c): c.get("quota") for c in cands}
    qdisp_by = {_ck(c): c.get("quota_display") for c in cands}
    qscope_by = {_ck(c): c.get("quota_scope") for c in cands}
    rr_by = {_ck(c): c.get("retest_ratio") for c in cands}
    rrscope_by = {_ck(c): c.get("retest_scope") for c in cands}
    hscope_by = {_ck(c): c.get("history_scope") for c in cands}
    hyears_by = {_ck(c): c.get("history_years") for c in cands}
    fallback_names = set(stats.get("school_quota_fallback") or [])
    lines: list[str] = [
        "**生效约束**：" + _describe_constraints(stats.get("constraints") or {},
                                                 stats),
        (f"候选 {stats.get('pairs_after', 0)} 个招生单元"
         f"（由 {stats.get('pairs_total', 0)} 个校专业对展开）全部参与算分、无截断；"
         if stats.get("unit_mode") else
         f"候选 {stats.get('pairs_after', 0)} 项"
         f"（过滤前 {stats.get('pairs_total', 0)} 项）全部参与算分、无截断；")
        + "冲/稳/保各列前 3。"]
    cits: list[dict] = []
    selected: list[dict] = []
    chart_items: list[dict] = []
    for b in mcda.BUCKETS:
        items = result[b]
        lines.append(f"**{b}（{len(items)} 项）**")
        for it in items:
            key = _ck(it)
            med = med_by.get(key)
            raw_q = quota_by.get(key)
            qd = qdisp_by.get(key)
            rr = rr_by.get(key)
            rr_scope = rrscope_by.get(key)
            hscope = hscope_by.get(key)
            hyears = hyears_by.get(key)
            ev = _recommend_line_evidence(
                str(it["school"]), str(it["major_code"]),
                department_key=it.get("department_key"),
                study_mode=it.get("study_mode"),
            )
            url = ev.get("url")
            hist_rows = it.get("history_lines") or ev.get("rows") or []
            yrs = sorted({r["year"] for r in hist_rows})
            yr_txt = (f"{yrs[0]}-{yrs[-1]}" if yrs else "近3年")
            unit_bits = []
            if it.get("department"):
                unit_bits.append(str(it["department"]))
            if it.get("study_mode"):
                unit_bits.append(str(it["study_mode"]))
            if it.get("exam_signature"):
                unit_bits.append("考" + str(it["exam_signature"]))
            if it.get("direction"):
                unit_bits.append("方向" + str(it["direction"]))
            elif it.get("directions"):
                unit_bits.append("方向" + "/".join(str(x) for x in it["directions"]))
            unit_txt = ("（" + "·".join(unit_bits) + "）") if unit_bits else ""
            seg = (f"- {it['school']} {it['major_code']}{unit_txt}："
                   f"Δ{it['delta']:+g} 分 · "
                   f"院线中位 {_g()._fmt_num(med)}（{yr_txt}中位）· MCDA {it['score']}")
            if raw_q is not None:
                seg += f" · 净名额 {raw_q}"
            elif qd is not None:
                seg += f" · 计划组总额 {qd}（净额未确认）"
            if rr is not None:
                seg += f" · 复录比 {_g()._fmt_num(rr)}"
                if rr_scope == "school_major":
                    seg += "（院系未证实）"
                elif it["school"] in fallback_names:
                    seg += "（校级口径）"
            if hscope == "pair":
                seg += " · 历史为校专业口径"
            elif hscope == "unit" and hyears:
                seg += f" · 同单元{hyears}年"
            seg += f" · 证据 {url}" if url else " · 证据 库内行·无直链"
            if it["risk_flags"]:
                seg += " · 风险 " + "/".join(it["risk_flags"])
            _fc_tail_vals: list[float] = []
            _fc_hit = None
            if _recommend_flag():
                _fc_hit = fc_by_pair.get((str(it["school"]), str(it["major_code"])))
                if _fc_hit is not None:
                    fc_tier, fc_abstain = _fc_hit.get("risk_tier"), _fc_hit.get("abstain_reason")
                    _fc_pb, _fc_pu = _fc_hit.get("p_boom"), _fc_hit.get("p_bust")
                else:
                    fc_tier, fc_abstain = _recommend_risk_badge(str(it["school"]), str(it["major_code"]))
                    _fc_pb, _fc_pu = None, None
            else:
                fc_tier, fc_abstain = (None, None)
                _fc_pb, _fc_pu = None, None
            if fc_tier:
                _abs_note = (
                    f"（{_ABSTAIN_LABEL.get(fc_abstain, '样本受限')}）"
                    if fc_abstain else ""
                )
                seg += f" · 风险档位 {fc_tier}{_abs_note}"
            if (_fc_pb is not None or _fc_pu is not None) and not fc_abstain:
                _pb_p = round(float(_fc_pb or 0.0) * 100.0, 1)
                _pu_p = round(float(_fc_pu or 0.0) * 100.0, 1)
                _fc_tail_vals.extend([_pb_p, _pu_p])
                seg += f" · 暴热{_pb_p:.1f}%/爆冷{_pu_p:.1f}%"
            lines.append(seg)
            card = {"evidence_ref": f"v_score_line_effective/{it['major_code']}#{key}",
                    "url": url,
                    "grade": ("【库·院线中位（近3年）】" if url
                              else "【库内行·无直链】"),
                    "year": max(yrs) if yrs else (it.get("year") or 2026),
                    "line_years": yrs,
                    "quota_year": ((it.get("quota_year") or 2027)
                                   if (raw_q is not None or qd is not None) else None),
                    "major_code": str(it["major_code"]),
                    "values": [med] + [r["line"] for r in hist_rows]
                    + yrs
                    + _fc_tail_vals
                    + (([raw_q, it.get("quota_year") or 2027] if raw_q is not None else [])
                       or ([qd, it.get("quota_year") or 2027] if qd is not None else []))}
            it["evidence"] = [card]
            cits.append(card)
            item_sel = {"school": it["school"],
                        "major_code": it["major_code"],
                        "unit_key": it.get("unit_key"),
                        "department": it.get("department"),
                        "study_mode": it.get("study_mode"),
                        "exam_signature": it.get("exam_signature"),
                        "direction": it.get("direction"),
                        "directions": it.get("directions"),
                        "delta": it["delta"], "median_line": med,
                        "quota_raw": raw_q, "quota_display": qd,
                        "quota_scope": qscope_by.get(key),
                        "retest_ratio": rr, "retest_scope": rr_scope,
                        "history_scope": hscope, "history_years": hyears,
                        "school_quota_fallback": it["school"] in fallback_names,
                        "risk_tier": fc_tier,
                        "qualitative_signal": (_fc_hit.get("qualitative_signal") if _fc_hit else it.get("forecast_qualitative_signal")),
                        "p_boom": _fc_pb,
                        "p_bust": _fc_pu,
                        "score": it["score"], "url": url}
            selected.append(item_sel)
            chart_items.append({**item_sel, "bucket": b})
    if result.get("out_of_range_total"):
        names = "、".join(str(x.get("school")) for x in result["out_of_range"])
        lines.append(f"**差距较大（{result['out_of_range_total']} 项，暂不推荐）**："
                     "预估分低于近三年院线中位 15 分以上"
                     + (f"：{names}" if names else ""))
    if result["uncertain"]:
        _sel_schools = {str(x.get("school") or "") for x in selected}
        def _unc_label(x: dict) -> str:
            dep = x.get("department")
            sch = str(x.get("school") or "")
            if dep:
                base = f"{sch}（{dep}）"
            elif sch in _sel_schools:
                base = f"{sch}（其他方向）"
            else:
                base = sch
            reason = str(x.get("reason") or "").strip()
            return f"{base}：{reason}" if reason else base
        lines.append("**数据不完整待核**：" + "、".join(
            dict.fromkeys(_unc_label(x) for x in result["uncertain"]))
            + (f" 等 {result.get('uncertain_total', len(result['uncertain']))} 个单元"
               if result.get("uncertain_total", 0) > len(result["uncertain"]) else ""))
    checks = {"school_recommend": "ok",
              "constraints": dict(stats.get("constraints") or {}),
              "pairs_total": stats.get("pairs_total", 0),
              "pairs_after": stats.get("pairs_after", 0),
              "unit_mode": stats.get("unit_mode", False),
              "unit_rows": stats.get("unit_rows", 0),
              "unit_groups": stats.get("unit_groups", 0),
              "no_plan_pairs": stats.get("no_plan_pairs", 0),
              "unknown_units": stats.get("unknown_units", 0),
              "major_family_fallback": stats.get("major_family_fallback", False),
              "buckets": {b: len(result[b]) for b in mcda.BUCKETS},
              "uncertain": result.get("uncertain_total", len(result["uncertain"])),
              "out_of_range_total": result.get("out_of_range_total", 0),
              "selected": selected,
              "school_quota_fallback": stats.get("school_quota_fallback", []),
              "summary": ("按招生单元算分；" if stats.get("unit_mode")
                          else "") + "冲稳保各列前3；Δ<-15差距较大暂不推荐；"
                         f"院线中位={stats.get('hist_lo', 2024)}-{stats.get('hist_hi', 2026)}近3年真中位"}
    answer = "\n".join(lines)
    # C1：W5d assets 端到端——对比表落资产 + 消息体留 [asset:<aid> 摘要] 标记。
    # flag 开才发生（KY_SCHOOL_RECOMMEND 默认 0：默认关时本路径不发生，W5g
    # 行为与 golden 基线零变化）；写失败 fail-open（item=None → 不插标记）。
    if _recommend_flag():
        item = _write_recommend_asset(
            answer, stats, result,
            owner=state.get("owner") or None,       # C1b：api 注入的真实归属
            thread_id=state.get("thread_id") or None)
        if item:
            answer += "\n\n[asset:%s %s]" % (item["id"], item["summary"])
            checks["asset"] = dict(item)
    # O1-P8：cits[:20] 截断前的总数入 checks，「共 N 条证据」类自述可溯源。
    checks["citations_total"] = len(cits)
    charts_out: list[dict] = []
    if chart_items:
        from . import charts as _charts
        sc_chart = _charts.recommend_scatter_chart(
            chart_items,
            buckets=checks["buckets"],
            constraints_summary=_describe_constraints(stats.get("constraints") or {}, stats),
            thresholds={"rush_min": -15, "stable_min": 5, "safe_min": 20},
        )
        if sc_chart:
            charts_out.append(sc_chart)
        ranked = sorted(chart_items, key=lambda x: float(x.get("score") or 0), reverse=True)
        bar_c = _charts.category_bar_chart(
            "推荐院校 MCDA 综合分对比",
            [f"{x['school']} ({x['bucket']})" for x in ranked],
            [float(x.get("score") or 0) for x in ranked],
            unit="分",
            orientation="horizontal",
            zero_baseline=True,
            source="engine",
            subtitle="按 MCDA 综合评分降序排列（满分 100）",
            series_name="MCDA 评分",
            items_meta=[{
                "bucket": x["bucket"],
                "delta": x["delta"],
                "median_line": x["median_line"],
                "quota": x["quota_raw"],
            } for x in ranked],
        )
        if bar_c:
            charts_out.append(bar_c)
    return {"rows": [], "answer": answer, "citations": cits[:20],
            "charts": charts_out, "checks": checks}


