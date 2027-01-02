# -*- coding: utf-8 -*-
"""routers/ask: /api/ask、/api/ask/{id}/cancel 与 /api/ask/continue 核心问答流路由。"""
from __future__ import annotations

import hashlib
import os
import threading
import uuid

from fastapi import File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from .. import attachments, limits, ops_metrics
from ..llm import StreamCancelled, set_stream_cancel
from ._common import _api


from .ask_helpers import account_usage, clean_verifier_checks, reverify_final  # noqa: F401
from .ask_continue import register_ask_continue_route


def register_ask_routes(rt) -> None:
    @rt.app.post("/api/ask")
    @rt.limiter.limit(os.environ.get("KAUYAN_RATE_LIMIT", "60/minute"))
    def ask(request: Request, q: str = Form(default=""),
            thread_id: str | None = Form(default=None),
            effort: str | None = Form(default=None),
            web: str | None = Form(default=None),
            lane: str | None = Form(default=None),
            image: UploadFile | None = File(default=None),
            accept: str | None = Header(default=None, alias="Accept")):
        owner = _api()._owner(request)
        from .. import otel_lite as _otel
        _tp_tid, _tp_parent, _tp_flags = _otel.new_trace_context(request.headers.get("traceparent"))
        trace_id = _api()._request_id(request)
        rid = trace_id
        _tp_sid = hashlib.sha256(rid.encode("utf-8")).hexdigest()[:16]
        # 续传优先：带 Last-Event-ID 的请求不再读图/校验 q，也不再消耗限流，
        # 且不受预算熔断阻断（已扣费/在飞流必须允许断线重连）。
        lei = (request.headers.get("last-event-id") or "").strip()
        resume_rid, resume_seq = _api()._parse_last_event_id(lei)
        if lei and not resume_rid:
            return JSONResponse({"detail": "续传标识无效"},
                                status_code=410, headers={"X-Request-ID": rid})
        if resume_rid:
            job = _api()._job_get(resume_rid)
            if job is None:
                return JSONResponse({"detail": "续传上下文已过期，请重新提问"},
                                    status_code=410, headers={"X-Request-ID": rid})
            if job.owner != owner:
                raise HTTPException(status_code=404, detail="会话不存在")
            return StreamingResponse(
                job.iter_frames(resume_seq), media_type="text/event-stream",
                headers={"X-Request-ID": rid, "Cache-Control": "no-cache",
                         "X-Accel-Buffering": "no"})
        # R33：图片与文字二选一即可——只发图（q 为空）时用默认问题，由模型先描述再答；
        # 无图且 q 空仍是 400（护栏不放宽）。
        raw = image.file.read(attachments.MAX_BYTES + 1) if image is not None else b""
        images: list[str] = []
        if raw:
            try:
                _mime, data_url = attachments.validate_image(raw, image.content_type)
            except attachments.AttachmentError as e:
                raise HTTPException(status_code=400, detail=str(e))
            images = [data_url]
        q = (q or "").strip()
        if not images:
            rt.check_q(q)          # 无图：原护栏一字不改（空/超长同样 400）
        elif len(q) > _api()._MAX_Q:
            raise HTTPException(status_code=400,
                                detail=f"问题过长（上限 {_api()._MAX_Q} 字）")
        q = q or _api()._DEFAULT_IMAGE_Q
        ephemeral = _api()._no_device(owner)          # R58E（T2-1）：ip: 身份临时模式
        if ephemeral:
            thread_id = None                   # 不认领/不续接既有会话
        _idem_raw = (request.headers.get("idempotency-key") or "").strip()
        idem_key = (hashlib.sha256(_idem_raw.encode("utf-8")).hexdigest()
                    if _idem_raw else "")          # 哈希，避免截断碰撞
        want_json = bool(accept and "application/json" in accept
                         and "text/event-stream" not in accept)
        # 幂等重放先于预算熔断，已扣费/完成请求不因熔断返回 429。
        eff = (effort or "").strip().lower()
        # R40：'none'/'off' 是 UI 档位名，不是上游枚举值（OpenAI 标准枚举为
        # minimal/low/medium/high）——归一后走缺省 low，不把越界值发给上游。
        # R41a（红队实测 effort=banana 原样透传）：非白名单值一律落 low。
        if eff in ("", "none", "off"):
            eff = None
        elif eff in ("mid", "med"):
            eff = "medium"
        elif eff not in ("minimal", "low", "medium", "high", "max"):
            eff = "low"
        # W5b：UI lane 偏好归一（仅接受 fast/deep）；分轨配额在闸门前按
        # 同一 decide_lane 定轨（graph 内 lane_gate 复判一致）。
        lane_ui = lane if lane in ("fast", "deep") else None
        eff_lane = (_api().decide_lane(q, lane_ui)
                    if _api()._fast_lane_enabled() else None)   # P1-1：flag-off 回退旧闸门语义
        extra = {"effort": eff, "web": web or "auto", "images": images}
        if lane_ui:
            extra["lane"] = lane_ui
        fp = _api()._idem_fp(q, thread_id, extra)
        # PERF-CONC-20261124-01：请求级延后开关——fp 算完再加，避免把传输方式
        # 混进幂等指纹。**仅 SSE 路径注入**：JSON 路径（graph.invoke）没有
        # produce/_finalize 消费 audit_pending，若带此 flag 审核会静默丢失
        # （deploy smoke / golden / external_eval 全走 JSON 路径）。
        if not want_json and _api()._audit_deferred():
            extra["_audit_defer"] = True
        # 幂等重放 / SSE 同 key 挂载：都不重新生成、不消耗限流。
        if want_json and idem_key:
            cached, match = _api()._idem_get(owner, idem_key, fp)
            if cached is not None:
                if not match:
                    return JSONResponse(
                        {"detail": "Idempotency-Key 已用于其他请求"},
                        status_code=409, headers={"X-Request-ID": rid})
                return JSONResponse(cached, headers={
                    "X-Request-ID": rid, "X-Idempotent-Replay": "1"})
        if not want_json and idem_key:
            existing, match = _api()._job_by_key(owner, idem_key, fp)
            if existing is not None:
                if not match:
                    return JSONResponse(
                        {"detail": "Idempotency-Key 已用于其他请求"},
                        status_code=409, headers={"X-Request-ID": rid})
                return StreamingResponse(
                    existing.iter_frames(0), media_type="text/event-stream",
                    headers={"X-Request-ID": rid, "Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})
        _lim_kwargs = {"ip": _api()._client_ip(request),
                       "ephemeral_path": _api()._ephemeral_target()}
        # Global budget circuit breaker runs AFTER idempotency replay so cached/in-flight requests stay accessible.
        from .. import slo_guard as _slo
        _u_row = (_api()._auth_user(owner) or {}) if owner.startswith("u:") else {}
        _u_role, _vip_exp = str(_u_row.get("role") or "").lower(), str(_u_row.get("vip_expires_at") or "").strip()
        _is_active_vip = _u_role in ("vip", "admin", "super_admin")
        if _u_role == "vip" and _vip_exp:
            from datetime import datetime as _dt, timezone as _tz
            try:
                _e = _dt.fromisoformat(_vip_exp.replace("Z", "+00:00"))
                _is_active_vip = (_e if _e.tzinfo else _e.replace(tzinfo=_tz.utc)) >= _dt.now(_tz.utc)
            except ValueError: _is_active_vip = False
        if _slo.COST_GUARD.should_shed_guest() and not _is_active_vip:
            _api()._metrics_bump("limited")
            _msg = "今日普通用户 AI 生成高峰预算已满，您仍可无限使用结构化查分/榜单，或升级 VIP 享受专属通道。" if owner.startswith("u:") else "今日 AI 生成预算已达上限，请先使用免 Token 的结构化查分/榜单功能，或登录/开通 VIP 后继续。"
            return JSONResponse({"detail": _msg}, status_code=429, headers={"Retry-After": "300", "X-Request-ID": rid, "X-Budget-Shed": "1", "X-Fallback-Mode": "structured_only", "X-Upgrade-Required": "1"})
        _guest_iat = getattr(request.state, "guest_iat", None)
        if _guest_iat is not None:
            # Only guest owners carry a captcha freshness stamp; keep the
            # legacy call shape for d:/u: so existing stubs stay compatible.
            _lim_kwargs["guest_iat"] = _guest_iat
        lim = limits.check_and_consume(owner, _api()._runtime_target(), **_lim_kwargs)
        if not lim.allowed:
            _api()._metrics_bump("limited")
            h = {"Retry-After": str(max(1, lim.retry_after)),
                 "X-RateLimit-Scope": lim.scope or "limit"}
            if lim.scope == "ip_soft":
                # IP soft cap asks for a fresh ALTCHA, not an account upgrade.
                # Keep the two signals distinct so the UI can reopen the guest
                # captcha instead of offering a dead-end login prompt.
                h["X-Reverify-Required"] = "1"
            elif not owner.startswith("u:"):
                h["X-Upgrade-Required"] = "1"
            h.update(limits.headers(lim))
            raise HTTPException(status_code=429, detail=lim.reason, headers=h)
        # P2-c ordering: an in-flight SSE job with the same idempotency key must
        # return 409 before the concurrency gate, otherwise a guest's
        # one-in-flight cap turns the intended duplicate conflict into 429.
        # Quota is consumed then refunded so the S0-3 accounting invariant
        # (consume/refund each once) still holds.
        if want_json and idem_key:
            existing, match = _api()._job_by_key(owner, idem_key, fp)
            if existing is not None and not existing.done:
                limits.refund(owner, _api()._runtime_target(), ip=_api()._client_ip(request),
                              ephemeral_path=_api()._ephemeral_target())
                if not match:
                    return JSONResponse(
                        {"detail": "Idempotency-Key 已用于其他请求"},
                        status_code=409, headers={"X-Request-ID": rid})
                return JSONResponse(
                    {"detail": "同一 Idempotency-Key 的请求正在处理中"},
                    status_code=409,
                    headers={"Retry-After": "2", "X-Request-ID": rid})
        if want_json:
            # CEP-20261121-01：JSON 路径同受背压闸门（满载先 429 后排队）。
            # CEP-20261121-02：闸门 429/408 回滚本次限流记账（配额不燃烧）。
            try:
                rt.gate.acquire(None, rid, lane=eff_lane, owner=owner)
            except HTTPException:
                limits.refund(owner, _api()._runtime_target(), ip=_api()._client_ip(request),
                              ephemeral_path=_api()._ephemeral_target())
                raise
            rt.gate.taken()
            if idem_key and not _api()._idem_begin(owner, idem_key):
                rt.gate.leave(eff_lane, owner=owner, rid=rid)
                # S0-3（S-07）：409 幂等冲突不扣配额（抖动重试不得额外计费）
                limits.refund(owner, _api()._runtime_target(),
                              ip=_api()._client_ip(request),
                              ephemeral_path=_api()._ephemeral_target())
                return JSONResponse(
                    {"detail": "同一 Idempotency-Key 的请求正在处理中"},
                    status_code=409,
                    headers={"Retry-After": "2", "X-Request-ID": rid})
            # CEP-20261121-02 P2-c：SSE 在飞 job 同 key 已登记（未完成）→ JSON
            # 忙，跨路径不再双生成（此前只有完成缓存 _idem_get 挡重放）。
            if idem_key:
                existing, match = _api()._job_by_key(owner, idem_key, fp)
                if existing is not None and not existing.done:
                    rt.gate.leave(eff_lane, owner=owner, rid=rid)
                    # S0-3（S-07）：跨路径在飞冲突同样回滚配额
                    limits.refund(owner, _api()._runtime_target(),
                                  ip=_api()._client_ip(request),
                                  ephemeral_path=_api()._ephemeral_target())
                    # 本请求已在上方 _idem_begin 拿到忙位；409 退出必须归还
                    _api()._idem_end(owner, idem_key, None)
                    if not match:
                        return JSONResponse(
                            {"detail": "Idempotency-Key 已用于其他请求"},
                            status_code=409, headers={"X-Request-ID": rid})
                    return JSONResponse(
                        {"detail": "同一 Idempotency-Key 的请求正在处理中"},
                        status_code=409,
                        headers={"Retry-After": "2", "X-Request-ID": rid})
            try:
                payload = rt.ask_payload(q, thread_id, extra, owner,
                                       _api()._authed(request), rid=rid)
            except BaseException:
                _api()._metrics_bump("error")
                rt.gate.leave(eff_lane, owner=owner, rid=rid)
                _api()._idem_end(owner, idem_key, None)
                raise
            _api()._metrics_bump("rejected" if payload.get("rejected") else "ok")
            _api()._idem_end(owner, idem_key, payload, fp)
            rt.gate.leave(eff_lane, owner=owner, rid=rid)
            return JSONResponse(payload, headers={**limits.headers(lim),
                                                  "X-Request-ID": rid})
        if thread_id:
            _api()._require_owner(thread_id, owner, _api()._authed(request))  # R22/R25
        tid, ctx = _api()._thread_state(thread_id, owner, q, ephemeral=ephemeral)
        inh = ctx.pop("inherited", None)   # 非 AgentState 通道，stream 前必须摘掉

        # SSE job 标识由服务端生成；客户端 X-Request-ID 仅保留为 trace_id。
        rid = uuid.uuid4().hex[:16]
        job = _api()._new_stream_job(rid, owner)
        # CEP-20261121-01：SSE 路径背压——满载先在 job 上发 queue 事件再等位；
        # 连接尚未建立，排队帧会在客户端接入时按 seq 重放。名额由生产线程
        # 结束时释放（_run finally），保证并发上限真的约束图执行。
        # CEP-20261121-02 P2-c：SSE 也占幂等忙位（跨路径互斥）；闸门/注册
        # 失败时在 except 里释放忙位与名额。
        if idem_key and not _api()._idem_begin(owner, idem_key):
            # S0-3（S-07）：SSE 忙位冲突 409 不扣配额
            limits.refund(owner, _api()._runtime_target(), ip=_api()._client_ip(request),
                          ephemeral_path=_api()._ephemeral_target())
            return JSONResponse(
                {"detail": "同一 Idempotency-Key 的请求正在处理中"},
                status_code=409,
                headers={"Retry-After": "2", "X-Request-ID": rid})
        try:
            try:
                rt.gate.acquire(job, rid, lane=eff_lane, owner=owner)
            except HTTPException:
                limits.refund(owner, _api()._runtime_target(), ip=_api()._client_ip(request),
                              ephemeral_path=_api()._ephemeral_target())
                raise
            rt.gate.taken()
            try:
                _api()._job_register(job, owner, idem_key, fp)
            except BaseException:
                rt.gate.leave(eff_lane, owner=owner, rid=rid)               # F1：注册失败即释放名额
                raise
        except BaseException:
            _api()._idem_end(owner, idem_key, None)   # 忙位随失败释放
            raise

        # B11：开问即落库 threads + user 消息（仅非临时身份），切换/刷新零丢失、零 404
        user_msg_id: int | None = None
        pre_image_ids: list[str] = []
        if not ephemeral:
            user_msg_id, pre_image_ids = _api()._thread_ensure_user(
                tid, q, owner, images=images)
            _api()._job_set_thread(job, tid)

        # PERF-CONC-20261124-01：ask 的收尾可能发生在两个线程——
        #   ① ask 线程原地收尾（无待审 / 开关关闭）；② 审核池线程收尾。
        # 故答案状态与名额归属放在 produce 外层共享：
        #   held[0]=True 表示并发名额仍由本请求持有（_run 的 finally 负责释放）；
        #   交接给审核池时置 False 并当场 leave，避免 BoundedSemaphore 多释放。
        held = [True]
        idem_done = [False]      # 幂等忙位恰好释放一次（正常收尾/异常兜底共用）
        st: dict = {"final": {}, "streamed": [], "notices": [], "t0": 0.0}

        def _release_idem():
            # PERF-CONC-20261124-01：延后审核期间**不能**释放忙位——否则
            # 同一 Idempotency-Key 的第二个请求会在审核未完成时被接受。
            # 正常路径由 _finalize 在 job.finish() 后调用；异常路径由 _run 兜底。
            if idem_key and not idem_done[0]:
                idem_done[0] = True
                _api()._idem_end(owner, idem_key, None)

        def _clean_verifier_checks(checks: dict | None) -> dict:
            return clean_verifier_checks(checks)

        def _reverify(final_state: dict) -> dict:
            return reverify_final(final_state, rid, _api()._log)

        def _prompt_estimate(prompt_extra: str = "") -> int:
            parts = [str(q or "")]
            for key in ("history", "memory"):
                for item in (ctx.get(key) or [])[:40]:
                    parts.append(str(item))
            parts.append(str(extra or ""))
            # C8：compose 节点的检索数据占 prompt 大头，取消时也必须计入。
            parts.append(str(prompt_extra or ""))
            return max(1, min(20000, sum(len(x) for x in parts)))

        def _account_usage(usage, text: str, stage: str = "compose",
                           prompt_extra: str = "") -> None:
            account_usage(
                owner, usage, text,
                runtime_target=_api()._runtime_target(),
                prompt_est=_prompt_estimate(prompt_extra),
                stage=stage,
            )

        def produce():
            import time as _t
            final, streamed, notices = st["final"], st["streamed"], st["notices"]
            st["t0"] = _t.monotonic()     # R34：服务端真实耗时（不含网络往返）
            t0 = st["t0"]
            job.emit("meta", {"thread_id": tid, "request_id": rid})
            # 思考事件批量发送，120ms 或 400 字即 flush。
            pending: list[str] = []
            last = [0.0]

            def _flush(force: bool = False):
                """Batch interim thinking events without publishing the answer draft."""
                now = _t.monotonic()
                if not pending or (not force and now - last[0] < 0.12
                                   and sum(len(x) for x in pending) < 400):
                    return []
                text = "".join(pending)
                pending.clear()
                last[0] = now
                return [("thinking", {"type": "thinking", "text": text})]

            stream_aborted = False
            try:
                for mode, chunk in rt.graph.stream(
                        {"question": q, "original_user_question": q,
                         **extra, **ctx,
                         "owner": owner, "thread_id": tid},  # C1b：同 JSON 路径
                        stream_mode=["custom", "updates"]):
                    if job.should_stop():
                        stream_aborted = True
                        break
                    if mode == "custom" and isinstance(chunk, dict):
                        t = chunk.get("type")
                        if t == "token":
                            streamed.append(chunk.get("text", ""))
                        elif t == "thinking":
                            pending.append(chunk.get("text", ""))
                            for kind, data in _flush():
                                job.emit(kind, data)
                        elif t in ("step", "notice"):
                            for kind, data in _flush(force=True):
                                job.emit(kind, data)
                            if t == "notice":
                                notices.append(chunk.get("text", ""))
                            job.emit(t, chunk)
                    elif mode == "updates" and isinstance(chunk, dict):
                        for delta in chunk.values():
                            if isinstance(delta, dict):
                                final.update(delta)
            except StreamCancelled:
                stream_aborted = True
            except Exception as e:              # 全通道失败等：保底拒绝话术
                _api()._log.exception("ask failed rid=%s: %r", rid, e)
                # 原地清空再填（final 是 st["final"] 的共享对象，不能重新绑定）
                final.clear()
                final.update({"rejected": True,
                              "reject_reason": "生成失败，请稍后重试",
                              "charts": [], "citations": []})
            for kind, data in _flush(force=True):
                job.emit(kind, data)
            if job.user_cancelled:
                # Keep a resumable draft private until the resumed answer is checked.
                charts_out = list(final.get("charts") or [])
                cits_out = list(final.get("citations") or [])
                wimgs_out = list(final.get("web_images") or [])
                _prev_slots = _api()._thread_slots(tid)
                slots = _api()._merge_slots(final, _prev_slots)
                stopped_msg_id = None
                if not ephemeral:
                    stopped_msg_id = _api()._thread_save_stopped(
                        tid, q, owner,
                        meta={
                            "stopped": True,
                            "can_continue": True,
                            "request_id": rid,
                            "charts": charts_out,
                            "citations": cits_out,
                            "web_images": wimgs_out,
                        },
                        user_msg_id=user_msg_id,
                    )
                _api()._paused_save(owner, rid, {
                    "rid": rid,
                    "tid": tid,
                    "question": q,
                    "partial_text": "",
                    "answer_draft": "".join(streamed)[:_api()._MAX_PARTIAL],
                    "compose_data": str(final.get("compose_data") or ""),
                    "charts": charts_out,
                    "citations": cits_out,
                    "web_images": wimgs_out,
                    "history": list(ctx.get("history") or []),
                    "memory": list(ctx.get("memory") or []),
                    "slots": slots,
                    "intent": final.get("intent") or "info",
                    "msg_id": stopped_msg_id,
                    "user_msg_id": user_msg_id,
                    "image_ids": pre_image_ids,
                })
                for c in charts_out:
                    job.emit("chart", c)
                for im in wimgs_out:
                    job.emit("webimg", im)
                try:
                    from .. import span_grounding as _sg
                    cits_out = _sg.attach_spans_to_citations(cits_out)
                except Exception:
                    pass
                job.emit("citations", cits_out)
                job.emit("done", {
                    "verify": "stopped",
                    "stopped": True,
                    "can_continue": True,
                    "request_id": rid,
                    "thread_id": tid,
                    "elapsed_s": round(_t.monotonic() - t0, 1),
                    "image_ids": pre_image_ids,
                    "final_text": "",
                    "faceted_ctx": final.get("faceted_ctx") or slots.get("faceted_ctx"),
                })
                _account_usage(final.get("usage"), "".join(streamed), stage="cancel",
                               prompt_extra=str(final.get("compose_data") or ""))
                job.finish()
                _release_idem()
                return
            if stream_aborted:
                # GEMINI-F06：孤儿断连/非用户中止不得落入 _finalize 写空历史或抽取记忆
                _account_usage(final.get("usage"), "".join(streamed), stage="abort",
                               prompt_extra=str(final.get("compose_data") or ""))
                job.emit("done", {
                    "verify": "aborted",
                    "aborted": True,
                    "request_id": rid,
                    "thread_id": tid,
                    "elapsed_s": round(_t.monotonic() - t0, 1),
                    "final_text": "",
                })
                job.finish("aborted")
                _release_idem()
                return
            # PERF-CONC-20261124-01：审核延后。图已结束，正文仍在服务端；
            # 若 audit_node 留了待审任务（KY_AUDIT_DEFER=1）：先释放并发名额，
            # 审核交给有界池，审完由池线程调用 _finalize 收尾。
            # 顺序不能反——_finish_state 会写会话历史/记忆/槽位，存进去的必须
            # 是审核后的最终答案。客户端已断开（should_stop）则不审，直接收尾。
            _pending = (final.get("checks") or {}).get("audit_pending")
            if _pending and isinstance(_pending, dict) and not job.should_stop():
                held[0] = False
                rt.gate.leave(eff_lane, owner=owner, rid=rid)
                # code-reviewer C4（P2）：submit 段任何异常都要保证忙位释放。
                # 若提交失败，按 skip 原地收尾（审核不执行 ≠ 答案失败）。
                try:
                    from .. import audit_pool
                    submitted = audit_pool.submit(_audit_then_finalize)
                except BaseException as e:
                    _api()._log.warning("audit submit failed rid=%s: %r", rid, e)
                    submitted = "dropped"
                if submitted == "dropped":
                    # 池满：本轮审核不执行（等同 skip），ask 线程直接收尾
                    from .. import audit as _audit_mod
                    _audit_mod.bump("verify", "dropped")
                    _trail = {**(final.get("audit") or {}), "verify": "dropped",
                              "verdict": "skip", "reason": "queue_full",
                              "route": "verifier"}
                    _checks = _clean_verifier_checks(final.get("checks"))
                    _checks["audit"] = _trail
                    _checks["llm_participation"] = {
                        "verify": "dropped",
                        "compose": ("llm" if _checks.get("channel")
                                    else "template")}
                    final["checks"], final["audit"] = _checks, _trail
                    # S0-1：dropped 也按同步图 info→audit→verifier 收尾——
                    # 审核虽未执行，最终答案/checks 仍须过 verifier 终态。
                    _base = final.get("audit_base_answer")
                    if _base is not None:
                        final["answer"] = str(_base)
                        final.pop("audit_base_answer", None)
                        final.update(_reverify(final))
                    # held 已是 False（名额已 leave）：下方 _finalize 在 ask 线程
                    # 原地收尾，_run 的 finally 不再重复释放。
                else:
                    return
            _finalize()

        def _audit_then_finalize_impl() -> None:
            """审核池线程：跑延后审核并回填 st["final"]，然后收尾。

            与图内同步重派等价（探针 probe_equiv.py：同步 vs 延后，9 个字段
            逐项相等）。mismatch 只**重跑 info_node**——不能重跑整张图：
            planner/router 会用用户原问把修正槽位重新解析冲掉（实测传入
            school=北京大学，整图重跑后回到清华大学）。节点经 graph 模块属性
            取（info_node/audit_node/_LLM），保持既有 monkeypatch 补丁面。
            S0-1：审核结论/重查落定后再跑 verifier（同步图 info→audit→verifier
            顺序），且从 audit_node 暂存的审核前答案出发；旧 checks 的
            numeric_* 一律清掉，避免旧答案 advisory 挂到新答案。"""
            from .. import audit as _audit_mod
            from .. import graph as _g
            final = st["final"]
            params = (final.get("checks") or {}).get("audit_pending") or {}
            checks = dict(final.get("checks") or {})
            trail = dict(final.get("audit") or {})
            # 审核前答案（None=旧状态/假图：无法重放，保持既有行为）
            base = final.get("audit_base_answer")

            def _finish_cancelled() -> None:
                cancelled_trail = {**trail, "verify": "cancelled",
                                   "verdict": "cancelled",
                                   "reason": "client_cancelled",
                                   "route": "verifier"}
                cancelled_checks = _clean_verifier_checks(checks)
                cancelled_checks.pop("audit_pending", None)
                cancelled_checks["audit"] = cancelled_trail
                cancelled_checks["llm_participation"] = {
                    "verify": "cancelled",
                    "compose": ("llm" if cancelled_checks.get("channel")
                                else "template")}
                if base is not None:
                    final["answer"] = str(base)
                    final.pop("audit_base_answer", None)
                final["checks"], final["audit"] = cancelled_checks, cancelled_trail
                if base is not None:
                    final.update(_reverify(final))
                    final["checks"]["audit"] = cancelled_trail
                    final["audit"] = cancelled_trail
                _finalize()

            if job.should_stop():
                _finish_cancelled()
                return
            try:
                res = _audit_mod.audit_verify(
                    _g._LLM, params.get("question") or q,
                    params.get("slots") or {}, params.get("rows") or [],
                    effort=params.get("effort") or "low")
                if job.should_stop():
                    _finish_cancelled()
                    return
                trail = {**trail, "verify": res.get("stage"),
                         "verdict": res.get("verdict"),
                         "reason": res.get("reason") or ""}
                if res.get("verdict") == "mismatch" and res.get("fixed_slots"):
                    note = "（已按审核修正重查：%s）" % (res.get("reason") or "槽位修正")
                    trail = {**trail, "route": "info", "redo": True,
                             "fixed_slots": res["fixed_slots"], "note": note}
                    checks = _clean_verifier_checks(checks)
                    checks["audit"] = trail
                    seed = {**final, **res["fixed_slots"], "_audit_redo": True,
                            "audit": trail, "checks": checks}
                    if base is not None:
                        seed["answer"] = str(base)
                    redo = dict(_g.info_node(dict(seed)) or {})
                    if job.should_stop():
                        _finish_cancelled()
                        return
                    if not redo or redo.get("rejected"):
                        raise RuntimeError("audit redo rejected/empty")
                    # 与图内重派同一合并语义：info 只产出数据侧 6 键
                    # （answer/charts/checks/citations/major_codes/rows），不碰
                    # school/year/intent/route 等会话侧字段——直接 update 即可。
                    merged = {**seed, **redo}
                    merged.update(_g.audit_node(dict(merged)) or {})
                    final.update(merged)
                    checks = dict(final.get("checks") or {})
                else:
                    final["answer"] = _g.audit_apply(
                        res, str(base if base is not None
                                 else final.get("answer") or ""))
                    trail = {**trail, "route": "verifier"}
                    checks = _clean_verifier_checks(checks)
            except Exception as e:          # fail-open：审核失败保留初版答案
                _api()._log.warning("audit deferred failed rid=%s: %r", rid, e)
                failed_verdict = ("mismatch" if trail.get("verdict") == "mismatch"
                                  else "skip")
                trail = {**(final.get("audit") or {}), "verify": "error",
                         "verdict": failed_verdict, "reason": "deferred_error",
                         "route": "verifier",
                         **({"redo_failed": True} if failed_verdict == "mismatch" else {})}
                if base is not None:
                    final["answer"] = str(base)
                checks = _clean_verifier_checks(final.get("checks"))
                checks["audit_failed"] = True
            checks.pop("audit_pending", None)
            checks["audit"] = trail
            checks["llm_participation"] = {
                "verify": trail.get("verify"),
                "compose": ("llm" if checks.get("channel") else "template")}
            final["checks"], final["audit"] = checks, trail
            # S0-1：与同步图对齐的 verifier 终验（mismatch/match/insufficient/
            # dropped/error 全覆盖）；无 audit_base_answer 的旧状态不重放。
            if base is not None:
                final.pop("audit_base_answer", None)
                final.update(_reverify(final))
            # code-reviewer C2（P1）：_finalize 在池线程执行，若它抛异常
            # （DB 故障等），ThreadPoolExecutor 会吞掉异常 → SSE 永久挂起、
            # 幂等忙位泄漏。try/finally 兜底：finish/release 均幂等，正常路径
            # 由 _finalize 内部已调用一次，这里重复调用无副作用。
            try:
                _finalize()
            except BaseException as e:
                _api()._metrics_bump("error")
                _api()._log.exception("audit pool finalize failed rid=%s: %r", rid, e)
                try:
                    job.emit("done", {"verify": "rejected", "request_id": rid,
                                      "final_text": "生成失败，请稍后重试"})
                finally:
                    job.finish()
                    _release_idem()

        def _audit_then_finalize() -> None:
            # 审核池是独立线程：必须绑定同一取消事件，LLM 流才能看到客户端停止。
            set_stream_cancel(job.cancel_event)
            try:
                _audit_then_finalize_impl()
            finally:
                set_stream_cancel(None)

        def _finalize():
            """答案收尾：存会话/记忆/槽位 → 下发 chart/citations/done。

            PERF-CONC-20261124-01：原 produce() 尾段原样移出（逻辑未改），
            使 ask 线程与审核池线程都能调用。"""
            import time as _t
            final, streamed, notices = st["final"], st["streamed"], st["notices"]
            t0 = st["t0"]
            payload = rt.finish_state(q, tid, final, streamed="".join(streamed),
                                    owner=owner, ephemeral=ephemeral,
                                    images=images, user_msg_id=user_msg_id,
                                    existing_image_ids=pre_image_ids)
            # CEP-20261121-01 + GUEST-20261204: exact usage when the graph
            # reports it, otherwise charge the streamed text estimate so an
            # aborted/disconnected guest stream cannot leave the global token
            # budget untouched.
            _account_usage(payload.get("usage"), "".join(streamed),
                           prompt_extra=str(final.get("compose_data") or ""))
            # 拒答不下发图表/引用（防泄漏）
            charts_out = [] if payload["rejected"] else payload["charts"]
            cits_out = [] if payload["rejected"] else payload["citations"]
            final_text = payload["answer"]
            if not payload["rejected"] and final_text:
                job.emit("token", {"text": final_text})
            for c in charts_out:
                job.emit("chart", c)
            for im in payload["web_images"]:
                job.emit("webimg", im)
            try:
                from .. import span_grounding as _sg
                cits_out = _sg.attach_spans_to_citations(cits_out)
            except Exception:
                pass
            job.emit("citations", cits_out)
            if any("通道异常" in n for n in notices) and not payload["rejected"]:
                verify = "downgraded"           # 通道降级回退 ≠ 证据修正
            else:
                verify = ("rejected" if payload["rejected"]
                          else ("repaired" if payload["repaired"] else "pass"))
            done = {"verify": verify,
                    "request_id": rid,
                    "db_error": payload.get("db_error"),
                    # PLAN-SSINSPIRE-K K1：SSE done 与 JSON 路径同带 completion
                    "completion": payload.get("completion"),
                    "model_used": None,     # R29：不再回传内部通道名
                    "elapsed_s": round(_t.monotonic() - t0, 1),
                    "image_ids": payload.get("image_ids") or [],
                    "final_text": final_text,
                    "usage": payload.get("usage"),
                    "class": payload.get("class"),
                    "query_provenance": payload.get("query_provenance"),
                    "numeric_unmatched": payload.get("numeric_unmatched") or [],
                    "numeric_corrected": bool(payload.get("numeric_corrected")),
                    "faceted_ctx": final.get("faceted_ctx"),
                    **({"brief_card": payload["brief_card"]} if payload.get("brief_card") else {})}
            # W5f/V2：SSE done 与 JSON 共享统一推荐管道（fail-open，最多 4 条）
            try:
                done["suggestions"] = list(rt.suggest_for(q, final, tid, owner) or [])[:4]
            except Exception:
                done["suggestions"] = []
            inh_out = rt.inherited_out(inh, payload)
            if inh_out:
                done["inherited"] = inh_out   # MEMORY-20261116-01：跨会话带入提示
            _api()._metrics_bump("rejected" if verify == "rejected" else "ok")
            # S0-2（S-02）：SSE 主路径补 ask 日汇总。JSON 路径在 _ask_payload
            # 内计；此前 SSE 只计进程内 _METRICS，admin ask_metrics_daily/lane
            # 看不到任何浏览器问答。恰好一次：_finalize 每请求只执行一次
            # （ask 线程或审核池线程），取消/429 路径不经过这里。fail-open。
            try:
                _outcome = ("rejected" if payload.get("rejected")
                            else "error" if payload.get("db_error")
                            else "ok" if payload.get("intent") in ("info", "judgment")
                            else "no_data")
                ops_metrics.bump_ask_daily(
                    _api()._runtime_target(), _outcome,
                    round(_t.monotonic() - t0, 1),
                    lane=(_api().decide_lane(q, (extra or {}).get("lane"))
                          if _api()._fast_lane_enabled() else None))
            except Exception:
                _api()._log.warning("bump_ask_daily(SSE) failed", exc_info=True)
            job.emit("done", done)
            job.finish()
            _release_idem()          # 忙位在答案（含延后审核）真正完成后才释放

        def _run():
            _self_th = threading.current_thread()
            set_stream_cancel(job.cancel_event)
            _tp_tok = _otel.set_current_traceparent(_otel.format_traceparent(_tp_tid, _tp_sid, _tp_flags))
            try:
                produce()
            except BaseException as e:
                _api()._metrics_bump("error")
                _api()._log.exception("stream producer failed rid=%s: %r", rid, e)
                try:
                    job.emit("done", {"verify": "rejected", "request_id": rid,
                                      "final_text": "生成失败，请稍后重试"})
                finally:
                    job.finish()
            finally:
                _otel.reset_current_traceparent(_tp_tok)
                set_stream_cancel(None)
                # CEP-20261121-01：图执行完才释放并发名额。审核延后时名额已在
                # produce 内交接释放（held[0]=False），这里不再重复——
                # BoundedSemaphore 多释放会直接抛异常。
                if held[0]:
                    rt.gate.leave(eff_lane, owner=owner, rid=rid)
                    _release_idem()   # 未交接：本线程收尾，忙位在此释放
                # 已交接（held=False）：忙位由审核池线程的 _finalize 释放，
                # 不能在 produce 返回时就放开——审核可能还要数秒。
                _api()._untrack_bg_thread(_self_th)

        try:
            _ask_th = _api()._track_bg_thread(
                threading.Thread(target=_run, name=f"ask-{rid}", daemon=True)
            )
            try:
                _ask_th.start()
            except BaseException:
                _api()._untrack_bg_thread(_ask_th)
                raise
        except BaseException:
            if hasattr(job, "stop_watcher"):
                try:
                    job.stop_watcher()
                except Exception:
                    pass
            try:
                job.finish("failed")
            except Exception:
                pass
            rt.gate.leave(eff_lane, owner=owner, rid=rid)              # F1：线程创建失败（耗尽）名额不泄漏
            limits.refund(owner, _api()._runtime_target(), ip=_api()._client_ip(request),
                          ephemeral_path=_api()._ephemeral_target())
            _release_idem()
            raise
        _otel.emit_span({
            "trace_id": _tp_tid,
            "span_id": _tp_sid,
            "parent_span_id": _tp_parent,
            "name": "api.ask.dispatch",
            "start_time_unix_nano": __import__("time").time_ns(),
            "duration_ms": 0.0,
            "attributes": _otel.map_genai_attrs(
                operation="chat",
                extra={
                    "service.name": "kaoyan-agent",
                    "route": "/api/ask",
                    "ky.prompt_sha256_12": _otel.hash_prompt_safe(q),
                },
            ),
        })
        return StreamingResponse(job.iter_frames(0), media_type="text/event-stream",
                                 headers={**limits.headers(lim),
                                          "X-Request-ID": rid,
                                          "X-Trace-ID": trace_id,
                                          "traceparent": _otel.format_traceparent(_tp_tid, _tp_sid, _tp_flags),
                                          "Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})


    register_ask_continue_route(rt)
