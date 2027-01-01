# -*- coding: utf-8 -*-
"""B3（CEP-20261122-01）：web 兜底节点（_web_fallback：L2 官方索引 + L3 联网
检索装配）从 graph.py 文件级拆出——纯搬家零行为变更，lane C 获得独立可写面。

补丁面契约：测试 monkeypatch `kaoyan_agent.graph.web_search/web_images/
official_search` 等模块属性，所以本模块对 graph 命名空间的全部依赖经 `_g()`
**调用时取属性**（与 routers/read.py 同款），注册期不绑定。"""
from __future__ import annotations

import os


def _g():
    # 运行时导入，避免 graph.py ↔ graph_web.py 的循环导入
    from . import graph
    return graph


def _web_fallback(state: _g().AgentState, w) -> _g().AgentState:
    """库内未收录 → 联网检索兜底：_g().web_search 结果进 prompt，LLM 组织带真实
    链接的回答；_g().web_images 取配图（真实图片 URL，前端直出）。
    搜索失败 → 保留原「未收录」话术，绝不编造链接。"""
    q = state.get("question", "")
    from .tools.official_index import source_major_code
    # R36：先把槽位写进检索句（「那2027呢」不能拿这五个字去搜），再过相关性闸门。
    # R63b：意图词（「联网查一下」）不进检索句——稀释相关性且加剧闸门误丢。
    rq = _g().rewrite_data_query(_g()._clean_search_q(q), school=state.get("school"),
                            major_code=state.get("major_code"),
                            year=state.get("year"),
                            year_from=state.get("year_from"),
                            year_to=state.get("year_to"))
    _g()._step(w, "库内未收录，联网检索", rq)
    # SEARCH-PLAN Phase 2（L2）+ R2-B.1 真 CRAG 跨源置信门控：
    # 支持单校及 multi_schools 首校；若前置 domain9 已做过 L2+CRAG 判为 INCORRECT，避免重复查 official_search。
    _target_sch = state.get("school") or (
        (state.get("multi_schools") or [None])[0]
        if isinstance(state.get("multi_schools"), (list, tuple)) else None
    )
    _crag_on = _g().crag_gate_enabled()
    checks = state.get("checks") or {}
    _l2_already_failed = bool(checks.get("_l2_crag_failed") or checks.get("_force_external"))
    _crag_grade = "NONE"
    _ambiguous_orows: list[dict] = []
    _ambiguous_mode = "lexical"

    if (not _l2_already_failed and not _g()._web_intent_signal(q)
            and os.environ.get("KY_OFFICIAL_FTS", "0") in ("1", "true", "yes", "on")
            and _target_sch):
        offs = _g().official_search(_target_sch, q or rq, limit=4)
        orows = offs.get("rows") or []
        _dt = _g()._detect_domain_terms(q or rq)
        _dw = (_dt.split() if _dt
               else ("复试线", "分数线", "拟录取", "招生简章", "复试成绩",
                     "调剂", "大纲", "考试科目", "学费", "学制", "培养方案", "培养计划", "复录比"))
        orows = [r for r in orows
                 if (r.get("rerank_score") is not None)
                 or (r.get("vec_backend") == "qwen3_parent_i8")
                 or any(w in (str(r.get("text") or "") + " " + str(r.get("title") or ""))
                        for w in _dw)
                 or r.get("doc_type") in ("score_line", "retest_rule", "admitted_list", "admission_guide", "tuition_cost", "adjust")]
        if orows:
            if _crag_on:
                _crag_grade = _g().crag_grade_rows(
                    orows,
                    year=state.get("year"),
                    major_code=state.get("major_code"),
                    query=q or rq,
                )
            else:
                # 消费 rag_engine.grade_retrieval_relevance() 的低相关回退信号
                if offs.get("needs_fallback") and any(r.get("rerank_score") is not None for r in orows):
                    _crag_grade = "INCORRECT"
                else:
                    _crag_grade = str(offs.get("crag_grade") or "NOT_RUN")

            if _crag_grade in ("CORRECT", "NOT_RUN", "high", "medium"):
                _g()._step(w, "官方索引命中",
                           f"{len(orows)} 条（L2·{offs.get('mode', 'lexical')}）")
                from .evidence_packer import pack_evidence_text as _pack_ev
                cites = []
                l2_items = []
                _web_budget = 5200
                _used_web = 0
                for r in orows[:4]:
                    if _used_web >= _web_budget:
                        break
                    raw_s = _g()._web_safe(str(r.get("text") or ""))
                    ctx_s = _pack_ev(
                        raw_s,
                        is_table=bool(r.get("is_table")),
                        parent_expanded=bool(r.get("parent_expanded")),
                        reranked=(r.get("rerank_score") is not None),
                        query=q or rq,
                        remaining_budget=_web_budget - _used_web,
                        text_limit=1800,
                        table_limit=2400,
                    )
                    _used_web += len(ctx_s)
                    _rcg = r.get("crag_grade") or (_crag_grade if _crag_grade != "NOT_RUN" else None)
                    cites.append({
                        "url": _g()._web_safe(r["url"]),
                        "evidence_ref": _g()._web_safe(r["title"]),
                        "grade": "【网·原文】", "checked_at": None,
                        "year": r.get("year"),
                        "major_code": source_major_code(r),
                        "quote": ctx_s[:320],
                        "quote_verified": False,
                        "values": _g()._snippet_values(ctx_s),
                        **({"parent_text": raw_s[:2400]} if len(raw_s) > 320 else {}),
                        **({"matched_child": _g()._web_safe(str(r["matched_child"])[:220])} if r.get("matched_child") else {}),
                        **({"rerank_score": r["rerank_score"]} if r.get("rerank_score") is not None else {}),
                        **({"crag_grade": _rcg} if _rcg else {}),
                    })
                    l2_items.append({"title": r.get("title"), "url": r.get("url"), "snippet": ctx_s})
                fallback_ans = (
                    "未收录该院校/年份，暂无库内数据。已在官方来源索引中找到以下院校官网原文"
                    "（摘录可直接点击核对）：\n"
                    + _g().NL.join(f"- [{c['evidence_ref']}]({c['url']})：{c['quote']}"
                                   for c in cites[:4])
                )
                l2_data = _g()._web_data_block(l2_items)
                l2_meta: dict = {"channel": None}
                answer = _g()._compose_stream(
                    q, l2_data, cites, fallback=fallback_ans,
                    effort=os.environ.get("KAUYAN_WEB_EFFORT", "off"),
                    history=state.get("history"), w=w, meta=l2_meta,
                    system=_g()._WEB_SYSTEM, images=state.get("images"),
                    memory=state.get("memory"))
                if not answer:
                    answer = fallback_ans
                return {"rows": [], "charts": [],
                        "answer": answer,
                        "citations": cites,
                        "checks": {"official_index": len(orows),
                                   "official_mode": offs.get("mode", "lexical"),
                                   "crag_grade": _crag_grade,
                                   "web": "l2_hit",
                                   "channel": l2_meta.get("channel"),
                                   "deterministic": l2_meta.get("channel") is None}}
            if _crag_grade == "AMBIGUOUS":
                _ambiguous_orows = orows[:3]
                _ambiguous_mode = offs.get("mode", "lexical")
                _g()._step(w, "CRAG 灰区补查", "官方索引置信灰区，先并发 L3 官方域合池")
            else:
                _g()._step(w, "CRAG 置信过低", "L2 召回不相关，转交 L3 官网联网检索")
    sr = _g().web_search(rq, max_results=6)
    candidates = sr.get("results") or []
    if sr.get("error"):
        # R40（R39 F10）：检索后端故障 ≠ "检索成功但没找到"，文案与 checks 分开报。
        _g()._log.warning("web unavailable: %r", sr.get("error"))
        return {"rows": [], "answer": "未收录该院校/年份，暂无库内数据；联网检索当前"
                "不可用，请稍后重试或查目标院校研究生院官网。", "citations": [],
                "charts": [], "checks": {"web": "error"}}
    # R40（R39 F3）：兜底也走 strict——库内 0 行时首页/百科没有任何院线信息，
    # 保留它们只会让引用卡暗示"这条来源支持答案"，与正文"未覆盖"自相矛盾。
    results, dropped = _g().qualify_results(candidates, school=state.get("school"),
                                       major_code=state.get("major_code"),
                                       year=state.get("year"), query=q,
                                       strict=True)
    lenient = False
    if not results and state.get("web") == "on":
        # R63b：用户明确要求联网（web=on）时 strict 0 合格不应空手而归——降级为
        # 宽松过滤（垃圾域/乱码仍剔、锚点仍要求），答案里如实声明未过严格核验。
        results, dropped = _g().qualify_results(candidates, school=state.get("school"),
                                           major_code=state.get("major_code"),
                                           year=state.get("year"), query=q,
                                           strict=False)
        lenient = bool(results)
    if not results and not _ambiguous_orows:
        _g()._step(w, "联网无合格来源", f"候选 {len(candidates)} 条 · 丢弃 {dropped} 条")
        return {"rows": [], "answer": "未收录该院校/年份，暂无库内数据；网络检索没有"
                "找到与该问题相关的可靠来源（无关结果已过滤），建议查目标院校研究生院"
                "官网或研招网。", "citations": [], "charts": [],
                "checks": {"web": "no_qualified", "candidates": len(candidates),
                           "dropped": dropped,
                           **({"crag_grade": _crag_grade} if _crag_on and _crag_grade != "NONE" else {})}}
    # R51：原来 ThreadPoolExecutor(2) 只提交一个任务，零并行收益；直接调用。
    imgs = [] if sr.get("text_only") else (_g().web_images(rq, 2).get("images") or [])
    merged_blocks: list[dict] = [
        {"title": r.get("title"), "url": r.get("url"),
         "snippet": _g()._web_safe(str(r.get("text") or "")[:650])}
        for r in _ambiguous_orows
    ] + list(results)
    if w:
        for r in merged_blocks[:4]:
            w({"type": "step", "label": "来源",
               "detail": str(r.get("title") or "")[:50]})
    data = _g()._web_data_block(merged_blocks)
    meta: dict = {"channel": None}
    answer = _g()._compose_stream(
        q, data, [], fallback="",
        effort=os.environ.get("KAUYAN_WEB_EFFORT", "off"),
        history=state.get("history"), w=w, meta=meta, system=_g()._WEB_SYSTEM,
        images=state.get("images"), memory=state.get("memory"),
        episodic_tail=state.get("episodic_tail"))
    if not answer:
        answer = ("未收录该院校/年份，暂无库内数据。网络检索到以下来源供参考：\n"
                  + "\n".join(f"- [{r['title']}]({r['url']})" for r in merged_blocks[:5]))
    if lenient:
        answer += (_g().NL + _g().NL + "（以上来源未通过严格相关性核验，仅供参考，"
                   "以目标院校研究生院官方公告为准。）")
    citations = [
        {
            "url": _g()._web_safe(r["url"]),
            "evidence_ref": _g()._web_safe(r["title"]),
            "grade": "【网·原文】", "checked_at": None,
            "year": r.get("year"),
            "major_code": source_major_code(r),
            "quote": _g()._web_safe(str(r.get("text") or "")[:320]),
            "quote_verified": False,
            "values": _g()._snippet_values(str(r.get("text") or "")[:650]),
            **({"crag_grade": "AMBIGUOUS"} if _crag_on else {}),
        }
        for r in _ambiguous_orows
    ] + [
        {"url": r["url"], "evidence_ref": r["title"],
         "grade": "【网】", "checked_at": None,
         "year": state.get("year"),
         "major_code": state.get("major_code"),
         "quote": r.get("quote"),
         "quote_verified": bool(r.get("quote_verified")),
         "values": _g()._snippet_values(r.get("snippet"))}
        for r in results
    ]
    citations = _g().sync_web_citations(answer, citations)
    return {"rows": [], "answer": answer, "citations": citations,
            "charts": [], "web_images": imgs,
            "checks": {"web": "crag_merged" if _ambiguous_orows else True,
                       "web_results": len(results),
                       **({"official_index": len(_ambiguous_orows),
                           "official_mode": _ambiguous_mode,
                           "crag_grade": _crag_grade} if _ambiguous_orows else
                          ({"crag_grade": _crag_grade} if _crag_on and _crag_grade != "NONE" else {})),
                       "channel": meta["channel"],
                       "usage": meta.get("usage")}}
