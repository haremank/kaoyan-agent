# -*- coding: utf-8 -*-
"""graph_subject: 专业大类/科目检索与目录直答子路径（从 graph.py 拆分）。"""
from __future__ import annotations

import re

from .graph_text import extract_school, extract_school_multi
from .state import AgentState
from .tools.subject import resolve_subject, search_by_subject


def _g():
    from . import graph
    return graph

_MAJOR_TERMS = (
    ("经管", ("经济", "管理")),
    ("金融", ("金融",)),
    ("会计", ("会计",)),
    ("审计", ("审计",)),
    ("法学", ("法学",)),
    ("医学", ("医学",)),
    ("教育", ("教育",)),
    ("心理", ("心理",)),
    ("新闻", ("新闻",)),
    ("文学", ("文学",)),
    ("历史", ("历史",)),
    ("哲学", ("哲学",)),
    ("艺术", ("艺术",)),
    ("计算机", ("计算机",)),
    ("软件", ("软件",)),
    ("人工智能", ("人工智能",)),
    ("通信", ("通信",)),
    ("电子", ("电子",)),
    ("数学", ("数学",)),
    ("统计", ("统计",)),
    ("物理", ("物理",)),
    ("化学", ("化学",)),
    ("材料", ("材料",)),
    ("机械", ("机械",)),
    ("土木", ("土木",)),
)

# R63：主关键词目录 0 命中时的同族回退词——目录命名常不含用户口语
# （上财「计算机」目录里只有「软件工程/电子信息」）。只在 0 命中时使用，
# 不改变既有主关键词收窄行为（受保护测试依赖）。
_MAJOR_FAMILY = {
    "计算机": ("软件", "电子信息", "计算机技术", "网络空间安全"),
    "软件": ("计算机", "电子信息"),
    "电子信息": ("计算机", "通信", "电子"),
    "人工智能": ("计算机", "软件", "电子信息"),
    "通信": ("电子", "信息"),
}


def _major_query(q: str) -> tuple[str | None, list[str]]:
    """从问题里识别专业大类，返回 (展示名, 目录匹配词)。R56 全库覆盖用。"""
    for label, terms in _MAJOR_TERMS:
        if label in q:
            return label, list(terms)
    return None, []


# UI-FIX：追问指代词见 `memory_terms.FOLLOWUP_MAJOR_RE`——api 的跨会话继承与
# graph 的线程内追问共用同一张表，防止两处口径漂移（MEMORY-20261117-01）。


_CATALOG_ASK_RE = re.compile(
    r"有哪些|什么专业|专业目录|开设.{0,8}专业|相关.{0,4}专业|"
    r"专业有哪些|哪些专业")
_SCORE_WORD_RE = re.compile(r"院线|分数线|复试线|录取线|国家线|多少分|分数")


def _asks_catalog(q: str) -> bool:
    return bool(_CATALOG_ASK_RE.search(q)) and not _SCORE_WORD_RE.search(q)


# ---- SUBJECT-SEARCH-20261122-01：按考试科目反查（count-first + 分批） ----
# 意图检测 = 正则产候选 + resolve_subject 确认（解析器 0 命中即非科目问，
# 回落正常链路）；分数语境（R58E）整体排除。置于目录分支之前——
# 「考运筹学的专业有哪些」含「有哪些」会被 _asks_catalog 吞掉。
_SUBJ_SEARCH_RES = (
    # 考X的(专业|学校|院校|大学) / 考X有哪些(学校|院校|专业) / 考X的专业有哪些
    # / 考X的有哪些（01d：用户实测「山东财经的考运筹学的有哪些」漏检——
    # 「的有哪些」不带名词后缀的正则盲区）
    re.compile(r"考([一-鿿A-Za-z0-9（）]{2,12}?)(?:的(?:专业|学校|院校|大学)"
               r"|(?:的)?专业有哪些|的学校有哪些|有哪些(?:学校|院校|专业)"
               r"|(?:的)?有哪些)"),
    # 哪些(学校|院校|专业)…考X
    re.compile(r"哪些(?:学校|院校|专业)[会都能要]*考([一-鿿A-Za-z0-9（）]{2,12})"),
    # 业务课/初试科目/考试科目/自命题 是|考|为 X
    re.compile(r"(?:业务课|初试科目|考试科目|自命题科目)[考是为]"
               r"([一-鿿A-Za-z0-9（）]{2,12})"),
    # 裸问法句尾：「山东财经考运筹学」「考运筹学吗」「考运筹学的」——裸「考X」
    # 无后缀曾是漏检主因（线上误导性作答复现，2026-11-22）。置最后：后缀形态优先。
    re.compile(r"考([一-鿿A-Za-z0-9（）]{2,12}?)(?:的)?(?:吗|么|嘛)?[?？!！]*$"),
)
# 裸问法否定/无关守卫：「不考数学吗」「考上山东大学了吗」不当科目反查
_SUBJ_BARE_NEG_RE = re.compile(r"不考|不必考|不用考|无需考|别考|考上")
_SUBJ_TERM_STOP = {"专业", "学校", "院校", "大学", "什么", "哪个", "哪些",
                   "研究生", "考研", "什么专业", "哪些学校", "哪些专业",
                   "的有哪些", "有哪些"}
