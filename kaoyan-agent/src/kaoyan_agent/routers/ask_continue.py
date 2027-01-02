# -*- coding: utf-8 -*-
"""routers/ask_continue: /api/ask/{id}/{detach,events,cancel} 与 /api/ask/continue（从 ask.py 拆分）。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid

from fastapi import Form, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .. import limits
from ..llm import StreamCancelled, set_stream_cancel
from ._common import _api


def register_ask_continue_route(rt) -> None:
    @rt.app.post("/api/ask/{request_id}/detach")
    def ask_detach(request_id: str, request: Request):
        """B11：切换会话离开时允许服务端任务在后台继续跑完并落库，不被 orphan 误杀。"""
        owner = _api()._owner(request)
        job = _api()._job_get(request_id)
        if job is None:
            return {"ok": True, "already_done": True, "request_id": request_id}
        if job.owner != owner:
            raise HTTPException(status_code=404, detail="请求不存在")
        if hasattr(job, "mark_bg"):
            job.mark_bg()
        return {"ok": True, "already_done": bool(job.done), "request_id": request_id}

    @rt.app.get("/api/ask/{request_id}/events")
    def ask_events_replay(request_id: str, request: Request, after: int = 0):
        """B11：切回仍在生成的会话时，按 seq 回放并无缝续接 SSE 事件流。"""
        owner = _api()._owner(request)
        job = _api()._job_get(request_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务已结束或已过期")
        if job.owner != owner:
            raise HTTPException(status_code=404, detail="任务不存在")
        return StreamingResponse(
            job.iter_frames(max(0, int(after or 0))),
            media_type="text/event-stream",
            headers={"X-Request-ID": request_id, "Cache-Control": "no-cache",
                     "X-Accel-Buffering": "no"},
        )

    @rt.app.post("/api/ask/{request_id}/cancel")
    def ask_cancel(request_id: str, request: Request):
        """主动停止生成：立即通知服务端 _StreamJob 与上游 HTTP 流中断。"""
        owner = _api()._owner(request)
        job = _api()._job_get(request_id)
        if job is None:
            return {"ok": True, "already_done": True, "request_id": request_id}
        if job.owner != owner:
            raise HTTPException(status_code=404, detail="请求不存在")
        job.cancel(by_user=True)
        # 等待 producer 落下 paused 上下文或 done，避免前端“停止后立即继续”双跑。
        deadline = time.monotonic() + 5.0
        paused = None
        current = job
        while time.monotonic() < deadline:
            current = _api()._job_get(request_id) or job
            paused = _api()._paused_get(owner, request_id)
            if paused is not None or current.done:
                break
            time.sleep(0.05)
        return {"ok": True, "already_done": bool(current.done),
                "paused": paused is not None, "request_id": request_id}


    @rt.app.post("/api/ask/continue")
    @rt.limiter.limit(os.environ.get("KAUYAN_RATE_LIMIT", "60/minute"))
    def ask_continue(request: Request,
                     request_id: str = Form(default=""),
                     thread_id: str | None = Form(default=None),
                     partial_text: str = Form(default=""),
                     q: str = Form(default="")):
        """断点续写（不重新思考）：复用已查数据与已生成前缀直接接写后续正文。"""
        owner = _api()._owner(request)
        from .. import slo_guard as _slo
        if _slo.COST_GUARD.should_shed_guest() and (
            not owner.startswith("u:") or ((_api()._auth_user(owner) or {}).get("role") not in ("vip", "admin"))
        ):
            _api()._metrics_bump("limited")
            return JSONResponse(
                {"detail": "今日 AI 生成预算已达上限，请先使用免 Token 的结构化查分/榜单功能，或明日再试。"},
                status_code=429,
                headers={"Retry-After": "300", "X-Budget-Shed": "1", "X-Fallback-Mode": "structured_only"},
            )
        if q.strip():
            rt.check_q(q)
        if len(partial_text or "") > _api()._MAX_PARTIAL:
            raise HTTPException(
                status_code=400,
                detail=f"续写前缀过长（上限 {_api()._MAX_PARTIAL} 字）")
        cont_rid = uuid.uuid4().hex[:16]
        ephemeral = _api()._no_device(owner)
        if ephemeral:
            thread_id = None
        if request_id:
            original_job = _api()._job_get(request_id)
            if original_job is not None:
                if original_job.owner != owner:
                    raise HTTPException(status_code=404, detail="请求不存在")
                if not original_job.done:
                    raise HTTPException(status_code=409, detail="原请求仍在停止中，请稍后再继续")
        claim_state = _api()._paused_state(owner, request_id) if request_id else None
        paused_existed = bool(request_id and (_api()._paused_get(owner, request_id) or claim_state))
        paused = _api()._paused_claim(owner, request_id, cont_rid) if request_id else None
        if paused_existed and paused is None:
            raise HTTPException(status_code=409, detail="该请求已被其他续写任务占用或已完成")
        if paused is None and thread_id:
            _api()._require_owner(thread_id, owner, _api()._authed(request))
        tid = (paused or {}).get("tid") or thread_id or str(uuid.uuid4())
        orig_q = ((paused or {}).get("question") or q or "").strip()
        # GEMINI-N01: when a server-owned paused job exists, paused["partial_text"]
        # is the sole source of truth; never let client partial_text overwrite it.
        displayed_prefix = (str(paused.get("partial_text") or "")
                            if paused is not None else str(partial_text or ""))
        partial = str((paused or {}).get("answer_draft") or displayed_prefix)
        compose_data = (paused or {}).get("compose_data") or ""
        charts_out = list((paused or {}).get("charts") or [])
        cits_out = list((paused or {}).get("citations") or [])
        wimgs_out = list((paused or {}).get("web_images") or [])
        msg_id = (paused or {}).get("msg_id")
        paused_user_msg_id = (paused or {}).get("user_msg_id")
        img_ids = list((paused or {}).get("image_ids") or [])
        slots = dict((paused or {}).get("slots") or {})
        hist = list((paused or {}).get("history") or [])
        hist_total_msgs = (paused or {}).get("history_total_msgs")
        mem_items = list((paused or {}).get("memory") or [])
        if not orig_q and not partial:
            raise HTTPException(status_code=400, detail="缺少可续写的上下文")
        if not hist and tid and not ephemeral:
            _, tctx = _api()._thread_state(tid, owner, orig_q, ephemeral=False)
            hist = tctx.get("history") or []
            if not isinstance(hist_total_msgs, int):
                hist_total_msgs = tctx.get("history_total_msgs")
            mem_items = mem_items or (tctx.get("memory") or [])
            if not slots:
                slots = dict(tctx.get("prev_slots") or {})

        claim_stop = threading.Event()
        claim_lost = threading.Event()
        claim_thread = None
        claim_started = False
        job_ref = [None]

        def _renew_claim():
            while not claim_stop.wait(_api()._CLAIM_RENEW_S):
                try:
                    if not _api()._paused_renew(owner, request_id, cont_rid):
                        claim_lost.set()
                        if job_ref[0] is not None:
                            job_ref[0].cancel(by_user=True)
                        return
                except Exception as exc:
                    claim_lost.set()
                    if job_ref[0] is not None:
                        job_ref[0].cancel(by_user=True)
                    _api()._log.warning("continue claim renew failed rid=%s: %r", cont_rid, exc)
                    return

        def _finish_claim(state: str):
            if paused is None or not request_id:
                return
            try:
                _api()._paused_finish(owner, request_id, cont_rid, state)
            except Exception as exc:
                _api()._log.warning("continue claim finish failed rid=%s: %r", cont_rid, exc)

        def _stop_claim(finish_state: str | None = None):
            claim_stop.set()
            if claim_started and claim_thread is not None:
                claim_thread.join(timeout=1.0)
            if finish_state:
                _finish_claim(finish_state)

        if paused is not None and request_id:
            claim_thread = threading.Thread(
                target=_renew_claim, name=f"claim-{cont_rid}", daemon=True)
            try:
                claim_thread.start()
                claim_started = True
            except BaseException:
                _finish_claim("failed")
                raise
        # GEMINI-F01: every signed identity is a generation unit; charging only
        # g: let u:/d: callers run /continue outside the product quota contract.
        _lim_kwargs = {"ip": _api()._client_ip(request),
                       "ephemeral_path": _api()._ephemeral_target()}
        _guest_iat = getattr(request.state, "guest_iat", None)
        if _guest_iat is not None:
            _lim_kwargs["guest_iat"] = _guest_iat
        cont_lim = limits.check_and_consume(
            owner, _api()._runtime_target(), **_lim_kwargs)
        if not cont_lim.allowed:
            _stop_claim("failed")
            h = {"Retry-After": str(max(1, cont_lim.retry_after)),
                 "X-RateLimit-Scope": cont_lim.scope or "limit"}
            if cont_lim.scope == "ip_soft":
                h["X-Reverify-Required"] = "1"
            else:
                h["X-Upgrade-Required"] = "1"
            h.update(limits.headers(cont_lim))
            raise HTTPException(status_code=429, detail=cont_lim.reason,
                                headers=h)

        def _refund_cont():
            if cont_lim is not None:
                limits.refund(owner, _api()._runtime_target(),
                              ip=_api()._client_ip(request),
                              ephemeral_path=_api()._ephemeral_target())

        try:
            job = _api()._new_stream_job(cont_rid, owner)
            job_ref[0] = job
        except BaseException:
            _refund_cont()
            _stop_claim("failed")
            raise
        try:
            rt.gate.acquire(job, cont_rid, owner=owner)
            rt.gate.taken()
        except BaseException:
            if hasattr(job, "stop_watcher"):
                job.stop_watcher()
            _refund_cont()
            _stop_claim("failed")
            raise
        try:
            _api()._job_register(job, owner)
        except BaseException:
            rt.gate.leave(owner=owner, rid=cont_rid)
            if hasattr(job, "stop_watcher"):
                job.stop_watcher()
            _refund_cont()
            _stop_claim("failed")
            raise

        def _account_cont(usage, text: str, stage: str = "continue",
                          prompt_extra: str = "") -> None:
            u = usage if isinstance(usage, dict) else {}
            p, c = u.get("prompt_tokens"), u.get("completion_tokens")
            source = "exact"
            if p is None:
                parts = [str(orig_q or ""), str(prompt_extra or "")]
                for item in (hist or [])[:40]:
                    parts.append(str(item))
                for item in (mem_items or [])[:40]:
                    parts.append(str(item))
                p = max(1, min(20000, sum(len(x) for x in parts)))
                source = "estimated"
            if c is None and text:
                c = max(1, len(text))
                source = "estimated"
            if p is not None or c is not None:
                limits.bump_tokens(owner, p, c, _api()._runtime_target(),
                                   stage=stage, usage_source=source)
                if source == "estimated":
                    try:
                        from .. import slo_guard as _slo
                        if _slo.COST_GUARD._usage_enabled():
                            raw_pt = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
                            raw_ct = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
                            gp = 0 if raw_pt > 0 else int(p or 0)
                            gc = 0 if raw_ct > 0 else int(c or 0)
                            if gp > 0 or gc > 0:
                                _slo.COST_GUARD.record_usage("*", {"prompt_tokens": gp, "completion_tokens": gc})
                    except Exception:
                        pass

        def _run_cont():
            import time as _t
            t0 = _t.monotonic()
            set_stream_cancel(job.cancel_event)
            cur_data = compose_data
            cur_charts = list(charts_out)
            cur_cits = list(cits_out)
            cur_wimgs = list(wimgs_out)
            cur_slots = dict(slots)
            try:
                job.emit("meta", {"thread_id": tid, "request_id": cont_rid, "continuing": True})
                new_chunks: list[str] = []
                meta_c: dict = {"channel": None}

                def _w_cont(ev: dict) -> None:
                    if claim_lost.is_set() or job.should_stop():
                        return
                    if not isinstance(ev, dict):
                        return
                    et = ev.get("type")
                    if et == "token" and ev.get("text"):
                        new_chunks.append(ev["text"])
                    elif et in ("step", "notice"):
                        job.emit(et, ev)

                # GEMINI-F01 / N01 / N02: direct continuation runs only for a
                # server-owned paused job, and still goes through deterministic
                # verifier checks; fallback graph.stream must honor rejected.
                cont_verify = "pass"
                cont_rejected = False
                if paused is not None and (partial or cur_data):
                    job.emit("step", {"label": "断点续写", "detail": "跳过重思考，接续已有内容输出"})
                    cont_out = _api().compose_continue_stream(
                        orig_q, partial, data=cur_data,
                        history=hist, memory=mem_items, w=_w_cont, meta=meta_c,
                        total_msgs=hist_total_msgs if isinstance(hist_total_msgs, int) else (len(hist) if isinstance(hist, list) else None),
                    )
                    if cont_out and not new_chunks:
                        new_chunks.append(cont_out)
                    answer_draft = partial + (cont_out or "".join(new_chunks))
                    full_text = _api()._take_answer(answer_draft) or answer_draft
                    if cur_cits and (paused or {}).get("intent") in ("info", "judgment"):
                        full_text, _ = _api().sanitize_answer_links(full_text, cur_cits)
                    from .. import graph as _g
                    v_out = dict(_g.verifier_node({
                        "question": orig_q,
                        "answer": full_text,
                        "citations": cur_cits,
                        "charts": cur_charts,
                        "checks": {},
                    }) or {})
                    if v_out.get("rejected"):
                        cont_rejected = True
                        cont_verify = "rejected"
                        cur_charts = []
                        cur_cits = []
                        full_text = f"已拒答：{v_out.get('reject_reason') or '证据结构失败'}"
                    elif v_out.get("answer"):
                        full_text = str(v_out["answer"])
                        cont_verify = "repaired"
                else:
                    # 停在检索/规划前（零文本零数据）：直接以 effort=off 重新跑图，不走长思考
                    final_c: dict = {}
                    try:
                        for mode, chunk in rt.graph.stream(
                                {"question": orig_q, "original_user_question": orig_q,
                                 "effort": "off", "web": "auto",
                                 "history": hist, "prev_slots": cur_slots,
                                 "memory": mem_items,
                                 "owner": owner, "thread_id": tid},
                                stream_mode=["custom", "updates"],
                        ):
                            if job.should_stop():
                                break
                            if mode == "custom" and isinstance(chunk, dict):
                                ct = chunk.get("type")
                                if ct == "token" and chunk.get("text"):
                                    new_chunks.append(chunk["text"])
                                elif ct in ("step", "notice"):
                                    job.emit(ct, chunk)
                            elif mode == "updates" and isinstance(chunk, dict):
                                for delta in chunk.values():
                                    if isinstance(delta, dict):
                                        final_c.update(delta)
                    except StreamCancelled:
                        pass
                    if not job.user_cancelled and job.should_stop():
                        _account_cont(meta_c.get("usage"), "".join(new_chunks),
                                      stage="continue_abort", prompt_extra=cur_data)
                        job.emit("done", {
                            "verify": "aborted", "aborted": True,
                            "request_id": cont_rid, "thread_id": tid,
                            "elapsed_s": round(_t.monotonic() - t0, 1),
                            "final_text": "",
                        })
                        job.finish("aborted")
                        return
                    answer_draft = str(final_c.get("answer") or "".join(new_chunks))
                    if final_c.get("rejected"):
                        cont_rejected = True
                        cont_verify = "rejected"
                        cur_charts = []
                        cur_cits = []
                        cur_wimgs = []
                        full_text = f"已拒答：{final_c.get('reject_reason') or '生成失败，请稍后重试'}"
                    else:
                        cur_charts = list(final_c.get("charts") or cur_charts)
                        cur_cits = list(final_c.get("citations") or cur_cits)
                        cur_wimgs = list(final_c.get("web_images") or cur_wimgs)
                        cur_data = str(final_c.get("compose_data") or cur_data)
                        cur_slots = _api()._merge_slots(final_c, cur_slots)
                        full_text = _api()._take_answer(str(final_c.get("answer") or ""))

                if claim_lost.is_set():
                    # GEMINI-F06：失去续写租约后禁止写 paused_jobs、禁止覆写历史、禁止标 completed
                    _account_cont(meta_c.get("usage"), full_text,
                                  stage="continue_claim_lost", prompt_extra=cur_data)
                    job.emit("done", {
                        "verify": "rejected", "aborted": True, "claim_lost": True,
                        "request_id": cont_rid, "thread_id": tid,
                        "elapsed_s": round(_t.monotonic() - t0, 1),
                        "final_text": "",
                    })
                    job.finish("failed")
                    return

                if job.user_cancelled:
                    # Store the generated draft in the paused job, never in the answer history.
                    _api()._paused_save(owner, cont_rid, {
                        "rid": cont_rid, "tid": tid, "question": orig_q,
                        "partial_text": "", "compose_data": cur_data,
                        "answer_draft": answer_draft[:_api()._MAX_PARTIAL],
                        "charts": cur_charts, "citations": cur_cits, "web_images": cur_wimgs,
                        "history": hist, "memory": mem_items, "slots": cur_slots,
                        "msg_id": msg_id, "image_ids": img_ids,
                        "intent": (paused or {}).get("intent") or "info",
                    })
                    job.emit("done", {
                        "verify": "stopped", "stopped": True, "can_continue": True,
                        "request_id": cont_rid, "thread_id": tid,
                        "elapsed_s": round(_t.monotonic() - t0, 1),
                        "final_text": "", "continued": True,
                    })
                    _account_cont(meta_c.get("usage"), "".join(new_chunks),
                                  stage="continue_cancel", prompt_extra=cur_data)
                    job.finish()
                    _finish_claim("completed")
                    return

                if claim_lost.is_set():
                    _account_cont(meta_c.get("usage"), full_text,
                                  stage="continue_claim_lost", prompt_extra=cur_data)
                    job.emit("done", {
                        "verify": "rejected", "aborted": True, "claim_lost": True,
                        "request_id": cont_rid, "thread_id": tid,
                        "elapsed_s": round(_t.monotonic() - t0, 1),
                        "final_text": "",
                    })
                    job.finish("failed")
                    return

                if full_text and not ephemeral and not cont_rejected:
                    _save_or_update_cont_msg(tid, orig_q, full_text, cur_slots, owner, msg_id,
                                             {"charts": cur_charts, "citations": cur_cits,
                                              "web_images": cur_wimgs})
                _u = meta_c.get("usage") or {}
                _account_cont(_u, "".join(new_chunks) or full_text, stage="continue", prompt_extra=cur_data)
                if not cont_rejected and full_text.startswith(displayed_prefix):
                    checked_suffix = full_text[len(displayed_prefix):]
                    if checked_suffix:
                        job.emit("token", {"type": "token", "text": checked_suffix})
                for c in cur_charts:
                    job.emit("chart", c)
                for im in cur_wimgs:
                    job.emit("webimg", im)
                job.emit("citations", cur_cits)
                job.emit("done", {
                    "verify": cont_verify, "continued": True, "request_id": cont_rid,
                    "thread_id": tid, "elapsed_s": round(_t.monotonic() - t0, 1),
                    "image_ids": img_ids, "final_text": full_text,
                    "faceted_ctx": cur_slots.get("faceted_ctx"),
                })
                _finish_claim("completed")
                job.finish()
            except BaseException as e:
                _api()._log.exception("continue producer failed rid=%s: %r", cont_rid, e)
                _finish_claim("failed")
                try:
                    job.emit("done", {"verify": "rejected", "request_id": cont_rid,
                                      "final_text": "续写失败，请稍后重试"})
                finally:
                    job.finish("failed")
            finally:
                _stop_claim()
                set_stream_cancel(None)
                rt.gate.leave(owner=owner, rid=cont_rid)
                _api()._untrack_bg_thread(threading.current_thread())

        def _save_or_update_cont_msg(tid_: str, q_: str, ans_: str, slots_: dict,
                                     owner_: str, mid_: int | None, meta_obj: dict) -> None:
            safe_meta = (_api()._clamp_guest_meta(meta_obj)
                         if str(owner_ or "").startswith("g:") else meta_obj)
            if mid_ is not None:
                try:
                    from datetime import datetime, timezone
                    _upd_ts = datetime.now(timezone.utc).isoformat(timespec="microseconds")
                    with _api()._db() as con:
                        con.execute(
                            "UPDATE thread_messages SET content=?, meta_json=?"
                            " WHERE id=? AND thread_id=?",
                            (ans_, json.dumps(safe_meta, ensure_ascii=False), mid_, tid_),
                        )
                        # Wave 6: 同步推进 threads.updated_at，避免另一 worker 热缓存停留在暂停半截消息
                        con.execute(
                            "UPDATE threads SET updated_at=? WHERE thread_id=?",
                            (_upd_ts, tid_),
                        )
                    with _api()._THREAD_LOCK:
                        # R6 fix: drop hot cache entry instead of mutating potentially stale history + bumping updated_at
                        _api()._THREADS.pop(tid_, None)
                    return
                except sqlite3.Error:
                    pass
            _api()._thread_save(
                tid_, q_, ans_, slots_, owner_, summarize=False,
                meta=safe_meta, user_msg_id=paused_user_msg_id,
                existing_image_ids=img_ids,
            )

        try:
            _cont_th = _api()._track_bg_thread(
                threading.Thread(target=_run_cont, name=f"cont-{cont_rid}", daemon=True)
            )
            try:
                _cont_th.start()
            except BaseException:
                _api()._untrack_bg_thread(_cont_th)
                raise
        except BaseException:
            rt.gate.leave(owner=owner, rid=cont_rid)
            if hasattr(job, "stop_watcher"):
                job.stop_watcher()
            _refund_cont()
            _stop_claim("failed")
            raise
        return StreamingResponse(job.iter_frames(0), media_type="text/event-stream",
                                 headers={"X-Request-ID": cont_rid,
                                          "Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

