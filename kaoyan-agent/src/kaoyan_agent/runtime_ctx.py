# -*- coding: utf-8 -*-
"""runtime_ctx: FastAPI 应用运行时上下文与 ask 结果收敛服务（从 api.py 拆分）。"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from . import ephemeral_state, limits, ops_metrics
from .completion import classify_completion


def _api():
    from . import api
    return api


@dataclass
class AppRuntime:
    app: object
    gate: object
    limiter: object
    graph: object
    check_q: Callable[[str], None]

    def finish_state(self, q: str, tid: str, final: dict, streamed: str, owner: str = "",
                      ephemeral: bool = False, images: list | None = None,
                      user_msg_id: int | None = None,
                      existing_image_ids: list[str] | None = None) -> dict:
        rejected = bool(final.get("rejected"))
        checks = final.get("checks") or {}
        card = checks.get("card") or {}
        answer = (f"已拒答：{final.get('reject_reason')}" if rejected
                  else final.get("answer", ""))
        # R40（R39 F4）：信息/判定类答案里的 URL 必须来自本次引用白名单——
        # R39 实测模型会按记忆补出检索结果里没有的官网链接（gszs/cs/yz.chsi）。
        if not rejected and final.get("intent") in ("info", "judgment"):
            cleaned, stripped = _api().sanitize_answer_links(
                answer, final.get("citations") or [])
            if stripped:
                answer = cleaned + ("\n\n（提示：答案中未出现在本次引用里的链接"
                                    "已移除，避免指向未核验页面。）")
        repaired = (not rejected and streamed and answer != streamed.strip())
        # R26：本轮拿不到的槽位（库外轮 school=None）保留上一轮值，避免
        # 「华科… → 问库外校 → 那2025呢」把上下文整个丢掉（对抗审核 medium）
        _prev_slots = _api()._thread_slots(tid)
        # FOCUS-RECOVERY：每一轮（含闲聊）都推进实体轮次——否则插几轮闲聊后，
        # 旧 recent_entities 的 turn 与“当前轮”差距始终为 0，作用域门禁失效。
        _turn_key = tid or owner or ""
        if ephemeral_state.cross_worker_enabled():
            _current_turn = ephemeral_state.entity_turns_inc(
                _api()._ephemeral_target(), _turn_key)
        else:
            with _api()._THREAD_LOCK:
                _turns = _api()._ENTITY_TURNS.setdefault(_turn_key, [0])
                _turns[0] += 1
                # CEP-20261121-02：随 _THREADS 同款封顶——轮换 d: 不让字典无界增长
                # （键量级小，但同为常驻泄漏面；当前键永不自淘汰）。
                if len(_api()._ENTITY_TURNS) > 200:
                    for old in list(_api()._ENTITY_TURNS)[:len(_api()._ENTITY_TURNS) - 200]:
                        if old != _turn_key:
                            _api()._ENTITY_TURNS.pop(old, None)
                _current_turn = _turns[0]
        slots = _api()._merge_slots(final, _prev_slots)

        # FOCUS-RECOVERY：保序「最近对比列表」——序数指代（第一个/第二个/它们）
        # 从这份有序 items 取子集，不再靠 set 语义猜顺序。topic/turn 做作用域门禁。
        # 只有数据/判断轮才能刷新实体与有效期；闲聊轮沿用旧快照，否则每轮闲聊
        # 都会给旧列表“续命”，T7（4 轮无关后）仍会复用。
        _data_turn = (not rejected and final.get("intent") in ("info", "judgment"))
        _ents = (final.get("recent_entities")
                 if _data_turn and isinstance(final.get("recent_entities"), dict)
                 else None)
        if _ents and not _ents.get("turn"):
            _ents = {**_ents, "turn": _current_turn}
        if _data_turn:
            try:
                from .query_parse import parse_topic as _pt
                _ent_schools = [str(x) for x in
                                (slots.get("focus_schools") or
                                 ([slots["school"]] if slots.get("school") else [])) if x]
                # 双校及以上才刷新保序列表；单校追问保留上一轮刚列出的两个学校，
                # 否则「北邮和西电 → 第一个学校呢」会把列表缩成北邮一个（R30/R31）。
                if len(_ent_schools) >= 2 and not _ents:
                    _ents = {"kind": "schools",
                             "items": [{"id": s, "alias": s, "ts": _current_turn}
                                       for s in _ent_schools[:8]],
                             "topic": _pt(q or ""), "turn": _current_turn}
                elif len(_ent_schools) == 1 and not _ents \
                        and not slots.get("major_codes"):
                    _prev_ents = _prev_slots.get("recent_entities") if isinstance(_prev_slots, dict) else None
                    _prev_items = (_prev_ents or {}).get("items") or []
                    if (
                        isinstance(_prev_ents, dict)
                        and _prev_ents.get("kind") == "schools"
                        and len(_prev_items) >= 2
                        and _ent_schools[0] in {str(it.get("id") or "") for it in _prev_items}
                    ):
                        _ents = {**_prev_ents, "turn": _current_turn}
                    else:
                        _ents = {"kind": "schools",
                                 "items": [{"id": s, "alias": s, "ts": _current_turn}
                                           for s in _ent_schools[:8]],
                                 "topic": _pt(q or ""), "turn": _current_turn}
                elif _ents is None and slots.get("major_codes"):
                    _ents = {"kind": "majors",
                             "items": [{"id": str(c), "alias": str(c), "ts": _current_turn}
                                       for c in slots["major_codes"][:8]],
                             "topic": _pt(q or ""), "turn": _current_turn}
            except Exception:
                pass
            if _ents is not None:
                _turn = None
                try:
                    _turn = int(_ents.get("turn") or 0)
                except (TypeError, ValueError):
                    _turn = None
                if _turn is not None:
                    _ents = {**_ents, "expires_turn": _turn + 2}
        else:
            _ents = _prev_slots.get("recent_entities")
        if isinstance(_ents, dict):
            slots["recent_entities"] = _ents
        # R22：拒答轮不覆盖上轮槽位
        # R34：只有数据/判断类、未拒答的轮次写「结论摘要」——闲聊不写，避免记忆被
        # 寒暄噪音占满（槽位事实由 _thread_save 内的规则提取按 slots 决定）
        summarize = (not rejected and not final.get("multi_schools")
                     and final.get("intent") in ("info", "judgment"))
        from .memory_service import _is_contradiction_intent
        _pref_turn = bool(_api()._MEM_PREF_RE.search(q) or _is_contradiction_intent(q))   # R-08 + MEM-P0-1：偏好/改口/画像轮必抽取
        charts = [] if rejected else (final.get("charts") or [])
        citations = [] if rejected else (final.get("citations") or [])
        # O2：question contract 的最终评分只进 checks（不改答案正文；flag 关不执行）
        try:
            from . import question_contract as _qc_api
            _ctr = final.get("question_contract")
            if _ctr and _qc_api.is_enabled():
                _sc = _qc_api.score_answer(_ctr, answer, citations)
                _slim = dict(checks.get("question_contract") or {})
                for _k in ("retrieval_query", "required", "constraints",
                           "must_answer"):
                    if _ctr.get(_k) is not None:
                        _slim[_k] = _ctr.get(_k)
                _slim["score"] = _sc
                checks["question_contract"] = _slim
        except Exception:
            _api()._log.warning("question_contract score failed", exc_info=True)
        web_images = [] if rejected else (final.get("web_images") or [])
        # R58E（T2-1）：ip: 兜底身份临时模式——不落库（进程内 _THREADS 仍可多轮），
        # 防同出口 NAT 访客互读/互删会话
        image_ids = ([] if ephemeral else
                     _api()._thread_save(tid, q, answer, slots, owner, images=images,
                                  summarize=summarize,
                                  rows=final.get("rows") or [],
                                  slots_fresh=(not rejected and
                                               final.get("intent") in ("info", "judgment")),
                                  meta={"charts": charts, "citations": citations,
                                        "web_images": web_images,
                                        "lane": final.get("lane")},
                                  user_msg_id=user_msg_id,
                                  existing_image_ids=existing_image_ids))
        # S3：数据轮末异步事实抽取 + 摘要 LLM 重写（有界池，不阻塞答案流）
        # F-08：g: 游客不自动提取或落库个人记忆（防公用设备隐私残留与内存挤压）
        if (summarize or _pref_turn) and not ephemeral and not str(owner).startswith("g:"):
            _api()._memory_extract_async(owner, tid, q, answer, slots,
                                  final.get("rows") or [])
        _completion = classify_completion(final)
        try:  # Phase B：未命中/缺口事件落盘（fail-open；miss_reason 冻结五值，互不混写）
            ops_metrics.record_unanswered(_api()._runtime_target(), q, rejected,
                                          checks, slots)
        except Exception:
            _api()._log.warning("record_unanswered failed", exc_info=True)
        try:  # S 级脱敏产品埋点（fail-open，零 PII）
            from . import telemetry as _tel
            _rt_p = _api()._runtime_target()
            _tel.record_activity(_rt_p, owner, kind="ask")
            _tel.bump_event(_rt_p, "ask_complete", owner=owner)
        except Exception:
            pass
        # PR-4：低引用覆盖率 / partial / failed 自动脱敏回流 ops_event 采样池（promote=False 防刷工单）
        # 分层口径（刻意区分）：UI 轻量提示宽（ChatPage.jsx <0.85），Bad Case 自动回流严（<0.70）。
        try:
            _cov = _completion.get("citation_coverage")
            _low_cov = (_cov is not None and float(_cov) < 0.7)
            if _completion.get("answer") in ("partial", "failed") or _low_cov:
                from . import ops_events as _oe
                _skind = (
                    "low_coverage" if _low_cov
                    else f"completion_{_completion.get('answer')}"
                )
                _oe.record_event(
                    None,
                    "quality_sample",
                    _skind,
                    route=f"{slots.get('school') or 'general'}/{slots.get('major_code') or ''}"[:200],
                    category="quality_sample",
                    promote=False,
                    payload={
                        "q_hash": ops_metrics.q_hash(q),
                        "completion_answer": _completion.get("answer"),
                        "completion_reason": _completion.get("reason") or "",
                        "gaps": ",".join(_completion.get("gaps") or []),
                        "citation_coverage": _cov,
                        "policy_warnings": len(checks.get("policy_warnings") or []),
                        "lane": final.get("lane") or "",
                    },
                )
        except Exception:
            pass
        _brief_card = _api()._build_brief_card(final)
        return {"thread_id": tid, "question": q, "answer": answer,
                "image_ids": image_ids,
                "rejected": rejected, "reject_reason": final.get("reject_reason"),
                "intent": final.get("intent"), "school": final.get("school"),
                "major_code": final.get("major_code"), "year": final.get("year"),
                "class": card.get("class"),
                "charts": charts,
                "citations": citations,
                "web_images": web_images,
                **({"brief_card": _brief_card} if _brief_card else {}),
                "usage": checks.get("usage"),
                "query_provenance": checks.get("query_provenance"),
                # MEM-LLM-20261122-01 S2：审核轨迹与 LLM 参与度（Q6 观测面；
                # 与 query_provenance 分列——一个是查询来源，一个是审核结果）
                "audit": checks.get("audit"),
                "llm_participation": checks.get("llm_participation"),
                "numeric_unmatched": ((checks.get("numeric_advisory") or {})
                                      .get("unmatched") or []),
                # O1：确定性校正标记（done.final_text 已含「已校正」说明）
                "numeric_corrected": bool(checks.get("numeric_corrected")),
                "db_error": checks.get("db_error"),
                # PLAN-SSINSPIRE-K-20261129 K1：completion 契约（complete|partial|failed
                # + reason 枚举 + state_line；与 miss_reason 并列双词汇，互不混写）
                "completion": _completion,
                "repaired": repaired,
                **({"question_contract": checks.get("question_contract")}
                   if checks.get("question_contract") else {})}

    def inherited_out(self, inh, payload) -> dict | None:
        """MEMORY-20261116-01：跨会话继承提示只在数据/判断类、未拒答轮下发。

        「继续/还是」也常出现在闲聊里——继承槽位会进 prev_slots（router 的 inherit
        闸门自会约束），但前端「已带入上次关注」提示不能在闲聊轮出现（噪音）。"""
        if inh and not payload.get("rejected") \
                and payload.get("intent") in ("info", "judgment"):
            return inh
        return None

    def suggest_for(self, q: str, final: dict, tid: str | None, owner: str) -> list[dict]:
        """W5f：四路候选的取数适配（槽位/历史/订阅 feed/热点缺口）——只读、
        fail-open（任一源失败不影响答案）。
        C3b：LLM 润色接线（默认关）——KY_SUGGEST_POLISH=0 时零额外开销：
        不 import llm、不取通道、不构造 callable，直接规则直出；flag 开且
        deep lane 才构造润色 callable（复用 graph 同款 get_llm() 进程级单例；
        通道异常/解析失败/契约不符由 suggest.polish 的预算与契约回退兜底，
        不影响规则结果）。lane 取 graph 最终 state（缺失 → None 即不润色）。"""
        from . import suggest as _sug
        if not _sug.enabled():
            return []
        slots = {k: final.get(k) for k in ("school", "major_code", "year")
                 if final.get(k) is not None}
        # 识别已展示图表覆盖的维度（如 forecast_band 已含 history 折线则不再推「近三年变化」）
        covered_intents: set[str] = set()
        catalog_hints: dict = {}
        qc = final.get("question_contract") or {}
        req = qc.get("required")
        req_dims = req.get("dimensions") if isinstance(req, dict) else req
        _dim_map = {
            "retest": "retest", "retest_policy": "retest",
            "tuition": "tuition", "subject_change": "subject_change",
            "plan": "plan", "compare": "compare",
            "admitted_avg": "admitted", "admitted": "admitted", "admission": "admitted",
        }
        for rk in (req_dims or []):
            mapped = _dim_map.get(str(rk))
            if mapped:
                covered_intents.add(mapped)
        for ch in (final.get("charts") or []):
            if not isinstance(ch, dict):
                continue
            ctype = ch.get("type")
            if ctype == "forecast_band":
                covered_intents.add("forecast")
                covered_intents.add("score_line")
                if len(ch.get("history") or []) >= 2:
                    covered_intents.add("trend")
                tgt = ch.get("target") or {}
                if isinstance(tgt.get("q50"), (int, float)):
                    catalog_hints["forecast_q50"] = float(tgt["q50"])
                pl_prev = tgt.get("plan_count_latest")
                pl_next = tgt.get("plan_count_next")
                if (
                    isinstance(pl_prev, (int, float))
                    and isinstance(pl_next, (int, float))
                    and pl_prev >= 20
                ):
                    ratio = (pl_next + 1.0) / (pl_prev + 1.0)
                    if ratio <= 0.30 or ratio >= 3.0:
                        catalog_hints["plan_caliber_suspect"] = True
                for drv in (tgt.get("shock_drivers") or []):
                    if "口径" in str(drv):
                        catalog_hints["plan_caliber_suspect"] = True
            elif ctype in ("line", "bar") and len(ch.get("series") or ch.get("years") or []) >= 2:
                covered_intents.add("trend")
        # 轻量库证可答性 & 同层次对标校探测（只读、fail-open、<2ms）
        _sch = str(slots.get("school") or "").strip()
        _mc = str(slots.get("major_code") or "").strip()
        # 库内最新招生年（S0-c + NEW-5：复用 years.cached_from_catalog 文件指纹缓存，避免每请求开库）。
        from . import years as _years
        try:
            from . import config as _cfg
            _cat_p = _cfg.catalog_db_path()
            if _cat_p.is_file():
                catalog_hints["hist_latest_year"] = _years.cached_from_catalog(_cat_p).hist_hi
        except Exception:
            pass
        catalog_hints.setdefault("hist_latest_year", _years.HIST_LATEST_FALLBACK)
        if _sch and _mc:
            try:
                from . import config as _cfg
                _cat_p = _cfg.catalog_db_path()
                if _cat_p.is_file():
                    _ccon = sqlite3.connect(f"file:{_cat_p.as_posix()}?mode=ro", uri=True)
                    try:
                        _row_s = _ccon.execute(
                            "SELECT university_id, COALESCE(is_985,0), COALESCE(is_211,0)"
                            " FROM dim_school WHERE name = ? LIMIT 1",
                            (_sch,),
                        ).fetchone()
                        if _row_s:
                            _uid, _is985, _is211 = int(_row_s[0]), int(_row_s[1]), int(_row_s[2])
                            _r_diff = _ccon.execute(
                                "SELECT 1 FROM mv_admission_difficulty"
                                " WHERE university_name=? AND major_code=? LIMIT 1",
                                (_sch, _mc),
                            ).fetchone()
                            catalog_hints["has_retest_diff"] = bool(_r_diff)
                            _r_tui = _ccon.execute(
                                "SELECT 1 FROM fact_tuition"
                                " WHERE university_id=? AND (major_code=? OR major_code IS NULL OR major_code='') LIMIT 1",
                                (_uid, _mc),
                            ).fetchone()
                            catalog_hints["has_tuition"] = bool(_r_tui)
                            _r_chg = _ccon.execute(
                                "SELECT to_year, change_type FROM fact_subject_change"
                                " WHERE university_id=? AND major_code=?"
                                " ORDER BY to_year DESC LIMIT 1",
                                (_uid, _mc),
                            ).fetchone()
                            if _r_chg:
                                catalog_hints["has_subj_change"] = True
                                catalog_hints["subj_change_note"] = f"{_r_chg[0]}{_r_chg[1] or '科目调整'}"
                            else:
                                catalog_hints["has_subj_change"] = False
                            if _is985 == 1:
                                _tier_cond = "s.is_985 = 1"
                            elif _is211 == 1:
                                _tier_cond = "s.is_211 = 1 AND s.is_985 != 1"
                            else:
                                _tier_cond = "s.is_211 != 1 AND s.is_985 != 1"
                            _peers = [
                                r[0] for r in _ccon.execute(
                                    f"SELECT DISTINCT s.name FROM fact_score_line f"
                                    f" JOIN dim_school s ON s.university_id = f.university_id"
                                    f" WHERE f.major_code = ? AND f.university_id != ? AND {_tier_cond}"
                                    f" ORDER BY f.year DESC, s.university_id ASC LIMIT 3",
                                    (_mc, _uid),
                                ).fetchall()
                            ]
                            if _peers:
                                catalog_hints["peer_schools"] = _peers
                    finally:
                        _ccon.close()
            except Exception:
                pass
        # 历史问题（本线程最近若干 user 消息）
        history: list[str] = []
        if tid:
            with _api()._db() as con:
                history = [r[0] for r in con.execute(
                    "SELECT content FROM thread_messages WHERE thread_id=? AND role='user'"
                    " ORDER BY id DESC LIMIT 6", (tid,)).fetchall()]
        # 订阅命中的 feed（过滤 data_fix 运维通知）+ 热点缺口
        feeds: list[dict] = []
        hot: list[dict] = []
        if not _api()._no_device(owner):
            with _api()._db() as con:
                try:
                    from . import feed as _feed
                    cur = con.execute(
                        "SELECT id,kind,school,major_code,year,topic,title,body,"
                        " release_name,created_at FROM feed_items"
                        " WHERE kind != 'data_fix'"
                        " ORDER BY created_at DESC LIMIT 200")
                    all_feeds = _api()._rows_as_dicts(cur, cur.fetchall())
                    cur = con.execute(
                        "SELECT school,major_code,year,topic FROM subscriptions"
                        " WHERE owner=?", (owner,))
                    subs = _api()._rows_as_dicts(cur, cur.fetchall())
                    matched = _feed.match_feed(all_feeds, subs, limit=5)
                    feeds = [{"kind": f.get("kind"), "topic": f.get("topic"),
                              "title": f.get("title"), "school": f.get("school"),
                              "major_code": f.get("major_code"), "year": f.get("year")}
                             for f in matched]
                    # S2（安全审计）：30 天窗口 + 至少 2 个不同 q_hash
                    if not _sch:
                        from datetime import timedelta as _td
                        _hot_since = (datetime.now(timezone.utc) + _td(hours=8)
                                      - _td(days=30)).strftime("%Y-%m-%d")
                        hot = [dict(zip(["q_head"], r)) for r in con.execute(
                            "SELECT q_head FROM unanswered_events"
                            " WHERE q_head IS NOT NULL AND q_head!='' AND day>=?"
                            " GROUP BY q_head HAVING COUNT(DISTINCT q_hash)>=2"
                            " ORDER BY COUNT(*) DESC LIMIT 5", (_hot_since,)).fetchall()]
                except sqlite3.OperationalError:
                    pass                     # 表缺失/旧库 → 该路跳过
        # C3b：润色通道接线。先判 flag（默认 0 → 原路径零额外开销），且仅
        # deep lane 才构造 callable；通道在 polish 预算线程内才真正获取。
        lane = final.get("lane")
        llm_polish = None
        if _sug.polish_enabled() and (lane or "").strip().lower() == "deep":
            def _polish_call(texts: list[str]):
                from . import llm as _llmmod
                # 约定：输入候选文本 JSON 数组，模型只回同长度字符串的 JSON
                # 数组；markdown 围栏在此剥离，其余解析失败交 polish 契约回退。
                raw = _llmmod.collect_text(
                    _llmmod.get_llm(),
                    [{"role": "system",
                      "content": ("你是考研问答的追问润色器。对输入 JSON 数组中的每个"
                                  "追问做轻度改写：更自然、更具体，保持原意，不新增"
                                  "事实。只输出一个 JSON 字符串数组：顺序与输入一致、"
                                  "长度相同，不要输出任何其它内容。")},
                     {"role": "user",
                      "content": json.dumps(list(texts), ensure_ascii=False)}],
                    effort="off")
                s = (raw or "").strip()
                if s.startswith("```"):
                    s = s.strip("`")
                    if s[:4].lower() == "json":
                        s = s[4:]
                return json.loads(s)
            llm_polish = _polish_call
        return _sug.suggest(q, slots=slots, history=history,
                            feed_items=feeds, unanswered=hot,
                            covered_intents=covered_intents,
                            catalog_hints=catalog_hints,
                            limit=4,
                            lane=lane, llm_polish=llm_polish)

    def ask_payload(self, q: str, thread_id: str | None, extra: dict | None = None,
                     owner: str = "", authed: str | None = None,
                     rid: str | None = None) -> dict:
        import time as _t
        t0 = _t.monotonic()
        ephemeral = _api()._no_device(owner)
        if ephemeral:
            thread_id = None               # R58E（T2-1）：ip: 身份不认领会话
        if thread_id:
            _api()._require_owner(thread_id, owner, authed)   # R22：别人的 thread 一律 404
        tid, ctx = _api()._thread_state(thread_id, owner, q, ephemeral=ephemeral)
        inh = ctx.pop("inherited", None)   # 非 AgentState 通道，invoke 前必须摘掉
        try:
            # C1b：owner/thread_id 进图通道——_write_recommend_asset 落真实
            # 归属（此前 schema 外键被 LangGraph 静默丢弃 → 资产 NULL 归属
            # 读端 404）。幂等指纹 _idem_fp(q, thread_id, extra) 不含初始
            # state，此处注入不影响指纹与重放。
            final = self.graph.invoke({"question": q, "original_user_question": q,
                                  **(extra or {}), **ctx,
                                  "owner": owner, "thread_id": tid})
        except Exception as e:                       # R23：与 SSE 路径同样降级
            _api()._log.exception("ask failed rid=%s: %r", rid, e)
            final = {"rejected": True, "reject_reason": "生成失败，请稍后重试",
                     "charts": [], "citations": [], "intent": None}
        out = self.finish_state(q, tid, final, streamed="", owner=owner,
                            ephemeral=ephemeral,
                            images=(extra or {}).get("images"))
        _u = out.get("usage") or {}
        if isinstance(_u, dict):           # CEP-20261121-01：token 记账（fail-open）
            limits.bump_tokens(owner, _u.get("prompt_tokens"),
                               _u.get("completion_tokens"), _api()._runtime_target())
        out["request_id"] = rid
        inh_out = self.inherited_out(inh, out)
        if inh_out:
            out["inherited"] = inh_out
        out["elapsed_s"] = round(_t.monotonic() - t0, 1)   # R34：服务端真实耗时
        _trace = ops_metrics.build_trace_summary(final, _t.monotonic() - t0)
        ops_metrics.log_trace(rid, _trace)
        if ops_metrics.trace_enabled():
            out["trace"] = _trace
        try:  # Phase B：ask 日汇总（fail-open；SSE 延迟口径 B2 补）
            _outcome = ("rejected" if out.get("rejected")
                        else "error" if out.get("db_error")
                        else "ok" if out.get("intent") in ("info", "judgment")
                        else "no_data")
            ops_metrics.bump_ask_daily(
                _api()._runtime_target(), _outcome,
                float(out.get("elapsed_s") or 0.0),
                lane=(_api().decide_lane(q, (extra or {}).get("lane"))
                      if _api()._fast_lane_enabled() else None))
        except Exception:
            _api()._log.warning("bump_ask_daily failed", exc_info=True)
        # W5f：对话后推荐追问（规则先行、fail-open；flag 关则不下发）
        try:
            out["suggestions"] = self.suggest_for(q, final, tid, owner)
        except Exception:
            _api()._log.warning("suggest failed", exc_info=True)
            out["suggestions"] = []
        return out