_SUBJ_LIST_ALL_RE = re.compile(
    r"都列出来|全部列出|列出所有|列出全部|所有学校|全部学校|所有院校|全部院校"
    r"|全列|都列一下|分批列出")
_SUBJ_NEXT_RE = re.compile(r"下一批|继续|接着列|再来一批|往下翻|后面还有")
# 收窄续问（无科目词、带上一轮科目上下文时继承）：「只看江苏」「985的学校呢」
_SUBJ_NARROW_RE = re.compile(r"只看|只查|只要|限定|筛一?下|挑一?下|的学校"
                             r"|的院校|的专业|呢[？?！!]?$")
_SUBJ_LISTALL_HINT = "都列出来"

# 省份/大区/类型/tier 的收窄词（从问句抽取；校名先剥掉防「山东大学」误命中「山东」）
from .tools.subject import _PROVINCES as _SUBJ_PROVINCES, \
    _REGION_PROVINCES as _SUBJ_REGIONS, _SCHOOL_TYPES as _SUBJ_TYPES
_SUBJ_TIER_RE = re.compile(r"985|211|双一流")


def _subject_filters_from_q(q: str) -> dict:
    """收窄词抽取：省份/大区/院校类型/tier。先剥校名，防「山东大学」误命中。"""
    try:
        rest = str(extract_school_multi(q) or [])
        for s in extract_school_multi(q) or []:
            q = q.replace(str(s), "\x00")
        rest = q
    except Exception:
        rest = q
    out: dict = {"province": None, "region": None, "school_type": None,
                 "tier": None}
    for p in sorted(_SUBJ_PROVINCES, key=len, reverse=True):
        if p in rest:
            out["province"] = p
            break
    for r in _SUBJ_REGIONS:
        if r in rest:
            out["region"] = r
            break
    for t in _SUBJ_TYPES:
        if t in rest:
            out["school_type"] = t
            break
    m = _SUBJ_TIER_RE.search(rest)
    if m:
        out["tier"] = m.group(0)
    return out


def _subject_search_query(q: str, prev_ctx: dict | None = None) -> dict | None:
    """科目反查意图：返回 {term, kind, names} 或 {term, error, error_names?}。

    None = 非科目问（分数语境/无候选/解析器 0 命中），走正常链路。
    code_ambiguous 是用户真问了自命题码 → 返回错误载体由答案层给引导。
    无科目词但有上一轮科目上下文 + 收窄/续翻词（「只看江苏」「下一批」）
    → inherit 载体（term/过滤从上下文取）；年份/专业码在场则不继承
    （「那2027呢」是数据追问，不是科目列表续问）。"""
    if _SCORE_WORD_RE.search(q):
        return None
    term = None
    for _i, rex in enumerate(_SUBJ_SEARCH_RES):
        m = rex.search(q)
        if m:
            # 裸问法（第 4 式）受否定守卫：「不考数学吗」「考上山东大学了吗」
            if _i == 3 and _SUBJ_BARE_NEG_RE.search(q):
                continue
            if re.search(r"(?:不|不用|无需|不必|别|不想)\s*$", q[:m.start()]):
                return {"term": m.group(1), "error": "negative_subject_unsupported"}
            for g in m.groups():
                if g:
                    term = g.strip()
                    break
            if term:
                break
    if not term or term in _SUBJ_TERM_STOP:
        if prev_ctx and prev_ctx.get("term") and (
                _SUBJ_NEXT_RE.search(q) or _SUBJ_LIST_ALL_RE.search(q)
                or (bool(_SUBJ_NARROW_RE.search(q))
                    and any(_subject_filters_from_q(q).values())
                    and not _g()._YEAR_ANY_RE.search(q)
                    and not _g()._CODE_RE.search(q))):
            return {"term": prev_ctx["term"], "kind": "name",
                    "names": list(prev_ctx.get("names") or []),
                    "inherit": True}
        return None
    # 纯数字候选 + 分数语境（「408 多分」「考了 408」）已在 _SCORE_WORD_RE 拦一层，
    # 这里再拦「408 分」这类无「分数」字样的变体。
    if term.isdigit() and re.search(r"\d\s*(?:多分|分|左右|上下)", q):
        return None
    res = _g().resolve_subject(term)
    if res.get("error") in (None, "code_ambiguous"):
        res["term"] = term
        return res
    return None


