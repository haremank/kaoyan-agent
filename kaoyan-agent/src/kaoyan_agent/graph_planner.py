# -*- coding: utf-8 -*-
"""graph_planner: R47 查询规划、通道分流与澄清节点（从 graph.py 拆分）。"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import date as _date

from .graph_text import _known_names, extract_school, extract_school_multi
from .query_parse import YEAR_MAX, YEAR_MIN, conj_years, multi_year_pair, out_of_bounds_year, resolve_time_slots
from .state import AgentState
from .regions import (
    PROVINCE_KEYS as _PROVINCE_KEYS,
    REGION_PROVINCES as _RP,
    REGION_SCHOOLS as _REGION_SCHOOLS_MAP,
    parse_duration_years as _parse_duration_years,
    parse_multi_values as _parse_multi_values,
    parse_province_areas as _parse_province_areas,
    parse_study_modes as _parse_study_modes,
    parse_tiers as _parse_tiers,
)

_log = logging.getLogger("kaoyan.graph")


def _g():
    from . import graph
    return graph

_PLANNER_SYSTEM = (
    "你是「考研数据问答助手」的查询规划器（只做需求理解与结构化拆解，**绝对不要写 SQL**）。"
    "只输出一个 JSON 对象，不要 markdown、不要额外解释。\n\n"
    "action 取值：\n"
    "- chat：寒暄、学习方法、备考心态、对上一轮答案的追问解释、能力/身份问题，无需查库。\n"
    "- lookup：点名具体 1 所或少数量院校查分数线/名额/科目/目录。\n"
    "- faceted_search：**不点名学校**（或点名地区/层级/分数区间/专业大类/考试科目如「考运筹学的学校有哪些」「华东985 340-370分计算机」）的多维条件检索。\n"
    "- compare：对比两所或多所院校/专业（系统会优先按 11408/22408/自命题 分组对比并标注跨科目差异）。\n"
    "- judge：冲稳保 / 能不能上 / 择校评估。\n"
    "- clarify：仅当用户要查某单校数据但完全没有任何可用条件（无校名、无地区/层级/分数/大类/科目、且无焦点）时才用。\n\n"
    "重要规则：\n"
    "1. **不再强制校名**：只要用户给出了 分数区间/W值、大区或省份、A/B区、985/211/双一流（多选写逗号如 \"985,211\"）、专业大类、细分专业、考试科目（如 运筹学、408、数一，组合用逗号如 \"运筹学,数一\"）或新开专业/建专业年份中的任意条件，即可直接 `faceted_search` 或 `compare`，schools 留 `[]`，不要 clarify！\n"
    "2. schools 优先使用 `candidate_schools` 或 `focus_schools` 中的规范校名；提到明显不在库内的学校时设 `unknown_school=true`。\n"
    "3. 分数区分总分（score_min/score_max，一般 200-450）和超国家线分差（w_min/w_max，如 W 20-50）；「350分左右」可拆为 340-360。\n"
    "4. region 可多选七大区（逗号分隔如 \"华东,华北\"），具体省市填 province（可多选逗号分隔如 \"北京,上海\"），A区/B区填 province_area（\"A\"/\"B\"/\"A,B\"），层级填 tier（\"985,211\"）。\n"
    "5. major_category 可多选门类或大类名称（逗号分隔如 \"计算机,电子信息\"、\"统计大类\"）；具体专业关键词填 major_keyword；6位/4位代码填 major_code。若用户只问某个大类下有哪些专业可选（如「我想考统计大类，有哪些专业可以选择」），设 action=\"faceted_search\"，填 major_category=\"stat\"（或\"统计大类\"），major_keyword 留 null、schools 留 []。\n"
    "6. 考试科目填 subject_term（如「运筹学」「408」「11408」「22408」「运筹学,数一」）；若上下文 `prev_faceted` 非空且当前问句只是**追加或收窄条件**（如「学费低于两万的专业有哪些」「华东地区的呢」「只看非全」「只看专硕」），未更换学校或大类且未说「不限专业/重查」，必须**继承保留 `prev_faceted` 中的 major_category/major_keyword/degree_type 等前提条件**并叠加新条件；但若用户**切换地区**（如给出新 province 则清空旧 region/province_area，给出新 region 则清空旧 province）。\n"
    "7. 若用户按「2027新开专业/专业建立年份/首次招录年份」筛选，填 first_year_min / first_year_max（如2027新开专业填 2027/2027）。\n"
    "8. 培养方式填 study_mode（\"全日制\" / \"非全日制\" / \"全日制,非全日制\"）；学位类型填 degree_type（\"学硕\" / \"专硕\"，不限留 null）；学制年制填 duration_years（如 \"2,3\"）或区间 duration_min/duration_max；学费筛选（元/年，仅筛选区间/上限时才填，纯问「学费多少」留 null）填 tuition_min / tuition_max。\n"
    "9. 若用户要求对比不同专业/不同科目，设 `compare_cross_subject=true`。\n"
    "10. 若问句已给出 6 位专业代码（如 1453S1/085411），`major_keyword` 必须置 `null`（不要把口语专业名填进 major_keyword）；仅问难度/好不好考/值不值得等主观判断、且句中无分数线/科目/学费等数据维度时，`action` 设为 `judge`；单校同时问考试科目/考哪些内容/分数线等数据维度且叠加难度对比时，`action` 设为 `lookup`（数据维度优先）。\n"
    "11. `rewritten_intent` 用简洁一句话总结你理解的用户真实需求（查询与自由对话均必填）。\n\n"
    "只输出 JSON：\n"
    '{"action":"lookup","schools":[],"region":null,"province":null,"province_area":null,'
    '"tier":null,"major_category":null,"major_keyword":null,"major_code":null,'
    '"subject_term":null,"degree_type":null,"study_mode":null,"duration_years":null,"duration_min":null,"duration_max":null,'
    '"tuition_min":null,"tuition_max":null,"score_min":null,"score_max":null,"w_min":null,"w_max":null,'
    '"year":null,"year_from":null,"year_to":null,"first_year_min":null,"first_year_max":null,'
    '"dimensions":[],"compare_cross_subject":false,"unknown_school":false,"clarify_question":null,'
    '"rewritten_intent":"","reason":""}'
)


_CACHE_LOCK = threading.RLock()
_KNOWN_CACHE: set[str] | None = None
_KNOWN_STAMP: float | None = None
_PLANNER_SCHOOL_JSON: tuple[str, str] | None = None
_PLANNER_STAMP: float | None = None


def _alias_stamp() -> tuple:
    # Wave 6: 复用 _file_and_wal_key 感知主库与 -wal 变更，防止 WAL 写入后命中旧校名缓存
    from . import _alias
    from .forecast.identity import _file_and_wal_key
    return _file_and_wal_key(_alias._DB)


def _known_set() -> set[str]:
    # dim_school 全名集合（进程内按底座 mtime 失效；空结果不缓存——防 DB
    # 故障时把空集固化，修库后仍答不出校名）。router/planner 原先每请求
    # 重建 1,769 对映射。
    global _KNOWN_CACHE, _KNOWN_STAMP
    stamp = _alias_stamp()
    with _CACHE_LOCK:
        if _KNOWN_CACHE is not None and _KNOWN_STAMP != stamp:
            _KNOWN_CACHE = None
        if _KNOWN_CACHE is not None:
            return _KNOWN_CACHE
    from ._alias import iter_school_names
    s = _known_names(iter_school_names())
    with _CACHE_LOCK:
        if _KNOWN_CACHE is not None and _KNOWN_STAMP == stamp:
            return _KNOWN_CACHE
        if s:
            _KNOWN_CACHE = s
            _KNOWN_STAMP = stamp
        return s


def _planner_school_json() -> tuple[str, str]:
    # planner system prompt 的校名/别名 JSON。原先每请求全量 json.dumps
    # （1,108 校 + 别名）——序列化开销之外，这坨 JSON 每次注进 prompt 是
    # 规划延迟与 token 费用大头。按底座 mtime 失效，空结果不缓存。
    global _PLANNER_SCHOOL_JSON, _PLANNER_STAMP
    stamp = _alias_stamp()
    with _CACHE_LOCK:
        if _PLANNER_SCHOOL_JSON is not None and _PLANNER_STAMP != stamp:
            _PLANNER_SCHOOL_JSON = None
        if _PLANNER_SCHOOL_JSON is not None:
            return _PLANNER_SCHOOL_JSON
    from ._alias import iter_school_names
    pairs = list(iter_school_names())
    known = {full for _, full in pairs}
    aliases = {name: full for name, full in pairs if name != full}
    pair_json = (
        json.dumps(sorted(known), ensure_ascii=False),
        json.dumps(aliases, ensure_ascii=False),
    )
    with _CACHE_LOCK:
        if _PLANNER_SCHOOL_JSON is not None and _PLANNER_STAMP == stamp:
            return _PLANNER_SCHOOL_JSON
        if known:
            _PLANNER_SCHOOL_JSON = pair_json
            _PLANNER_STAMP = stamp
        return pair_json


def _planner_enabled() -> bool:
    """真实模型模式默认开启（KY_PLANNER=0 可关闭）；none/mock 测试档默认关闭保离线基线。"""
    raw = os.environ.get("KY_PLANNER")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() not in ("0", "false", "off", "no")
    return os.environ.get("KAUYAN_LLM", "none").strip().lower() == "real"


def _parse_plan(text: str) -> dict | None:
    """从模型输出里取第一个完整 JSON 对象；坏 JSON 一律 None → 回退。"""
    if not text:
        return None
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.M).strip()
    i, j = s.find("{"), s.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        obj = json.loads(s[i:j + 1])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _resolve_school(name: str, known: set[str]) -> str | None:
    """把 planner 给的校名归一成库内全名；库外/歧义返回 None。"""
    s = str(name or "").strip()
    if not s:
        return None
    if s in known:
        return s
    hits = extract_school_multi(s)
    if len(hits) == 1:
        return hits[0]
    return extract_school(s)


def _focus_of(prev: dict) -> list[str]:
    focus = [str(x) for x in (prev.get("focus_schools") or []) if x]
    if not focus and prev.get("school"):
        focus = [str(prev["school"])]
    return focus


def _region_schools(name: str, known: set[str]) -> list[str]:
    """planner 抽出的地区名 → 库内院校；只认静态地域表，不猜校名。"""
    key = str(name or "").strip()
    for suffix in ("地区", "省市", "市", "省"):
        if key.endswith(suffix) and len(key) > len(suffix):
            key = key[:-len(suffix)]
            break
    names = _REGION_SCHOOLS_MAP.get(key) or []
    if not names:
        for k in sorted(_g()._REGION_KEYS, key=len, reverse=True):
            if k in key:
                names = _REGION_SCHOOLS_MAP[k]
                break
    return [s for s in names if s in known]


def _plan_to_state(plan: dict, q: str, focus: list[str],
                   known: set[str]) -> dict:
    """把 planner JSON 转成 AgentState 槽位；任何不合法都返回 fallback。"""
    action = str(plan.get("action") or "").strip().lower()
    if action not in _g()._PLAN_ACTIONS:
        return {"route": {"mode": "planner", "fallback": True,
                          "error": "bad_action"}}
    raw_schools = plan.get("schools") or []
    if not isinstance(raw_schools, list):
        raw_schools = []
    schools: list[str] = []
    unknown = bool(plan.get("unknown_school"))
    for name in raw_schools[:12]:
        resolved = _resolve_school(name, known)
        if resolved and resolved not in schools:
            schools.append(resolved)
        elif str(name or "").strip():
            unknown = True

    def _opt_str(val) -> str | None:
        s = str(val).strip() if val is not None else ""
        return s or None

    def _opt_int(val) -> int | None:
        try:
            return int(val) if val is not None and str(val).strip() != "" else None
        except (TypeError, ValueError):
            return None

    def _opt_float(val) -> float | None:
        try:
            return float(val) if val is not None and str(val).strip() != "" else None
        except (TypeError, ValueError):
            return None

    region_raw = _opt_str(plan.get("region"))
    province_raw = _opt_str(plan.get("province"))
    province_area = _opt_str(plan.get("province_area"))
    if province_area:
        try:
            pa_list = _parse_province_areas(province_area)
            province_area = ",".join(pa_list) if pa_list else None
        except ValueError:
            province_area = None
    tier_raw = plan.get("tier")
    try:
        t_list = _parse_tiers(tier_raw)
        tier = ",".join(t_list) if t_list else None
    except ValueError:
        tier = None
    major_category = _opt_str(plan.get("major_category"))
    major_keyword = _opt_str(plan.get("major_keyword"))
    subject_term = _opt_str(plan.get("subject_term"))
    study_mode = None
    if plan.get("study_mode") not in (None, "", []):
        try:
            sm_list = _parse_study_modes(plan.get("study_mode"))
            study_mode = ",".join(sm_list) if sm_list else None
        except ValueError:
            study_mode = None
    duration_years = None
    if plan.get("duration_years") not in (None, "", []):
        try:
            dl = _parse_duration_years(plan.get("duration_years"))
            duration_years = ",".join(str(int(x) if x.is_integer() else x) for x in dl) if dl else None
        except ValueError:
            duration_years = None
    duration_min = _opt_float(plan.get("duration_min"))
    duration_max = _opt_float(plan.get("duration_max"))
    tuition_min = _opt_int(plan.get("tuition_min"))
    tuition_max = _opt_int(plan.get("tuition_max"))
    score_min = _opt_int(plan.get("score_min"))
    score_max = _opt_int(plan.get("score_max"))
    w_min = _opt_int(plan.get("w_min"))
    w_max = _opt_int(plan.get("w_max"))
    first_year_min = _opt_int(plan.get("first_year_min"))
    first_year_max = _opt_int(plan.get("first_year_max"))

    # 结合确定性抽取 + 上轮多维上下文（避免模型丢掉多选或三维筛选项）
    _prev_fac = plan.get("_prev_faceted") if isinstance(plan.get("_prev_faceted"), dict) else None
    _det_fac = _g()._extract_faceted_from_q(q, _prev_fac, has_explicit_school=bool(schools))
    _explicit_cat_or_kw = bool(major_category or major_keyword)
    if _det_fac.get("major_category") and not major_category:
        major_category = _det_fac["major_category"]
    if major_category and _g().resolve_major_category_meta(major_category) and not major_keyword:
        # 已明确大类时保留纯净大类匹配，防止模型顺手把「统计大类」塞进 major_keyword 误杀
        pass
    if _det_fac.get("tier") and (not tier or len(_det_fac["tier"]) > len(tier)):
        tier = _det_fac["tier"]
    if _det_fac.get("study_mode") and not study_mode:
        study_mode = _det_fac["study_mode"]
    if _det_fac.get("duration_years") and not duration_years:
        duration_years = _det_fac["duration_years"]
    if duration_min is None and _det_fac.get("duration_min") is not None:
        duration_min = _det_fac["duration_min"]
    if duration_max is None and _det_fac.get("duration_max") is not None:
        duration_max = _det_fac["duration_max"]
    if tuition_min is None and _det_fac.get("tuition_min") is not None:
        tuition_min = _det_fac["tuition_min"]
    if tuition_max is None and _det_fac.get("tuition_max") is not None:
        tuition_max = _det_fac["tuition_max"]
    if _det_fac.get("subject_term"):
        if not subject_term:
            subject_term = _det_fac["subject_term"]
        else:
            merged_s = [x.strip() for x in re.split(r"[,，、\s]+", subject_term) if x.strip()]
            for x in _det_fac["subject_term"].split(","):
                if x and x not in merged_s:
                    merged_s.append(x)
            subject_term = ",".join(merged_s)
    if first_year_min is None and _det_fac.get("first_year_min") is not None:
        first_year_min = _det_fac["first_year_min"]
        first_year_max = _det_fac["first_year_max"]
    _has_new_constraint = bool(
        _det_fac or _g()._Q_NARROW_FOLLOW_RE.search(q)
        or any([
            region_raw, province_raw, province_area, tier, subject_term,
            study_mode, duration_years, duration_min is not None, duration_max is not None,
            tuition_min is not None, tuition_max is not None,
            score_min is not None, score_max is not None,
            w_min is not None, w_max is not None,
            first_year_min is not None, first_year_max is not None,
        ])
    )
    if _prev_fac and not schools and not _g()._FACET_RESET_RE.search(q) and _has_new_constraint:
        region_raw = region_raw or _prev_fac.get("region")
        province_raw = province_raw or _prev_fac.get("province")
        province_area = province_area or _prev_fac.get("province_area")
        if not _explicit_cat_or_kw:
            major_category = major_category or _prev_fac.get("major_category")
            major_keyword = major_keyword or _prev_fac.get("major_keyword")
        study_mode = study_mode or _prev_fac.get("study_mode")
        duration_years = duration_years or _prev_fac.get("duration_years")
        if duration_min is None:
            duration_min = _prev_fac.get("duration_min")
        if duration_max is None:
            duration_max = _prev_fac.get("duration_max")
        if tuition_min is None:
            tuition_min = _prev_fac.get("tuition_min")
        if tuition_max is None:
            tuition_max = _prev_fac.get("tuition_max")
        if score_min is None:
            score_min = _prev_fac.get("score_min")
        if score_max is None:
            score_max = _prev_fac.get("score_max")

    reg_list: list[str] = []
    prov_list: list[str] = _parse_multi_values(province_raw)
    for tok in _parse_multi_values(region_raw):
        rk = tok[:-2] if tok.endswith("地区") else tok
        if rk in _RP:
            if rk not in reg_list:
                reg_list.append(rk)
        elif rk in _PROVINCE_KEYS and rk not in prov_list:
            prov_list.append(rk)
    region_canon = ",".join(reg_list) if reg_list else None
    province = ",".join(prov_list) if prov_list else None

    has_other_faceted = any([
        province_area, tier, major_category, major_keyword, subject_term,
        study_mode, duration_years,
        duration_min is not None, duration_max is not None,
        tuition_min is not None, tuition_max is not None,
        score_min is not None, score_max is not None,
        w_min is not None, w_max is not None,
        first_year_min is not None, first_year_max is not None,
    ])
    has_faceted = bool(region_canon or province or has_other_faceted)

    has_strict_faceted = any([
        bool(schools), unknown, bool(plan.get("major_code") or _g()._CODE_RE.search(q)),
        tier, region_canon, province, major_keyword,
        duration_years,
        duration_min is not None, duration_max is not None,
        tuition_min is not None, tuition_max is not None,
        score_min is not None, score_max is not None,
        w_min is not None, w_max is not None,
        first_year_min is not None, first_year_max is not None,
        bool(study_mode and "," not in str(study_mode)),
        bool(province_area and "," not in str(province_area)),
    ])
    sub_intent = _g()._detect_sub_intent(
        q, has_explicit_school=bool(schools), has_strict_filter=has_strict_faceted,
    )
    if sub_intent in ("concept_compare", "policy_qa"):
        action = "chat"
        region_canon = province = province_area = None
        major_category = major_keyword = subject_term = study_mode = None
        has_faceted = False
    elif sub_intent in ("global_stats", "frontier_change", "frontier_new_major", "forecast"):
        if action in ("chat", "clarify"):
            action = "faceted_search" if sub_intent != "forecast" else "lookup"

    # R64b（P1）：地域 listing 语义优先（「上海有哪些院校」且无层级/专业/分数等条件时）
    list_hits = ([] if (has_other_faceted or sub_intent in ("concept_compare", "policy_qa", "global_stats")) else _g()._region_list_schools(q, known))
    if list_hits and action in ("lookup", "chat", "clarify"):
        schools, action = list_hits, "lookup"
        region_canon = province = None
        has_faceted = False
    region_hit = bool(list_hits)
    # 城市级地域名（如武汉/成都/南京）仍按静态白名单展开；省级/大区级优先交多维检索
    if not schools and region_raw and not region_canon and not province:
        rs = _region_schools(region_raw, known)
        if rs:
            schools, region_hit = rs, True
            if action in ("chat", "clarify"):
                action = "lookup"
    if action in ("chat", "clarify") and not schools and not has_faceted:
        rs = [s for s in _g()._region_schools_expanded(q, known) if s in known]
        if len(rs) >= 2:
            schools, action, region_hit = rs, "lookup", True
    if action in ("lookup", "judge", "clarify", "compare") and not schools and not has_faceted and focus:
        schools = list(focus)
        action = "judge" if action == "judge" else ("compare" if action == "compare" else "lookup")
    if action in ("lookup", "judge") and not schools and not unknown and not has_faceted and sub_intent not in ("global_stats", "frontier_change", "frontier_new_major"):
        action = "clarify"
    if has_faceted and action in ("clarify", "chat") and sub_intent not in ("concept_compare", "policy_qa"):
        action = "faceted_search"

    if unknown:
        schools, action = [], "lookup"

    # R58：集合指代（「等上海院校」）→ 地域白名单并集；不受“无显式校名”限制。
    set_schools = _g()._region_set_schools(q)
    if set_schools:
        schools = set_schools + [s for s in schools if s and s not in set_schools]
        region_hit = True
        if action in ("chat", "clarify"):
            action = "lookup"

    codes = _g()._CODE_RE.findall(q)
    if not codes:
        codes = [c for c in _g()._DISC_RE.findall(q) if _g().is_discipline_code(c)]
    plan_major = str(plan.get("major_code") or "").strip()
    if plan_major and not (_g()._CODE_RE.fullmatch(plan_major)
                           or (len(plan_major) == 4
                               and _g().is_discipline_code(plan_major))):
        plan_major = ""
    if len(codes) == 1:
        major = codes[0]
    elif len(codes) >= 2:
        major = plan_major if plan_major in codes else ""
    else:
        major = plan_major
        if not major and focus and schools == focus and not has_faceted:
            major = str((plan.get("_focus_major") or ""))
    major = major or None
    if major and _g()._CODE_RE.fullmatch(major):
        # 6 位精确专业码已唯一确定专业，禁止口语 major_keyword 二次 AND 过滤误杀
        major_keyword = None
        has_other_faceted = any([
            province_area, tier, major_category, subject_term,
            study_mode, duration_years,
            duration_min is not None, duration_max is not None,
            tuition_min is not None, tuition_max is not None,
            score_min is not None, score_max is not None,
            w_min is not None, w_max is not None,
            first_year_min is not None, first_year_max is not None,
        ])
        has_faceted = bool(region_canon or province or has_other_faceted)
    raw_subject = plan.get("subject_filter")
    subject_filter = None
    if isinstance(raw_subject, list):
        subject_filter = [str(s)[:16] for s in raw_subject if s][:4] or None
    if not subject_filter:
        subject_filter = _g()._subject_filter(q) or None
    if subject_filter and not (
            _g()._CODE_RE.search(q)
            or any(_g().is_discipline_code(c) for c in _g()._DISC_RE.findall(q))):
        major = None

    def _year(v):
        try:
            y = int(v)
        except (TypeError, ValueError):
            return None
        return y

    year = _year(plan.get("year"))
    yf, yt = _year(plan.get("year_from")), _year(plan.get("year_to"))
    year_oob = None
    if year is not None and not (YEAR_MIN <= year <= YEAR_MAX):
        year_oob, year = year, None
    if yf is not None and not (YEAR_MIN <= yf <= YEAR_MAX):
        year_oob, yf = year_oob or yf, None
    if yt is not None and not (YEAR_MIN <= yt <= YEAR_MAX):
        year_oob, yt = year_oob or yt, None
    if yf is not None and yt is not None and yf > yt:
        yf, yt = yt, yf
    if year is None and yf is None and yt is None and focus and schools == focus:
        year = _year((plan.get("_focus_year") or None))
    if yf is None and yt is None and focus and schools == focus:
        yf = _year(plan.get("_focus_year_from"))
        yt = _year(plan.get("_focus_year_to"))
    _time = resolve_time_slots(q, supported=_g().supported_years())
    if _time.get("kind") == "multi-years":
        _cy = multi_year_pair(q)
        _y1b = _time.get("year") or (_cy[0] if _cy else 0)
        _y2b = _cy[1] if _cy else None
        return {"route": {"mode": "planner", "fallback": False,
                          "action": "clarify"},
                "intent": "clarify", "planned": True,
                "clarify_question": (f"一次查一个年份更准：要 {_y1b} 年还是 "
                                     f"{_y2b} 年？"),
                "year": None, "year_from": None, "year_to": None,
                "checks": {"ordinal_miss": True, "multi_year_ambiguous": True}}
    _time_any = (_time["year"] is not None or _time["year_from"] is not None
                 or _time["year_to"] is not None
                 or _time.get("kind") == "history")
    if _time_any:
        year, yf, yt = _time["year"], _time["year_from"], _time["year_to"]
    if year is not None:
        yf = yt = None
    elif yf is not None or yt is not None:
        year = None

    dims = [d for d in (plan.get("dimensions") or [])
            if d in _g()._PLAN_DIMS]
    if not dims:
        dims = _g()._query_dimensions(q)

    compare_mode = (action == "compare") or (len(schools) >= 2 and any(
        w in q for w in ("对比", "比较", "哪个好", "区别", "差异", "vs", "VS")))
    # 单校附带「考试科目是什么/考哪些内容/难度对比如何」且未出现明确择校判断词时，走 lookup/info
    if action == "judge" and not _g()._judge_cue_hit(q) and (
            "subjects" in dims or _g()._CODE_RE.search(q)):
        action = "lookup"
    if action == "chat":
        intent = "chat"
    elif action == "clarify":
        intent = "clarify"
    elif action == "judge":
        intent = "judgment"
    else:
        intent = "info"
    # 政策类保底：点名了库内已知高校且命中政策/费用/复试等维度（非纯概念/闲聊）时，禁止 planner LLM 误判为 chat 绕开 BGE-M3
    if (
        intent == "chat"
        and schools
        and sub_intent not in ("concept_compare", "policy_qa")
        and any(d in dims for d in (
            "bonus_policy", "special_program", "equal_edu", "scholarship", "retest_policy",
            "tuition", "duration", "curriculum", "ratio", "admitted_min", "admitted_avg",
        ))
    ):
        intent = "info"
        action = "lookup"
    if len(schools) >= 2 and intent == "judgment" and not _g()._judge_cue_hit(q):
        intent = "info"

    school = schools[0] if len(schools) == 1 else None
    multi = schools if len(schools) >= 2 else []
    compare_pairs = _g()._extract_school_major_pairs(q) if not unknown else []
    if len(compare_pairs) >= 2:
        intent = "info"
        compare_mode = True
        school = None
        multi = list(dict.fromkeys(p["school"] for p in compare_pairs))
        major = None
        major_keyword = None
    if intent in ("chat", "clarify"):
        school, multi, compare_pairs = None, [], []

    clarify = str(plan.get("clarify_question") or "").strip()[:240]
    rewritten_intent = _opt_str(plan.get("rewritten_intent"))
    out = {
        "intent": intent,
        "school": school,
        "multi_schools": multi,
        "major_code": major,
        "major_category": major_category,
        "major_keyword": major_keyword,
        "subject_filter": subject_filter,
        "subject_term": subject_term,
        "region": region_canon,
        "province": province,
        "province_area": province_area,
        "tier": tier,
        "study_mode": study_mode,
        "duration_years": duration_years,
        "duration_min": duration_min,
        "duration_max": duration_max,
        "tuition_min": tuition_min,
        "tuition_max": tuition_max,
        "score_min": score_min,
        "score_max": score_max,
        "w_min": w_min,
        "w_max": w_max,
        "first_year_min": first_year_min,
        "first_year_max": first_year_max,
        "compare_mode": compare_mode,
        "compare_cross_subject": bool(plan.get("compare_cross_subject")),
        "compare_pairs": compare_pairs,
        "sub_intent": sub_intent,
        "rewritten_intent": rewritten_intent,
        "year": year,
        "year_from": yf,
        "year_to": yt,
        "year_oob": year_oob,
        "dimensions": dims,
        "clarify_question": clarify or CLARIFY_TEXT if intent == "clarify" else None,
        "planned": True,
        "route": {"mode": "planner", "fallback": False, "action": action,
                  "schools": schools, "unknown": unknown,
                  "region": region_raw or None, "region_hit": region_hit,
                  "faceted": has_faceted, "compare": compare_mode,
                  "subject": subject_filter or subject_term or None,
                  "focus_used": bool(focus and schools == focus),
                  "reason": str(plan.get("reason") or "")[:200]},
    }
    if _g()._web_negated(q):
        out["web"] = "off"
    elif _g()._web_intent_signal(q):
        out["web"] = "on"
    return out


# W5b（PLAN-KAOYAN-W5B-20261129-01）：快慢轨显式化——lane 判定前置到 planner
# 之前（v4.2 P1-4：lane 判定放 planner 之后必破 P50≤3s）。快轨 = 跳过 planner
# LLM，直接走既有确定性 router→info 模板直答路径；判定错误的代价只是少省一次
# LLM（router 本就是 planner 关闭时的兜底），因此规则必须**保守白名单、宁慢勿错**。
_LANE_DEEP_MARKERS = (
    "对比", "哪个好", "怎么选", "择校", "推荐", "排名", "性价比", "调剂",
    "预测", "走势", "趋势", "区间", "变化", "历年", "往年", "近", "概率",
    "建议", "哪些学校", "多少所", "冲", "保",
    "预估", "预计", "值不值", "值得吗", "好吗",
    "改考", "变更", "新开", "新设", "新增", "统计", "差异", "区别",
)


def _fast_lane_enabled() -> bool:
    """KY_FAST_LANE=1 默认开（v4.2 P1-5）；置 0 秒级回退全量旧路径。"""
    return os.environ.get("KY_FAST_LANE", "1").strip().lower() not in (
        "", "0", "false", "off")


def decide_lane(q: str, lane_ui: str | None = None) -> str:
    """受控规则快筛（<1ms，纯确定性）：fast 判据 = 明确数据信号 + 恰好单校 +
    明确年份 + 无深度标记。UI 强制 deep 恒 deep；其余一律 deep。api 层在闸门
    前调本函数定分轨配额，graph 内 lane_gate 用同一函数保持判定一致。"""
    if not _fast_lane_enabled():
        return "deep"
    if (lane_ui or "").strip().lower() == "deep":
        return "deep"          # v4.2：用户手动选深度 → 强制 deep
    if _g()._data_signal(q) != "strong":
        return "deep"          # 非明确数据问句（闲聊/模糊）不进快轨
    if _g().YEAR_RE.search(q) is None:
        return "deep"          # 无明确年份（含「近3年」区间类）
    if len(extract_school_multi(q, cap=12)) != 1:
        return "deep"          # 多校/零校（多校对比、继承指代、地域泛称）
    if any(m in q for m in _LANE_DEEP_MARKERS):
        return "deep"
    return "fast"


def lane_gate(state: AgentState) -> AgentState:
    """lane 判定节点（planner 之前）：状态带 lane（api 传入 UI 偏好）时用同
    一 decide_lane 复判；纯图内调用（测试/golden）按问题文本自判。"""
    lane = decide_lane(state.get("question", ""), state.get("lane"))
    return {"lane": lane}


def route_lane(state: AgentState) -> str:
    return "router" if state.get("lane") == "fast" else "planner"


def _planner_fast_path(state: AgentState) -> bool:
    """保留符号兼容；FEAT-20261125-01 P3 起默认不再跳过需求理解，全量进 planner。"""
    return False


def _multi_year_clarify_guard(q: str) -> dict | None:
    """A2FIX-NEG-T2（20261130）：多单年并列（P2-1）确定性澄清护栏。

    real 模式 planner（FEAT-20261125-01）成为首槽位源后，LLM 计划的
    intent 会被 route_after_planner 按 R53b 交给 chat 节点兜底；chat 节点用
    checks={chat,...} 整体覆盖 state，multi_year_ambiguous 与 clarify_question
    随之丢失（golden NEG-T2 失守：intent=chat、school=None、mflag 丢）。
    本护栏与 router_node 的 P2-1 判定**同源**（resolve_time_slots
    kind=multi-years + conj_years），在 planner 产出合并后强制恢复确定性
    clarify 语义；话术模板与 router_node 的 _clarify_multi 分支保持同文
    （两处改动须同步）。planner 关闭时不会被调用，offline 行为逐字节不变。"""
    t = resolve_time_slots(q, supported=_g().supported_years())
    if t.get("kind") != "multi-years":
        return None
    cy = conj_years(q)
    if not cy:
        return None
    from .query_parse import is_plan_compare_pair as _is_plan_cmp
    _sup = _g().supported_years()
    _max_py = int(_sup[1]) if (_sup and _sup[1]) else None
    if _is_plan_cmp(q, cy, max_plan_year=_max_py):
        # 共享判定：双年招生计划/名额对比直转区间查询（NEG-T2「东南2023和2025院线对比」仍严格澄清）
        return None
    judg_like = any(h in q for h in _g().JUDGMENT_HINTS)
    tpl = ("判断类问题一次看一个年份更准（两年对比需要先定年份口径，"
           "否则引擎与口径对不上）：要 {0} 年还是 {1} 年？"
           if judg_like else
           "两年对比需要先定年份口径（不同年份的发布粒度可能不同），"
           "一次查一个年份更准：要 {0} 年还是 {1} 年？"
           "（想一次看两年变化，直接说「{0} 到 {1} 年」查区间即可）")
    # school 与 router 同口径：恰一校才落槽（多校/零校均 None）；
    # clarify 分支不保留多校列表（router 对非 info intent 置空同语义）。
    sch = extract_school_multi(q, cap=12)
    cq = tpl.format(cy[0], cy[1])
    if _g()._contract_rail_enabled():
        _m_codes = _g()._CODE_RE.findall(q or "")
        _guard_scope = " ".join(x for x in (
            sch[0] if len(sch) == 1 else "、".join(sch[:3]),
            _m_codes[0] if _m_codes else "",
        ) if x)
        if _guard_scope:
            cq = f"对比 {_guard_scope}：{cq}"
    return {"intent": "clarify",
            "clarify_question": cq,
            "school": sch[0] if len(sch) == 1 else None,
            "multi_schools": [],
            "year": None, "year_from": None, "year_to": None}


def _block_trim_history(hist: list[dict], trigger: int = 10, keep: int = 6,
                        total_msgs: int | None = None) -> list[dict]:
    """Epoch 分块冻结历史窗口（有 total_msgs 时按固定步长冻结起点，避免滑窗退化）。"""
    from .history_window import epoch_slice_history
    return epoch_slice_history(hist, total_msgs=total_msgs, trigger=trigger, keep=keep)


def planner_node(state: AgentState) -> AgentState:
    """R47 + FEAT-20261125-01 P3：轻量级 LLM 语义理解（不注入全表校名、绝不写 SQL）。"""
    if not _planner_enabled():
        return {}
    q = state.get("question", "")
    if _g().is_garbled(q):
        return {}
    if (year_oob := out_of_bounds_year(q)) is not None:
        return {"intent": "info", "planned": True, "year_oob": year_oob,
                "route": {"mode": "planner", "fallback": False, "reason": "year_oob"}}
    from .query_parse import parse_ordinal as _parse_ordinal
    _ord_hint = _parse_ordinal(q)
    if (_ord_hint and _ord_hint.get("kind") == "schools"
            and _ord_hint.get("indices") != "all"):
        return {}
    prev = state.get("prev_slots") or {}
    focus = _focus_of(prev)
    known = _known_set()
    # 仅注入从问题中预提取的候选校名与专业码（替代 1,108 校全量 JSON，缩减 95% prompt）
    cand_schools = extract_school_multi(q, cap=12) or []
    cand_codes = _g()._CODE_RE.findall(q) or [c for c in _g()._DISC_RE.findall(q) if _g().is_discipline_code(c)]
    focus_info = {"schools": focus, "major_code": prev.get("major_code"), "year": prev.get("year"), "year_from": prev.get("year_from"), "year_to": prev.get("year_to"), "degree_type": prev.get("degree_type"), "study_mode": prev.get("study_mode"), "subject_term": prev.get("subject_term"), "subject_filter": prev.get("subject_filter"), "user_score": prev.get("score") or prev.get("estimate") or state.get("score"), "score_scale": prev.get("full_score_scale") or prev.get("score_scale"), "prev_faceted": prev.get("faceted_ctx"), "candidate_schools": cand_schools[:12], "candidate_codes": cand_codes[:8]}
    raw_hist = [m for m in (state.get("history") or [])
                if m.get("role") in ("user", "assistant")]
    hist = _block_trim_history(raw_hist, trigger=16, keep=8,
                               total_msgs=state.get("history_total_msgs"))
    messages = [
        {"role": "system", "content": _PLANNER_SYSTEM},
        *hist,
        {"role": "user",
         "content": f"<sent_at>{_date.today().isoformat()}</sent_at>\n当前问题：{q}\n上下文与候选实体："
         + json.dumps(focus_info, ensure_ascii=False)
         + "\n请只输出 JSON。"},
    ]
    w = _g()._writer()
    try:
        _g()._step(w, "理解问题", "结合上下文判断查询目标")
        buf: list[str] = []
        usage: dict = {}
        from .llm import cache_call_kind
        with cache_call_kind("planner"):
            _plan_eff = os.environ.get("KAUYAN_PLANNER_EFFORT", "off")
            for kind, text in _g()._LLM.stream(messages, effort=_plan_eff):
                if kind == "content":
                    buf.append(text)
                    if sum(len(x) for x in buf) > 6000:
                        break
                elif kind == "usage" and isinstance(text, dict):
                    usage.update(text)
        raw = "".join(buf)
    except Exception as e:
        _log.warning("planner fallback: %r qlen=%d", e, len(q))
        return {"route": {"mode": "planner", "fallback": True,
                          "error": type(e).__name__}}
    plan = _parse_plan(raw)
    if plan is None:
        _log.warning("planner invalid json qlen=%d", len(q))
        return {"route": {"mode": "planner", "fallback": True,
                          "error": "invalid_json"}}
    plan["_focus_major"] = prev.get("major_code")
    plan["_focus_year"] = prev.get("year")
    plan["_focus_year_from"] = prev.get("year_from")
    plan["_focus_year_to"] = prev.get("year_to")
    plan["_prev_faceted"] = prev.get("faceted_ctx")
    out = _plan_to_state(plan, q, focus, known)
    # SUBJECT-SEARCH-20261122-01：仅当无其它多维条件且 planner 误判时强制 info（概念对比/政策问先放行）。
    if (out.get("sub_intent") not in ("concept_compare", "policy_qa")
            and _g()._subject_search_query(
                q, (state.get("prev_slots") or {}).get("subject_search"))):
        out["intent"] = "info"
    # A2FIX-NEG-T2：多单年并列澄清护栏（详见 _multi_year_clarify_guard）——
    # 在 planner 产出合并、全部 planner 内改写之后套用，planner 的 LLM intent
    # 不得覆盖 P2-1 确定性契约；fallback（LLM 坏 JSON/坏 action）交回 router。
    if not out.get("route", {}).get("fallback"):
        _myg = _multi_year_clarify_guard(q)
        if _myg is not None:
            out.update(_myg)
            out["checks"] = {**(out.get("checks") or {}),
                             "ordinal_miss": True,
                             "multi_year_ambiguous": True}
            if isinstance(out.get("route"), dict):
                out["route"]["action"] = "clarify"
    if usage:
        out["planner_usage"] = usage
    if out.get("web") == "on" and state.get("web") == "off":
        out["web"] = "off"     # R63：用户显式关闭联网压倒问句意图
    if out.get("route", {}).get("fallback"):
        _log.warning("planner rejected plan qlen=%d reason=%s", len(q),
                     out["route"].get("error"))
    else:
        _log.info("planner action=%s schools=%d focus=%s years=%s-%s qlen=%d",
                  out["route"].get("action"),
                  len(out.get("multi_schools") or
                      ([out["school"]] if out.get("school") else [])),
                  bool(focus), out.get("year_from"), out.get("year_to"), len(q))
    return _g()._attach_question_contract(state, out)


def route_after_planner(state: AgentState) -> str:
    if state.get("planned"):
        if state.get("year_oob") is not None:
            return "info"
        intent = state.get("intent")
        q_txt = state.get("question", "")
        if _g()._recommend_flag() and _g()._is_boom_bust_ranking_intent(q_txt) and not (
            (state.get("checks") or {}).get("multi_year_ambiguous")
        ):
            return "school_recommend"
        if intent == "clarify":      # R53b：planner 的 clarify 计划也交给 chat 兜底
            # A2FIX-NEG-T2：多单年并列（P2-1）是确定性澄清契约——mflag 在手时
            # 直送 clarify 节点出固定话术。chat 节点会用 checks={chat,...} 整体
            # 覆盖 state 并把 intent 改写为 chat（FEAT-20261125-01 回归点）。
            if (state.get("checks") or {}).get("multi_year_ambiguous"):
                return "clarify"
            return "chat"
        # W5g：flag 开 + 择校/爆冷爆热排行意图 → MCDA / 排行节点（关时逐字节走原路径）
        if _g()._recommend_flag() and (
            intent == "judgment" or _g()._is_boom_bust_ranking_intent(state.get("question", ""))
        ) and _g()._is_recommend_intent(state.get("question", "")):
            return "school_recommend"
        return intent if intent in ("info", "judgment", "chat") else "router"
    return "router"


# R36：缺槽位时的澄清话术。**不调用模型、不检索**——比「按闲聊糊过去」更接近
# 真实需求（「2026 院线出了吗」问的确实是数据），也比「硬查 0 行再联网」干净。
# W5e 路径③：正面说明「为什么需要澄清」（缺院校槽无法定位数据行）。
CLARIFY_TEXT = ("想查哪所学校？需要院校名才能定位库内的分数线数据行——给我院校"
                "全名就行，比如「华中科技大学 计算机 2026 院线」；"
                "如果是想随便聊聊，直接说就好。")


def clarify_node(state: AgentState) -> AgentState:
    w = _g()._writer()
    _g()._step(w, "需要补充院校", "本轮没有可用的院校槽位")
    # R47：planner 能结合焦点生成自然追问（如「要三所都列，还是指定一所？」）；
    # 没有 planner 时仍用固定话术，保证离线/测试行为不变。
    text = (state.get("clarify_question") or "").strip() or CLARIFY_TEXT
    # C7：router 的 ordinal_miss / multi_year_ambiguous 是澄清依据，必须留痕到
    # 最终 state（golden NEG-T2 依赖）；此前被 {"clarify": True} 整体覆盖丢失。
    return {"rows": [], "answer": text, "citations": [], "charts": [],
            "checks": {**(state.get("checks") or {}), "clarify": True}}