def _subj_citations(rows: list[dict], limit: int = 40) -> list[dict]:
    """plan_2027 行 → 引用卡（url/evidence_ref/grade/checked_at/year 五字段
    + values=[plan_count]（MEM-LLM-20261122-01 S1：列表形态对齐前端
    Array 契约与 verifier 数值对账；dict 形态会让 verifier 只迭代出键名）。"""
    out: list[dict] = []
    for r in rows[:limit]:
        pc = r.get("plan_count")
        out.append({
            "url": r.get("source_url"),
            "quote": None,
            "evidence_ref": "plan2027:%s:%s" % (r.get("school"),
                                                r.get("major_code")),
            "grade": r.get("value_status") or "observed",
            "checked_at": r.get("checked_at"),
            "year": 2027,
            "school": r.get("school"),
            "major_code": r.get("major_code"),
            "values": [pc] if pc is not None else [],
        })
    return out


def _subject_search_answer(state: AgentState, w, q: str, subj: dict) -> dict | None:
    """科目反查答案：歧义引导 / 校内列表 / count-first / 分批列表。"""
    prev = (state.get("prev_slots") or {}).get("subject_search") or {}
    explicit_school = _g().extract_school(q)
    f = _subject_filters_from_q(q)
    if subj.get("error") == "code_ambiguous":
        names = "、".join(subj.get("error_names") or [])
        _g()._step(w, "科目反查", f"{subj['term']}（自命题码歧义）")
        return {"rows": [], "charts": [], "citations": [],
                "answer": (f"「{subj['term']}」是自命题科目代码，各校对应科目不同"
                           f"（库内解析出 {subj.get('n_names') or '多种'} 种，例如：{names}）。"
                           f"请直接说科目名（如「考运筹学的学校」），"
                           f"或加上校名（如「山东大学考 829 的专业」）。"),
                "checks": {"subject_search": {"term": subj["term"],
                                              "deterministic": True,
                                              "ambiguous_code": True}}}
    term = subj["term"]
    _list_all_word = bool(_SUBJ_LIST_ALL_RE.search(q))
    _next_word = bool(_SUBJ_NEXT_RE.search(q))
    inherit = bool(subj.get("inherit"))
    if inherit:
        # 续翻/收窄：term 与过滤沿用上轮，本轮新收窄词可叠加
        term = prev.get("term") or term
        page = int(prev.get("page") or 0) + 1 if _next_word else 0
        merged = {k: prev.get(k)
                  for k in ("province", "region", "school_type", "tier")}
        for k, v in f.items():
            if v:
                merged[k] = v
        f = merged
        list_all = bool(prev.get("list_all")) or _list_all_word
    else:
        page = 0
        list_all = bool(_list_all_word and not explicit_school)
    by_school = (not explicit_school) or list_all or inherit
    # count-first 与分批列表共用 by_school_page 查询：样例 = 按专业数排序的
    # 真实 top 校（首页行样本会高估小校/漏大校），list_all 取 20 校/批，
    # count-first 取 8 校样例。
    _g()._step(w, "按考试科目反查", f"{term}（{len(subj.get('names') or [])} 个匹配科目名）")
    out = _g().search_by_subject(
        term, school=explicit_school, page=page,
        page_size=20 if (list_all or inherit) else 8,
        by_school_page=by_school, **f)
    if out.get("error") in ("db error",) or str(out.get("error") or "").startswith("db error"):
        return None
    names = out.get("names") or []
    checks = {"subject_search": {"term": term, "names": names[:12],
                                 "n_schools": out.get("n_schools"),
                                 "n_majors": out.get("n_majors"),
                                 "page": page, "deterministic": True}}
    payload = {"term": term, "page": page, "list_all": list_all,
               "school": explicit_school, **f}

    # A. 校内反查：直接列表（cap 40 行）
    if explicit_school:
        rows = out.get("rows") or []
        school = (rows[0]["school"] if rows else explicit_school)
        if not rows:
            hits = out.get("major_name_hits") or []
            lines = [f"- {h['name']}（{h['code']}）——它是**专业名**，"
                     f"不是初试科目" for h in hits[:5]]
            extra = ("\n可问「" + school + " " + (hits[0]["name"] if hits else term)
                     + "」查该专业的分数线与名额。") if hits else ""
            ans = (f"{school} 2027 招生计划中，初试科目考「{term}」的专业：0 个。"
                   + ("\n不过有名称相近的专业：\n" + "\n".join(lines)
                      + extra if hits else
                      f"\n库内科目也没有名称含「{term}」的组合；"
                      f"部分校未公布科目，或该校确实不考此科目。"))
            return {"rows": [], "charts": [], "citations": [], "answer": ans,
                    "school": school, "checks": checks,
                    "intent": "info", "subject_search": payload}
        lines = []
        for r in rows[:40]:
            _dir = f"· {r['direction_name']} " if r.get("direction_name") else ""
            _plan = (f"· 计划 {r['plan_count']} 人" if r.get("plan_count")
                     is not None else "")
            _sub = "、".join(r.get("matched_subjects") or
                             [s["name"] for s in r.get("subjects")[:1]])
            lines.append(f"- {r['major_name']}（{r['major_code']}）{_dir}"
                         f"{_plan} · 考{_sub}")
        more = f"\n- …另有 {max(0, out['n_rows'] - 40)} 条方向明细未列出" \
            if out.get("n_rows", 0) > 40 else ""
        ans = (f"{school} 2027 招生计划中，初试科目考「{term}」的专业共 "
               f"{out['n_majors']} 个（{out['n_rows']} 条方向明细）：\n"
               + "\n".join(lines) + more
               + f"\n\n说明：科目数据覆盖 2027 招生计划；部分校未公布科目。"
                 f"引用为该校 2027 招生专业目录来源。")
        return {"rows": [], "charts": [], "citations": _subj_citations(rows),
                "answer": ans, "school": school, "checks": checks,
                "intent": "info", "subject_search": payload}

    # B/C. 全库反查：count-first 或分批列表
    ns, nm, nr = out.get("n_schools") or 0, out.get("n_majors") or 0, \
        out.get("n_rows") or 0
    if not list_all:
        sample: dict[str, list] = {}
        for r in (out.get("rows") or []):
            sample.setdefault(r["school"], []).append(r)
        head = sorted(sample.items(),
                      key=lambda kv: -len({r["major_code"] for r in kv[1]}))[:8]
        lines = [f"- {s}：{len({r['major_code'] for r in rs})} 个专业，"
                 f"如 {rs[0]['major_name']}（考{'、'.join(rs[0]['matched_subjects'] or
                                [x['name'] for x in rs[0]['subjects'][:1]])}）"
                 for s, rs in head]
        af = out.get("available_filters") or {}
        top_prov = "、".join(
            f"{x['province']}{x['n_schools']}校"
            for x in (af.get("provinces") or [])[:6])
        tiers = af.get("tiers") or {}
        nm_note = f"（科目名匹配：{'、'.join(names[:6])}）" if names else ""
        ans = (f"2027 招生计划中，初试科目考「{term}」的共 {ns} 所院校、"
               f"{nm} 个专业{nm_note}。样例：\n" + "\n".join(lines)
               + f"\n\n可收窄：省份（{top_prov}）、"
                 f"985（{tiers.get('985', 0)} 所）/211（{tiers.get('211', 0)} 所）、"
                 f"院校类型。说「只看江苏」「985」等即可；"
                 f"要全部列出可说「{_SUBJ_LISTALL_HINT}」（每批 20 所，分批给）。"
               if head else
               f"2027 招生计划中，初试科目考「{term}」的专业：0 个。"
               f"可换科目名（如「运筹」更宽）或指定学校再试。")
        return {"rows": [], "charts": [], "citations": _subj_citations(
                    [r for _s, rs in list(sample.items())[:1] for r in rs]),
                "answer": ans, "checks": checks,
                "intent": "info", "subject_search": payload}
    # 分批列表（by_school_page=True）：每校一行（专业去重 cap 8），
    # 方向/名额细节留给指定校追问——防单批 200+ 行爆炸。
    rows = out.get("rows") or []
    byschool: dict[str, list] = {}
    _order: list[str] = []
    for r in rows:
        if r["school"] not in byschool:
            byschool[r["school"]] = {"majors": [], "seen": set()}
            _order.append(r["school"])
        b = byschool[r["school"]]
        if r["major_code"] in b["seen"]:
            continue
        b["seen"].add(r["major_code"])
        if len(b["majors"]) >= 8:
            continue
        _sub = "、".join(r.get("matched_subjects") or
                         [s["name"] for s in r.get("subjects")[:1]])
        b["majors"].append(f"{r['major_name']}（{r['major_code']}，考{_sub}）")
    lines = []
    for s in _order:
        b = byschool[s]
        _more = (f"…另有 {len(b['seen']) - len(b['majors'])} 个专业"
                 if len(b["seen"]) > len(b["majors"]) else "")
        lines.append(f"- **{s}**：{'、'.join(b['majors'])}{_more}")
    batch_no = page + 1
    listed_total = (page * 20) + len(_order)
    tail = (f"\n\n已列 {listed_total}/{ns} 所。说「下一批」继续，"
            f"或加省份/院校类型收窄；指定某校可查专业明细与名额。" if out.get("next_page")
            else f"\n\n已列完全部 {ns} 所。指定某校可查专业明细与名额。")
    ans = (f"考「{term}」的学校（第 {batch_no} 批，"
           f"每批 ≤20 所）：\n" + "\n".join(lines) + tail)
    payload["page"] = page
    payload["n_schools"] = ns
    return {"rows": [], "charts": [], "citations": _subj_citations(rows, 60),
            "answer": ans, "checks": checks, "intent": "info", "subject_search": payload}


def _catalog_answer(state: AgentState, cat: dict, label: str | None):
    rows = cat.get("rows") or []
    if not rows:
        return None
    seen = set()
    uniq = []
    for r in rows:
        key = (r.get("major_code"), r.get("degree_type"), r.get("major_name"))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(r)
    if not uniq:
        return None
    school = uniq[0].get("school") or state.get("school") or ""
    # UI-FIX：把本轮列出的专业码随状态带回，供追问「这两个/这些专业」收窄面板；
    # 否则下一轮 codes=None → 全校全专业入图（江西财经 73 条系列实测）。
    listed_codes = sorted({r["major_code"] for r in uniq[:40]
                           if r.get("major_code")})
    degree_map = {"academic": "学术学位", "professional": "专业学位"}
    lines = []
    for r in uniq[:40]:
        code = r.get("major_code") or ""
        name = r.get("major_name") or code
        deg = degree_map.get(r.get("degree_type") or "", "")
        lines.append(f"- {name}（{code}{'，' + deg if deg else ''}）")
    more = f"\n- …另有 {len(uniq) - 40} 个未列出" if len(uniq) > 40 else ""
    kw = f"与「{label}」相关的" if label else ""
    answer = (f"{school} 的库内专业目录（v2，2021–2026）{kw}专业共 "
              f"{len(uniq)} 个：\n" + "\n".join(lines) + more
              + "\n\n说明：以上是专业目录，不含院线/复试线；分数线需指定年份查询，"
                "或以目标院校研究生院公告为准。")
    return {"rows": [], "citations": [], "charts": [], "answer": answer,
            "school": school, "major_codes": listed_codes,
            "checks": {"catalog": len(uniq), "catalog_keyword": label,
                       "deterministic": True}}


