# -*- coding: utf-8 -*-
"""routers/social: 指标、反馈、分享、预测代理、附件/资产、订阅/动态与用户记忆端点。"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import Form, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse

from .. import limits
from ._common import _api

_LLM_RATE_WARN_LOCK = __import__("threading").Lock()
_LAST_LLM_RATE_WARN_AT = 0.0
_LLM_RATE_WARN_COOLDOWN_S = 300.0


def register_social_routes(app, limiter, gate) -> None:
    @app.get("/api/metrics")
    def metrics():
        """CEP-20261121-01：只读文本指标（Prometheus 形态；无凭据无 PII）。

        计数进程内、重启归零；RSS 读取失败（psutil 缺失/权限）时回 0 不抛。"""
        rss = 0.0
        try:
            import psutil
            rss = psutil.Process().memory_info().rss / (1024 * 1024)
        except Exception:
            pass
        from .. import ask_service as _ask_svc
        _ask_m = _ask_svc.get_ask_metrics(_api()._ephemeral_target())
        _wpid = os.getpid()
        lines = [
            "# HELP kaoyan_ask_total Total /api/ask outcomes (cross-worker aggregated when ephemeral DB enabled).",
            "# TYPE kaoyan_ask_total counter",
            f'kaoyan_ask_total{{result="ok"}} {_ask_m["ok"]}',
            f'kaoyan_ask_total{{result="rejected"}} {_ask_m["rejected"]}',
            f'kaoyan_ask_total{{result="error"}} {_ask_m["error"]}',
            "# HELP kaoyan_ask_limited_total Requests rejected by rate limit or backpressure.",
            "# TYPE kaoyan_ask_limited_total counter",
            f'kaoyan_ask_limited_total {_ask_m["limited"]}',
            "# HELP kaoyan_ask_queue_wait_total Requests that entered the concurrency wait queue.",
            "# TYPE kaoyan_ask_queue_wait_total counter",
            f'kaoyan_ask_queue_wait_total {_ask_m["queue_wait"]}',
            "# HELP kaoyan_ask_active Current active LLM generation slots.",
            "# TYPE kaoyan_ask_active gauge",
            f'kaoyan_ask_active {gate.active()}',
            "# HELP kaoyan_ask_waiting Current queued LLM generation requests.",
            "# TYPE kaoyan_ask_waiting gauge",
            f'kaoyan_ask_waiting {gate.waiting()}',
            "# HELP kaoyan_ask_slots_max Configured maximum concurrent LLM slots.",
            "# TYPE kaoyan_ask_slots_max gauge",
            f'kaoyan_ask_slots_max {getattr(gate, "max", 0)}',
            "# HELP kaoyan_process_rss_mb Process resident set size in MiB.",
            "# TYPE kaoyan_process_rss_mb gauge",
            f'kaoyan_process_rss_mb{{worker_pid="{_wpid}"}} {rss:.1f}',
            "# HELP kaoyan_uptime_seconds Worker process uptime in seconds.",
            "# TYPE kaoyan_uptime_seconds gauge",
            f'kaoyan_uptime_seconds{{worker_pid="{_wpid}"}} {time.time() - _api()._METRICS_TS:.0f}',
        ]
        # Enterprise SLO guard metrics (no PII, no secrets).
        import sys as _sys
        from .. import slo_guard as _slo
        _budget = _slo.COST_GUARD.snapshot()
        lines.extend([
            "# HELP kaoyan_onnx_loaded Whether onnxruntime is loaded in this API worker (must be 0 when offloaded).",
            "# TYPE kaoyan_onnx_loaded gauge",
            f'kaoyan_onnx_loaded{{worker_pid="{_wpid}"}} {1 if "onnxruntime" in _sys.modules else 0}',
            "# HELP kaoyan_llm_budget_state Cost cap state (-1=disabled_no_usage, 0=ok, 1=warn_80, 2=shed_100).",
            "# TYPE kaoyan_llm_budget_state gauge",
            f'kaoyan_llm_budget_state {_budget["state_code"]}',
            "# HELP kaoyan_llm_cost_fen_day Estimated LLM spend today (CNY fen).",
            "# TYPE kaoyan_llm_cost_fen_day gauge",
            f'kaoyan_llm_cost_fen_day {_budget["day_fen"]:.4f}',
            "# HELP kaoyan_llm_cost_fen_month Estimated LLM spend this month (CNY fen).",
            "# TYPE kaoyan_llm_cost_fen_month gauge",
            f'kaoyan_llm_cost_fen_month {_budget["month_fen"]:.4f}',
        ])
        # MEM-LLM-20261122-01 S2（Q6）：LLM 参与度观测面——verify/compose
        # 各阶段 outcome 计数；参与率跌破 90% 打 warning（不泄漏通道名）。
        from .. import audit as _audit
        def _esc(s: str) -> str:
            return str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        _stage_rows = _audit.snapshot()
        if _stage_rows:
            lines.append("# HELP kaoyan_llm_stage_total LLM stage outcome counts.")
            lines.append("# TYPE kaoyan_llm_stage_total counter")
        for _k, _v in _stage_rows.items():
            _stage, _, _outcome = _k.partition("|")
            lines.append(f'kaoyan_llm_stage_total{{stage="{_esc(_stage)}",'
                         f'outcome="{_esc(_outcome)}"}} {_v}')
        if not _audit.llm_rate():
            global _LAST_LLM_RATE_WARN_AT
            _now_w = time.monotonic()
            _should_warn = False
            with _LLM_RATE_WARN_LOCK:
                if _LAST_LLM_RATE_WARN_AT == 0.0 or (_now_w - _LAST_LLM_RATE_WARN_AT) >= _LLM_RATE_WARN_COOLDOWN_S:
                    _LAST_LLM_RATE_WARN_AT = _now_w
                    _should_warn = True
            if _should_warn:
                _api()._log.warning("llm participation below 90%%: %s", _stage_rows)
        # CEP-20261121-02 F6：窗口观测二选一——dbwin（多 worker）下进程内
        # gauges 各自为政没有全局意义，改报 rate_events 行数；进程内模式才报
        # 窗口 gauges。served_channel gauge 撤（「最近一次成功通道」单值 gauge
        # 随请求翻转，Prometheus 语义失真——性能回执）。
        if os.environ.get("KAUYAN_WINDOWS_DB", "") == "1" \
                and os.environ.get("KAUYAN_WINDOWS_MEM", "") != "1":
            _n_rows = limits.rate_events_rows(_api()._runtime_target(),
                                              ephemeral_path=_api()._ephemeral_target())
            if _n_rows >= 0:
                lines.append(f'kaoyan_rate_events_rows {_n_rows}')
            else:
                lines.append(f'kaoyan_rate_owner_windows_active {len(limits._WINDOWS)}')
                lines.append(f'kaoyan_rate_ip_windows_active {len(limits._IP_WINDOWS)}')
        else:
            lines.append(f'kaoyan_rate_owner_windows_active {len(limits._WINDOWS)}')
            lines.append(f'kaoyan_rate_ip_windows_active {len(limits._IP_WINDOWS)}')
        from .. import llm as _llm_mod, ro_cache as _ro_cache, semcache as _semcache
        _pcm = _llm_mod.get_cache_metrics()
        _rm = _llm_mod.get_router_metrics()
        _sf = _ro_cache.FLIGHT.stats()
        _sc = _semcache.stats()
        lines.extend([
            "# HELP kaoyan_prompt_cache_requests_total Prompt cache observed requests.",
            "# TYPE kaoyan_prompt_cache_requests_total counter",
            f'kaoyan_prompt_cache_requests_total {_pcm["requests"]}',
            "# HELP kaoyan_prompt_cache_prompt_tokens_total Total prompt tokens observed.",
            "# TYPE kaoyan_prompt_cache_prompt_tokens_total counter",
            f'kaoyan_prompt_cache_prompt_tokens_total {_pcm["prompt_tokens"]}',
            "# HELP kaoyan_prompt_cache_cached_tokens_total Cached prompt tokens observed.",
            "# TYPE kaoyan_prompt_cache_cached_tokens_total counter",
            f'kaoyan_prompt_cache_cached_tokens_total {_pcm["cached_tokens"]}',
            "# HELP kaoyan_prompt_cache_hit_ratio Prompt cache hit ratio (0..1).",
            "# TYPE kaoyan_prompt_cache_hit_ratio gauge",
            f'kaoyan_prompt_cache_hit_ratio {_pcm["cache_hit_ratio"]:.4f}',
        ])
        if _pcm.get("effective_prefix_hit_ratio") is not None:
            lines.extend([
                "# HELP kaoyan_prompt_cache_effective_prefix_hit_ratio Cache hit ratio excluding dynamic turn tail.",
                "# TYPE kaoyan_prompt_cache_effective_prefix_hit_ratio gauge",
                f'kaoyan_prompt_cache_effective_prefix_hit_ratio {float(_pcm["effective_prefix_hit_ratio"]):.4f}',
            ])
        _bsum = 0
        for _bname, _bvals in (_pcm.get("buckets") or {}).items():
            _breq = int(_bvals.get("requests", 0))
            _bsum += _breq
            lines.extend([
                f'kaoyan_prompt_cache_bucket_requests_total{{bucket="{_bname}"}} {_breq}',
                f'kaoyan_prompt_cache_bucket_hit_ratio{{bucket="{_bname}"}} {float(_bvals.get("cache_hit_ratio", 0.0)):.4f}',
            ])
        if int(_pcm.get("requests", 0)) > _bsum:
            lines.append(
                f'kaoyan_prompt_cache_bucket_requests_total{{bucket="legacy_unbucketed"}} '
                f'{int(_pcm["requests"]) - _bsum}'
            )
        for _kname, _kvals in (_pcm.get("by_kind") or {}).items():
            _kreq = int(_kvals.get("requests", 0))
            if _kreq > 0 or _kname in ("compose", "chat", "continue", "extract", "verify", "planner"):
                lines.extend([
                    f'kaoyan_prompt_cache_kind_requests_total{{kind="{_kname}"}} {_kreq}',
                    f'kaoyan_prompt_cache_kind_hit_ratio{{kind="{_kname}"}} {float(_kvals.get("cache_hit_ratio", 0.0)):.4f}',
                ])
        lines.extend([
            "# HELP kaoyan_llm_failover_total Pre-content LLM channel failover count (cross-worker cumulative when ephemeral enabled).",
            "# TYPE kaoyan_llm_failover_total counter",
            f'kaoyan_llm_failover_total {_rm["failover_total"]}',
            "# HELP kaoyan_llm_failover_process_total Pre-content LLM channel failover count since this worker started.",
            "# TYPE kaoyan_llm_failover_process_total counter",
            f'kaoyan_llm_failover_process_total {_rm.get("process_failover_total", 0)}',
            "# HELP kaoyan_llm_ttft_timeout_total First-token timeout triggers (cross-worker cumulative when ephemeral enabled).",
            "# TYPE kaoyan_llm_ttft_timeout_total counter",
            f'kaoyan_llm_ttft_timeout_total {_rm["ttft_timeout_total"]}',
            "# HELP kaoyan_llm_ttft_timeout_process_total First-token timeout triggers since this worker started.",
            "# TYPE kaoyan_llm_ttft_timeout_process_total counter",
            f'kaoyan_llm_ttft_timeout_process_total {_rm.get("process_ttft_timeout_total", 0)}',
            "# HELP kaoyan_ro_cache_inflight_keys Active AsyncSingleFlight coalesced keys.",
            "# TYPE kaoyan_ro_cache_inflight_keys gauge",
            f'kaoyan_ro_cache_inflight_keys {_sf["inflight_keys"]}',
            "# HELP kaoyan_ro_cache_tasks Active AsyncSingleFlight strong-referenced tasks.",
            "# TYPE kaoyan_ro_cache_tasks gauge",
            f'kaoyan_ro_cache_tasks {_sf["tasks"]}',
            "# HELP kaoyan_semcache_hits_total Deterministic semcache hits in this worker.",
            "# TYPE kaoyan_semcache_hits_total counter",
            f'kaoyan_semcache_hits_total {int(_sc.get("hits", 0))}',
            "# HELP kaoyan_semcache_misses_total Deterministic semcache misses in this worker.",
            "# TYPE kaoyan_semcache_misses_total counter",
            f'kaoyan_semcache_misses_total {int(_sc.get("misses", 0))}',
            "# HELP kaoyan_semcache_evictions_total Deterministic semcache evictions in this worker.",
            "# TYPE kaoyan_semcache_evictions_total counter",
            f'kaoyan_semcache_evictions_total {int(_sc.get("evictions", 0))}',
        ])
        from .. import l2_answer_cache as _l2_cache
        _l2s = _l2_cache.stats()
        lines.extend([
            "# HELP kaoyan_l2_cache_hits_total Stateless exact-slot Redis L2 answer cache hits.",
            "# TYPE kaoyan_l2_cache_hits_total counter",
            f'kaoyan_l2_cache_hits_total {int(_l2s.get("hits", 0))}',
            "# HELP kaoyan_l2_cache_misses_total Stateless exact-slot Redis L2 answer cache misses.",
            "# TYPE kaoyan_l2_cache_misses_total counter",
            f'kaoyan_l2_cache_misses_total {int(_l2s.get("misses", 0))}',
            "# HELP kaoyan_l2_cache_puts_total Stateless exact-slot Redis L2 answer cache writes.",
            "# TYPE kaoyan_l2_cache_puts_total counter",
            f'kaoyan_l2_cache_puts_total {int(_l2s.get("puts", 0))}',
            "# HELP kaoyan_l2_cache_errors_total Stateless exact-slot Redis L2 answer cache errors (fail-open).",
            "# TYPE kaoyan_l2_cache_errors_total counter",
            f'kaoyan_l2_cache_errors_total {int(_l2s.get("errors", 0))}',
            "# HELP kaoyan_l2_cache_coalesced_total Singleflight coalesced L2 answer cache waiters.",
            "# TYPE kaoyan_l2_cache_coalesced_total counter",
            f'kaoyan_l2_cache_coalesced_total {int(_l2s.get("coalesced", 0))}',
        ])
        return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.post("/api/feedback")
    @limiter.limit(os.environ.get("KAUYAN_FEEDBACK_LIMIT", "20/minute"))
    def feedback(request: Request, thread_id: str = Form(...),
                 rating: int = Form(...), comment: str = Form(default=""),
                 question: str = Form(default=""), answer_head: str = Form(default=""),
                 fb_type: str = Form(default="other")):
        """R17 反馈闭环：👍/👎(+可选理由) 落库，喂 golden set。

        Phase B（PLAN-KAOYAN-W2SCHEMA-20261129-01）：新增 fb_type 纠错分类
        （data_error|missing_data|citation_bad|other），并从 threads.slots_json
        反填 school/major_code/year——200 字截断丢上下文的问题由结构化槽位补。"""
        if _api()._no_device(_api()._owner(request)):        # R58E（agy R1）：防同出口刷反馈
            raise HTTPException(status_code=403,
                                detail="反馈需要设备标识：请携带 x-client-id 头")
        if thread_id:
            # R27：反馈也受归属约束（此前任何人可给任意会话刷反馈，污染 golden set）
            _api()._require_owner(thread_id, _api()._owner(request), _api()._authed(request))
        if rating not in (1, -1):
            raise HTTPException(status_code=400, detail="rating 取值 1 或 -1")
        if fb_type not in ("data_error", "missing_data", "citation_bad", "other"):
            raise HTTPException(status_code=400, detail="fb_type 取值非法")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        school = major_code = None
        year = None
        with _api()._db() as con:
            if thread_id:
                try:  # 槽位反填（fail-open：反填失败不影响反馈主功能）
                    row = con.execute("SELECT slots_json FROM threads"
                                      " WHERE thread_id=?", (thread_id,)).fetchone()
                    slots = json.loads(row[0]) if row and row[0] else {}
                    school = (str(slots.get("school"))[:80]
                              if slots.get("school") else None)
                    mc = slots.get("major_codes") or slots.get("major_code")
                    mc0 = (mc[0] if isinstance(mc, list) and mc
                           else (mc if isinstance(mc, str) else ""))
                    major_code = str(mc0)[:12] or None
                    y = slots.get("year")
                    year = int(y) if str(y or "").strip().isdigit() else None
                except Exception:
                    school = major_code = year = None
            cur = con.execute(
                "INSERT INTO feedback(ts,thread_id,rating,comment,question,"
                "answer_head,owner,fb_type,school,major_code,year)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (now, thread_id, rating, comment[:200], question[:200],
                 answer_head[:200], _api()._owner(request), fb_type,
                 school, major_code, year))
            fid = int(cur.lastrowid or 0)
        # 用户数据报错/差评自动入 Ops Inbox 立案（fail-open）
        if fb_type in ("data_error", "missing_data", "citation_bad") or rating == -1:
            try:
                from .. import ops_events
                ops_events.record_event(
                    None,
                    "user_feedback",
                    f"fb_{fb_type}",
                    route=f"{school or 'general'}/{major_code or ''}"[:200],
                    payload={
                        "feedback_id": fid,
                        "school": school or "",
                        "major_code": major_code or "",
                        "year": year or 0,
                        "fb_type": fb_type,
                        "comment": comment[:120],
                    },
                )
            except Exception:
                pass
        try:
            from .. import telemetry
            _rt = _api()._runtime_target()
            _own = _api()._owner(request)
            telemetry.record_activity(_rt, _own, kind="fb")
            telemetry.bump_event(_rt, "thumb_up" if rating == 1 else "thumb_down", owner=_own)
            if fb_type in ("data_error", "missing_data", "citation_bad"):
                telemetry.bump_event(_rt, "correction_submit", owner=_own)
        except Exception:
            pass
        return {"ok": True, "feedback_id": fid}

    @app.post("/api/share")
    @limiter.limit(os.environ.get("KAUYAN_SHARE_CREATE_LIMIT", "20/minute"))
    def share_create(request: Request, payload: str = Form(...)):
        """R17 + N-03 分享快照：支持 messages 对话与 compare_v1 脱敏对比快照。"""
        owner = _api()._owner(request)
        if owner.startswith("g:"):
            raise HTTPException(status_code=403,
                                detail="游客暂不支持创建公开分享，请登录后使用")
        if _api()._no_device(owner):
            raise HTTPException(status_code=403,
                                detail="分享需要设备标识：请携带 x-client-id 头"
                                       "（浏览器已自动携带）")
        try:
            body = json.loads(payload)
            if not isinstance(body, dict):
                raise ValueError
            if body.get("type") == "compare_v1":
                stored_obj = _api()._sanitize_compare_share(body)
            else:
                msgs = body.get("messages") or []
                if not 1 <= len(msgs) <= 40:
                    raise ValueError
                if not all(isinstance(m, dict) for m in msgs):
                    raise ValueError
                stored_obj = {"messages": _api()._clamp_share_messages(msgs)}
        except ValueError:
            raise HTTPException(status_code=400, detail="payload 格式非法")
        blob = json.dumps(stored_obj, ensure_ascii=False)
        if len(blob) > 200_000:          # R22：不截断（截断会产生非法 JSON 的坏链）
            raise HTTPException(status_code=400, detail="内容过大，无法分享")
        sid = secrets.token_hex(8)       # N-03：64-bit 熵值，兼容 \w+ 路由正则
        with _api()._db() as con:
            # R58E（agy R7）：计数前先全局清理 7 天前过期行——否则旧分享不逐个被
            # 访问就永不删除（系统亦无删除接口），合法用户 50 条额度会被死数据锁死
            cutoff = (datetime.now(timezone.utc) - timedelta(days=7)
                      ).isoformat(timespec="seconds")
            con.execute("DELETE FROM shares WHERE ts < ?", (cutoff,))
            n = con.execute("SELECT count(*) FROM shares WHERE owner=?",
                            (owner,)).fetchone()[0]
            if n >= 50:
                raise HTTPException(status_code=429,
                                    detail="分享数量已达上限（50 条），请先清理旧分享")
            con.execute("INSERT INTO shares(sid,ts,payload,owner) VALUES(?,?,?,?)",
                        (sid, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                         blob, owner))
        return {"sid": sid, "url": f"/#/s/{sid}"}

    @app.get("/api/share/{sid}")
    @limiter.limit(os.environ.get("KAUYAN_SHARE_GET_LIMIT", "60/minute"))
    def share_get(request: Request, sid: str):
        with _api()._db() as con:
            row = con.execute("SELECT payload, ts FROM shares WHERE sid=?",
                              (sid,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="分享不存在或已过期")
        # R58E（T2-2）：7 天 TTL——过期即删并返回 404（惰性清理）
        try:
            created = datetime.fromisoformat(str(row[1]))
            if datetime.now(timezone.utc) - created > timedelta(days=7):
                with _api()._db() as con:
                    con.execute("DELETE FROM shares WHERE sid=?", (sid,))
                raise HTTPException(status_code=404, detail="分享已过期（7 天有效）")
        except ValueError:
            pass
        try:
            body = json.loads(row[0])
        except ValueError:
            raise HTTPException(status_code=410, detail="分享内容已损坏")
        from fastapi.responses import JSONResponse
        return JSONResponse(
            content={"sid": sid, **(body if isinstance(body, dict) else {})},
            headers={
                "X-Robots-Tag": "noindex, nofollow",
                "Cache-Control": "private, no-store",
            },
        )

    @app.delete("/api/share/{sid}")
    @limiter.limit(os.environ.get("KAUYAN_SHARE_WRITE_LIMIT", "30/minute"))
    def share_delete(request: Request, sid: str):
        """N-03：仅本人设备可撤回/删除本人创建的分享，他人或不存在一律 404。"""
        owner = _api()._owner(request)
        if owner.startswith("g:"):
            raise HTTPException(status_code=403,
                                detail="游客暂不支持分享操作，请登录后使用")
        if _api()._no_device(owner):
            raise HTTPException(status_code=403,
                                detail="删除分享需要设备标识：请携带 x-client-id 头")
        with _api()._db() as con:
            cur = con.execute("DELETE FROM shares WHERE sid=? AND owner=?",
                              (sid, owner))
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail="分享不存在或无权限删除")
        return {"deleted": sid}

    @app.get("/api/forecast")
    @limiter.limit(os.environ.get("KAUYAN_FORECAST_LIMIT", "60/minute"))
    def forecast_get(
        request: Request,
        major_code: str = Query(..., min_length=2, max_length=16),
        school: str | None = Query(default=None, max_length=64),
        university_id: int | None = Query(default=None),
        subject_scheme: str | None = Query(default=None, max_length=32),
        target_year: int = Query(default=2027, ge=2024, le=2030),
        include_backtest: bool = Query(default=False),
    ):
        """D2-a：只读 08* 预测区间与风险分档查询（KY_FORECAST_API=1 启用）。"""
        from ..forecast.query import forecast_api_enabled, query_forecast_snapshots
        if not forecast_api_enabled():
            raise HTTPException(status_code=404, detail="预测接口未启用")
        if university_id is None and not (school or "").strip():
            raise HTTPException(status_code=400, detail="须提供 school 或 university_id")
        try:
            res = query_forecast_snapshots(
                school=school,
                university_id=university_id,
                major_code=major_code,
                subject_scheme=subject_scheme,
                target_year=target_year,
                include_backtest=include_backtest,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if res.get("status") == "unavailable":
            raise HTTPException(status_code=503, detail=res.get("error") or "预测快照不可用")
        return res

    @app.get("/api/forecast/rankings")
    @limiter.limit(os.environ.get("KAUYAN_FORECAST_LIMIT", "60/minute"))
    def forecast_rankings_get(
        request: Request,
        mode: str = Query(default="bust", pattern="^(bust|boom|volatile)$"),
        exam_408: bool | None = Query(default=None),
        major_prefix: str = Query(default="", max_length=16),
        tier: str = Query(default="", max_length=24),
        province_area: str = Query(default="", max_length=4),
        min_plan: int = Query(default=0, ge=0, le=500),
        exclude_abstain: bool = Query(default=True),
        exclude_swap: bool = Query(default=True),
        exclude_suspect: bool = Query(default=True),
        limit: int = Query(default=15, ge=1, le=50),
        target_year: int = Query(default=2027, ge=2024, le=2030),
    ):
        """爆冷（降分≥15）/暴热（涨分≥15）/剧烈波动院校概率筛选排行。"""
        from ..forecast.query import forecast_api_enabled, query_boom_bust_rankings
        if not forecast_api_enabled():
            raise HTTPException(status_code=404, detail="预测接口未启用")
        res = query_boom_bust_rankings(
            mode=mode,
            exam_408=exam_408,
            major_prefix=major_prefix,
            tier=tier,
            province_area=province_area,
            min_plan=min_plan,
            exclude_abstain=exclude_abstain,
            exclude_swap=exclude_swap,
            exclude_suspect=exclude_suspect,
            limit=limit,
            target_year=target_year,
        )
        if res.get("status") == "unavailable":
            raise HTTPException(status_code=503, detail=res.get("error") or "预测快照不可用")
        return res

    @app.post("/api/forecast/batch")
    @limiter.limit(os.environ.get("KAUYAN_FORECAST_BATCH_LIMIT", "15/minute"))
    def forecast_batch_post(request: Request, payload: dict):
        """批量只读查询预测快照（单次 DB 连接，消除前端深度对比 N+1 并发扇出）。"""
        from ..forecast.query import forecast_api_enabled, query_forecast_batch
        if not forecast_api_enabled():
            raise HTTPException(status_code=404, detail="预测接口未启用")
        raw_pairs = (payload or {}).get("pairs") or []
        if not isinstance(raw_pairs, list):
            raise HTTPException(status_code=400, detail="pairs 必须为数组")
        pairs: list[tuple[str, str]] = []
        for it in raw_pairs[:16]:
            if isinstance(it, dict):
                s = str(it.get("school") or "").strip()
                m = str(it.get("major_code") or "").strip()
                if s and m:
                    pairs.append((s, m))
        target_year = int((payload or {}).get("target_year") or 2027)
        res_map = query_forecast_batch(pairs, target_year=target_year)
        items = {f"{s}::{m}": v for (s, m), v in res_map.items()}
        return {"status": "ok", "target_year": target_year, "items": items}

    @app.get("/api/attach/{aid}")
    def attach_get(aid: str, request: Request, t: str | None = None):
        """R33 回图：只回**本人会话**里的图片（越权一律 404，不泄漏存在性）。

        `<img src>` 带不了自定义头，故允许 `?t=<登录 token>` 兜底——nginx 已统一
        下发 `Referrer-Policy: no-referrer`（上面 server 块），token 不会被 Referer
        带出站外；未登录的匿名会话（owner 为空）仍按 `_require_owner` 原语义放行。"""
        with _api()._db() as con:
            row = con.execute("SELECT thread_id, mime, b64 FROM thread_images"
                              " WHERE id=?", (aid,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="图片不存在")
        thread_id, mime, b64 = row
        # `?t=` 验签通过即视为该登录身份（等价于 X-Client-Id 头路径）。
        sig = _api()._verify_user_token(t) if t else None
        # R58E（agy R1 + 复审 R1）：守卫覆盖「无 t 或 t 验签失败」——此前
        # `t is None` 短路被伪造 ?t=badtoken 绕过，退回 ip: owner 后同出口 IP
        # 可互读他人上传图（复核实测 badtoken → 200）。修复：sig 无效 + ip:
        # 兜底身份 → 404（不泄漏存在性）；伪造 token 不会抬高权限。
        if not sig and _api()._no_device(_api()._owner(request)):
            raise HTTPException(status_code=404, detail="图片不存在")
        _api()._require_owner(thread_id, sig or _api()._owner(request), _api()._authed(request) or sig)
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception:
            raise HTTPException(status_code=404, detail="图片不存在")
        return Response(content=raw, media_type=mime or "application/octet-stream",
                        headers={"Cache-Control": "private, max-age=86400"})

    # ---------- W5d：资产表外置（只读端点，本体落盘不进 runtime.db） ----------
    @app.post("/api/assets")
    @limiter.limit(os.environ.get("KAUYAN_ASSET_WRITE_LIMIT", "30/minute"))
    def asset_create(request: Request, payload: dict):
        """W5d 资产写入：元数据进 runtime.db、本体落盘（禁 BLOB 进库）。

        越权面：`thread_id` 必须归本人（`_require_owner`）；匿名无设备身份
        拒绝（与只读者同守卫，防同出口 NAT 互写）。kind/mime/size 由服务端
        校验，不接受客户端指定 storage_relpath/sha256（防路径穿越/伪造）。"""
        from .. import assets_store
        tid = str(payload.get("thread_id") or "")
        if not tid:
            raise HTTPException(status_code=400, detail="缺少 thread_id")
        sig = _api()._verify_user_token(payload.get("t")) if payload.get("t") else None
        if not sig and _api()._no_device(_api()._owner(request)):
            raise HTTPException(status_code=404, detail="会话不存在")
        _api()._require_owner(tid, sig or _api()._owner(request), _api()._authed(request) or sig)
        kind = str(payload.get("kind") or "")
        mime = str(payload.get("mime") or "application/octet-stream")
        summary = str(payload.get("summary") or "")
        try:
            raw = base64.b64decode(str(payload.get("b64") or ""), validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail="资产内容格式错误")
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else None
        try:
            with _api()._db() as con:
                item = assets_store.write_asset(
                    con, owner=sig or _api()._owner(request), thread_id=tid,
                    msg_id=payload.get("msg_id"), kind=kind, mime=mime,
                    payload=raw, summary=summary, meta=meta)
        except assets_store.AssetError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"item": item}

    @app.get("/api/assets/{aid}")
    def asset_get(aid: str, request: Request, t: str | None = None):
        """W5d 资产读取：完全复刻 /api/attach/{aid} 的 R58E 越权守卫——
        ① 无签名 + 无设备身份一律 404（伪造 ?t=badtoken 不得降级 ip 兜底）
        ② `_require_owner` 下非本人会话一律 404（不泄漏存在性）
        ③ 本体缺失/被篡改/截断一律 404。"""
        from .. import assets_store
        with _api()._db() as con:
            found = assets_store.read_asset(con, aid)
        if not found:
            raise HTTPException(status_code=404, detail="资产不存在")
        meta, raw = found
        sig = _api()._verify_user_token(t) if t else None
        if not sig and _api()._no_device(_api()._owner(request)):
            raise HTTPException(status_code=404, detail="资产不存在")
        _api()._require_owner(meta["thread_id"] or "", sig or _api()._owner(request),
                       _api()._authed(request) or sig)
        # S2（安全审计）：强制下载头 + mime 回落——即使历史资产写入了
        # text/html/javascript，读端也以 attachment + octet-stream 返回，
        # 浏览器不渲染、不执行，切断内容混淆/XSS 链。
        _mime = meta["mime"] if meta["mime"] in assets_store.MIME_ALLOWED \
            else "application/octet-stream"
        return Response(content=raw, media_type=_mime,
                        headers={"Cache-Control": "private, max-age=86400",
                                 "X-Asset-Kind": meta["kind"],
                                 "Content-Disposition": "attachment"})

    # ---------- W5a：订阅与动态推荐（PLAN-KAOYAN-W5A-20261129-01） ----------
    def _no_sub_owner(owner: str) -> bool:
        if owner and owner.startswith("g:"):
            return False
        return _api()._no_device(owner)

    @app.post("/api/subscriptions")
    def sub_add(request: Request, payload: dict):
        """新增订阅（校/专业/话题三种）；UNIQUE 幂等——重复提交不插重。
        C0b：每 owner 订阅上限（KAUYAN_SUB_MAX_PER_OWNER，默认 50，litestream
        红线）。幂等优先：同键已存在直接返回既有条目（即使已达上限也不报错）；
        只有真正新增且超上限才 409。计数与插入在同一 BEGIN IMMEDIATE 事务
        作用域内完成，杜绝并发先查后插竞争。"""
        from .. import feed as _feed
        owner = _api()._owner(request)
        if _no_sub_owner(owner):
            raise HTTPException(status_code=403, detail="请携带设备标识")
        kind = str(payload.get("kind") or "")
        if kind not in ("school", "major", "topic", "school_major"):
            raise HTTPException(status_code=400, detail="订阅类型不支持")
        if kind == "school_major":
            kind = "major" if str(payload.get("major_code") or "").strip() else "school"
        school = str(payload.get("school") or "")[:100]
        major = str(payload.get("major_code") or "")[:20]
        year = payload.get("year") or 0
        try:
            year = int(year)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="年份格式错误")
        topic = str(payload.get("topic") or "")[:100]
        if not any((school, major, year, topic)):
            raise HTTPException(status_code=400, detail="订阅条件不能为空")
        max_subs = _api()._sub_max_per_owner()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        sel = ("SELECT id,kind,school,major_code,year,topic,created_at"
               " FROM subscriptions WHERE owner=? AND kind=? AND school=?"
               " AND major_code=? AND year=? AND topic=?")
        key = (owner, kind, school, major, year, topic)
        with _api()._db() as con:
            con.execute("BEGIN IMMEDIATE")     # 锁写：计数+插入原子化
            cur = con.execute(sel, key)
            item = _api()._rows_as_dicts(cur, cur.fetchall())
            if not item:                        # 幂等优先：同键已存在不查上限
                cnt = con.execute(
                    "SELECT COUNT(*) FROM subscriptions WHERE owner=?",
                    (owner,)).fetchone()[0]
                if cnt >= max_subs:
                    raise HTTPException(
                        status_code=409,
                        detail=f"订阅数量已达上限（{max_subs} 条），"
                               "请先删除部分订阅后再添加")
                con.execute(
                    "INSERT OR IGNORE INTO subscriptions"
                    " (owner,kind,school,major_code,year,topic,created_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (owner, kind, school, major, year, topic, now))
                cur = con.execute(sel, key)
                item = _api()._rows_as_dicts(cur, cur.fetchall())
        return {"item": item[0] if item else {"kind": kind, "school": school}}

    @app.get("/api/subscriptions")
    def sub_list(request: Request):
        owner = _api()._owner(request)
        if _no_sub_owner(owner):
            raise HTTPException(status_code=403, detail="请携带设备标识")
        with _api()._db() as con:
            cur = con.execute(
                "SELECT id,kind,school,major_code,year,topic,created_at"
                " FROM subscriptions WHERE owner=? ORDER BY id DESC", (owner,))
            items = _api()._rows_as_dicts(cur, cur.fetchall())
        return {"items": items}

    @app.delete("/api/subscriptions/{sid}")
    def sub_delete(sid: int, request: Request):
        owner = _api()._owner(request)
        if _no_sub_owner(owner):
            raise HTTPException(status_code=403, detail="请携带设备标识")
        with _api()._db() as con:
            con.execute("DELETE FROM subscriptions WHERE id=? AND owner=?", (sid, owner))
        return {"ok": True}

    def _query_feed_items(
        owner: str,
        *,
        since: str | None = None,
        today: int = 0,
        limit: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[dict], str | None]:
        from .. import feed as _feed
        lim = max(0, min(int(limit), 100))
        if lim == 0:
            return [], None

        def _escape_like(val: str) -> str:
            return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

        where: list[str] = []
        args: list = []
        if since:
            where.append("created_at > ?")
            args.append(str(since))
        if cursor and "|" in cursor:
            c_ts, c_id_s = cursor.rsplit("|", 1)
            try:
                c_id = int(c_id_s)
                where.append("(created_at < ? OR (created_at = ? AND id < ?))")
                args.extend([c_ts, c_ts, c_id])
            except ValueError:
                pass

        with _api()._db() as con:
            if today:
                where.append("created_at LIKE ? ESCAPE '\\'")
                args.append(f"{_escape_like(_feed._today_utc())}%")
            else:
                if _no_sub_owner(owner):
                    return [], None
                cur = con.execute(
                    "SELECT school,major_code,year,topic FROM subscriptions"
                    " WHERE owner=?", (owner,))
                subs = [s for s in _api()._rows_as_dicts(cur, cur.fetchall())
                        if any((s.get("school") or "", s.get("major_code") or "",
                                s.get("year") or 0, s.get("topic") or ""))]
                if not subs:
                    return [], None
                or_clauses: list[str] = []
                for s in subs:
                    sub_conds: list[str] = []
                    if s.get("school"):
                        sub_conds.append("school = ?")
                        args.append(s["school"])
                    if s.get("major_code"):
                        sub_conds.append("major_code = ?")
                        args.append(s["major_code"])
                    if s.get("year"):
                        sub_conds.append("year = ?")
                        args.append(int(s["year"]))
                    if s.get("topic"):
                        sub_conds.append("topic LIKE ? ESCAPE '\\'")
                        args.append(f"%{_escape_like(str(s['topic']))}%")
                    if sub_conds:
                        or_clauses.append("(" + " AND ".join(sub_conds) + ")")
                if not or_clauses:
                    return [], None
                where.append("(" + " OR ".join(or_clauses) + ")")

            sql_where = (" WHERE " + " AND ".join(where)) if where else ""
            cur = con.execute(
                "SELECT id,kind,school,major_code,year,topic,title,body,"
                " release_name,created_at FROM feed_items"
                + sql_where + " ORDER BY created_at DESC, id DESC LIMIT ?",
                (*args, lim + 1),
            )
            rows = _api()._rows_as_dicts(cur, cur.fetchall())
        has_more = len(rows) > lim
        items = rows[:lim]
        next_cursor = (
            f"{items[-1]['created_at']}|{items[-1]['id']}"
            if has_more and items else None
        )
        return items, next_cursor

    @app.get("/api/feed")
    def feed_list(request: Request, since: str | None = None,
                  today: int = 0, limit: int = 100,
                  cursor: str | None = None):
        """订阅视角动态流（SQL 下推过滤 + 游标分页）；today=1 为「今日发现」默认流。"""
        owner = _api()._owner(request)
        items, next_cursor = _query_feed_items(
            owner, since=since, today=today, limit=limit, cursor=cursor,
        )
        return {"items": items, "next_cursor": next_cursor}

    @app.get("/api/feed/unread")
    def feed_unread(request: Request, since: str | None = None):
        """轻量未读角标查询（随页加载/窗口焦点触发，无长连接 SSE 开销）。"""
        owner = _api()._owner(request)
        items, _ = _query_feed_items(owner, since=since, today=0, limit=50)
        return {"unread_count": len(items), "latest_at": items[0]["created_at"] if items else since}

    _FEED_SSE_LOCK = __import__("threading").Lock()
    _FEED_SSE_ACTIVE: dict[str, int] = {}
    _FEED_SSE_MAX_PER_OWNER = max(1, int(os.environ.get("KAUYAN_FEED_SSE_MAX_PER_OWNER", "2")))

    @app.get("/api/feed/stream")
    @limiter.limit(os.environ.get("KAUYAN_FEED_STREAM_LIMIT", "15/minute"))
    async def feed_stream(request: Request, since: str | None = None,
                          today: int = 0, once: int = 0,
                          poll_s: float = 5.0):
        """订阅动态 SSE 实时推送流（受限流、单用户并发上限与 >=2s 轮询底线保护）。"""
        from collections import deque as _deque
        from starlette.concurrency import run_in_threadpool
        owner = _api()._owner(request)
        wait_s = max(2.0, min(float(poll_s), 30.0))
        with _FEED_SSE_LOCK:
            cur_n = _FEED_SSE_ACTIVE.get(owner, 0)
            if cur_n >= _FEED_SSE_MAX_PER_OWNER:
                raise HTTPException(
                    status_code=429,
                    detail="动态实时连接已达上限，请关闭多余标签页后重试",
                    headers={"Retry-After": "5"},
                )
            _FEED_SSE_ACTIVE[owner] = cur_n + 1

        async def _gen():
            last_since = since
            sent_ids_set: set[int] = set()
            sent_ids_q: _deque[int] = _deque()
            sent_cap = 500
            idle_acc = 0.0
            try:
                yield "retry: 5000\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    items, _ = await run_in_threadpool(
                        _query_feed_items, owner, since=last_since, today=today, limit=20,
                    )
                    for it in reversed(items):
                        fid = int(it.get("id") or 0)
                        if fid and fid in sent_ids_set:
                            continue
                        if fid:
                            sent_ids_set.add(fid)
                            sent_ids_q.append(fid)
                            while len(sent_ids_q) > sent_cap:
                                sent_ids_set.discard(sent_ids_q.popleft())
                        ts = str(it.get("created_at") or "")
                        if ts and (not last_since or ts > last_since):
                            last_since = ts
                        yield f"id: {fid}\nevent: feed\ndata: {json.dumps(it, ensure_ascii=False)}\n\n"
                        idle_acc = 0.0
                    if once:
                        yield ": ping\n\n"
                        break
                    await asyncio.sleep(wait_s)
                    idle_acc += wait_s
                    if idle_acc >= 15.0:
                        idle_acc = 0.0
                        yield ": ping\n\n"
            finally:
                with _FEED_SSE_LOCK:
                    left = _FEED_SSE_ACTIVE.get(owner, 1) - 1
                    if left <= 0:
                        _FEED_SSE_ACTIVE.pop(owner, None)
                    else:
                        _FEED_SSE_ACTIVE[owner] = left

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/feed")
    def feed_ingest(request: Request, payload: dict):
        """feed 写入（数据仓 release_diff.json / SLA 钩子消费）；令牌鉴权，
        非白名单 token 一律 403——防任意访客灌 feed。"""
        import hmac
        import os as _os
        token = _os.environ.get("KAUYAN_FEED_TOKEN", "").strip()
        supplied = (request.headers.get("x-feed-token") or "").strip()
        # C5：常量时间比较（防 timing 探测 token）
        if not token or not hmac.compare_digest(supplied, token):
            raise HTTPException(status_code=403, detail="无权写入动态")
        kind = str(payload.get("kind") or "")
        if kind not in ("release_update", "sla_alert", "data_fix", "calendar"):
            raise HTTPException(status_code=400, detail="动态类型不支持")
        title = str(payload.get("title") or "")[:300]
        body = str(payload.get("body") or "")[:300]
        if not title:
            raise HTTPException(status_code=400, detail="标题不能为空")
        # C3：release_name 必填——否则 UNIQUE(release_name,kind,...) 空串幂等键
        # 会把同维度后续 feed 静默丢弃（停更）。
        release = str(payload.get("release_name") or "").strip()[:100]
        if not release:
            raise HTTPException(status_code=400, detail="release_name 不能为空")
        try:
            feed_year = int(payload.get("year") or 0)   # C4：脏数据 400 而非 500
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="年份格式错误")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with _api()._db() as con:
            con.execute(
                "INSERT OR IGNORE INTO feed_items"
                " (kind,school,major_code,year,topic,title,body,release_name,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (kind, str(payload.get("school") or "")[:100],
                 str(payload.get("major_code") or "")[:20],
                 feed_year, str(payload.get("topic") or "")[:100],
                 title, body, release, now))
        return {"ok": True}

    # ---------- R34：每用户专属记忆（全部用户级；无任何跨用户/管理入口） ----------
    @app.get("/api/memory")
    @limiter.limit(os.environ.get("KAUYAN_MEMORY_READ_LIMIT", "60/minute"))
    def memory_list(request: Request):
        """本人记忆：单源模式 = 显式 note + 最近 thread summaries；旧模式 = 全部行。"""
        owner = _api()._owner(request)
        if not _api()._mem_enabled(owner):
            return {"items": [], "cap": _api()._MEM_CAP, "enabled": False}
        with _api()._db() as con:
            from ..memory_service import _has_revoked_col
            from .. import memory_recall as _mrec
            _cols = _mrec.user_memory_cols(con)
            _has_v8 = {"slot_key", "valid_from", "confidence"}.issubset(_cols)
            _rev_sql = " AND COALESCE(revoked, 0)=0" if _has_revoked_col(con) else ""
            notes = con.execute(
                "SELECT id, text, updated_at, src_thread FROM user_memory"
                f" WHERE owner=? AND kind='note'{_rev_sql}"
                " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (owner, _api()._MEM_CAP)).fetchall()
            _fact_extra = (
                ", slot_key, COALESCE(valid_from, created_at), confidence"
                if _has_v8 else ", NULL, NULL, NULL"
            )
            facts = con.execute(
                f"SELECT id, text, updated_at, src_thread, meta_json{_fact_extra} FROM user_memory"
                f" WHERE owner=? AND kind='fact'{_rev_sql}"
                " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (owner, _api()._MEM_FACT_CAP)).fetchall()
            summaries = con.execute(
                "SELECT thread_id, summary, COALESCE(slots_updated_at, updated_at)"
                " FROM threads WHERE owner=? AND summary IS NOT NULL"
                " AND summary<>''"
                " ORDER BY COALESCE(slots_updated_at, updated_at) DESC LIMIT 10",
                (owner,)).fetchall()
        items = [{"id": r[0], "kind": "note", "text": r[1],
                  "updated_at": r[2], "src_thread": r[3], "deletable": True}
                 for r in notes]
        for r in facts:
            _pol = 1
            if r[4]:
                try:
                    _mj = json.loads(r[4])
                    if isinstance(_mj, dict) and _mj.get("polarity") == -1:
                        _pol = -1
                except ValueError:
                    pass
            _fi = {"id": r[0], "kind": "fact", "text": r[1],
                   "updated_at": r[2], "src_thread": r[3],
                   "polarity": _pol, "deletable": True}
            if r[5]:
                _fi["slot_key"] = r[5]
            if r[6]:
                _fi["valid_from"] = r[6]
            if r[7] is not None:
                _fi["confidence"] = float(r[7])
            items.append(_fi)
        items += [{"id": "thread:" + r[0], "kind": "session", "text": r[1],
                   "updated_at": r[2], "src_thread": r[0], "deletable": False}
                  for r in summaries]
        return {"items": items, "cap": _api()._MEM_CAP, "enabled": True,
                "note_count": len(notes), "fact_count": len(facts),
                "summary_count": len(summaries)}

    @app.get("/api/memory/recall")
    @limiter.limit(os.environ.get("KAUYAN_MEMORY_READ_LIMIT", "60/minute"))
    def memory_recall_api(
        request: Request,
        q: str = Query(..., min_length=1, max_length=200),
        limit: int = Query(default=6, ge=1, le=20),
        include_revoked: bool = Query(default=False),
    ):
        """Phase 3B/3C：本人记忆三路 RRF 混合回忆（FTS5+jieba / 可选向量 / 时效×置信度，不污染 KV 前缀）。"""
        owner = _api()._owner(request)
        if not _api()._mem_enabled(owner):
            return {"items": [], "enabled": False}
        from .. import memory_recall as _mrec
        try:
            with _api()._db() as con:
                hits = _mrec.recall_memories(
                    con, owner, q, limit=limit, include_revoked=include_revoked
                )
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="记忆暂不可用，请稍后重试")
        return {"items": hits, "count": len(hits), "enabled": True}

    @app.get("/api/memory/{mid}/history")
    @limiter.limit(os.environ.get("KAUYAN_MEMORY_READ_LIMIT", "60/minute"))
    def memory_history_api(mid: str, request: Request):
        """Phase 3A：本人某条记忆的 ADD/UPDATE/SUPERSEDE/REVOKE 变更审计链（防 IDOR；硬删 note 仍可查本人 REVOKE）。"""
        owner = _api()._owner(request)
        if not _api()._mem_enabled(owner):
            raise HTTPException(status_code=404, detail="记忆不存在")
        from .. import memory_recall as _mrec
        try:
            with _api()._db() as con:
                own = con.execute("SELECT owner FROM user_memory WHERE id=?", (mid,)).fetchone()
                if own:
                    if (own[0] or "") != owner:
                        raise HTTPException(status_code=404, detail="记忆不存在")
                elif _mrec.table_exists(con, "user_memory_history"):
                    h_own = con.execute(
                        "SELECT owner FROM user_memory_history WHERE mem_id=? AND owner=? LIMIT 1",
                        (mid, owner),
                    ).fetchone()
                    if not h_own:
                        raise HTTPException(status_code=404, detail="记忆不存在")
                else:
                    raise HTTPException(status_code=404, detail="记忆不存在")
                hist = _mrec.get_memory_history(con, owner, mid)
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="记忆暂不可用，请稍后重试")
        return {"id": mid, "history": hist}

    @app.post("/api/memory")
    @limiter.limit(os.environ.get("KAUYAN_MEMORY_WRITE_LIMIT", "30/minute"))
    def memory_add(request: Request, text: str = Form(...),
                   kind: str = Form(default="note")):
        owner = _api()._owner(request)
        if not _api()._mem_enabled(owner):
            raise HTTPException(status_code=400,
                                detail="当前身份不支持记忆（请先登录）")
        text = (text or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="内容不能为空")
        if len(text) > _api()._MEM_LEN:
            raise HTTPException(status_code=400,
                                detail=f"单条记忆上限 {_api()._MEM_LEN} 字")
        # MEMORY-20261117-03：单源后只接受显式 note。
        kind = "note"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        mid = uuid.uuid4().hex
        try:
            with _api()._db() as con:
                from .. import memory_recall as _mrec
                _has_v8 = {"valid_from", "confidence"}.issubset(_mrec.user_memory_cols(con))
                if _has_v8:
                    con.execute(
                        "INSERT INTO user_memory(id,owner,kind,text,src_thread,"
                        "created_at,updated_at,valid_from,confidence) VALUES(?,?,?,?,?,?,?,?,?)",
                        (mid, owner, kind, text, None, now, now, now, 1.0))
                else:
                    con.execute(
                        "INSERT INTO user_memory(id,owner,kind,text,src_thread,"
                        "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                        (mid, owner, kind, text, None, now, now))
                _mrec.index_memory_fts(con, mem_id=mid, owner=owner, kind=kind, text=text)
                _mrec.record_history(con, mem_id=mid, owner=owner, op="ADD", new_text=text, created_at=now)
                _api()._memory_evict(con, owner)
        except sqlite3.Error:
            raise HTTPException(status_code=503, detail="记忆暂不可用，请稍后重试")
        # F-P1-04：手动 note 在事务外可选异步向量化（KY_MEM_VEC=0 时直接跳过）
        if _mrec.memory_vec_enabled():
            try:
                _emb_fn = _mrec.make_sidecar_embed_fn()
                if _emb_fn is not None:
                    _raw_v, _v_model = _mrec.normalize_embed_output(
                        _emb_fn(text),
                        default_model=str(getattr(_emb_fn, "last_model", "") or "external"),
                    )
                    _pk = _mrec._pack_norm_vec(_raw_v, dtype=os.environ.get("KY_MEM_VEC_DTYPE", "float16"))
                    if _pk is not None:
                        with _api()._db() as vcon:
                            if _mrec.table_exists(vcon, "user_memory_vec"):
                                _mrec.write_packed_memory_vec(
                                    vcon, mem_id=mid, owner=owner,
                                    blob=_pk[0], dim=_pk[1], model=_v_model, now=now,
                                )
            except Exception:
                pass
        return {"added": True, "id": mid}

    @app.delete("/api/memory/{mid}")
    @limiter.limit(os.environ.get("KAUYAN_MEMORY_WRITE_LIMIT", "30/minute"))
    def memory_delete(mid: str, request: Request):
        """删本人 note，或清 `thread:<id>` 的 thread summary；他人的一律 404。"""
        owner = _api()._owner(request)
        if mid.startswith("thread:"):
            tid = mid[len("thread:"):]
            with _api()._db() as con:
                row = con.execute("SELECT owner FROM threads WHERE thread_id=?",
                                  (tid,)).fetchone()
                if not row or (row[0] or "") != owner:
                    raise HTTPException(status_code=404, detail="记忆不存在")
                con.execute("UPDATE threads SET summary=NULL WHERE thread_id=?",
                            (tid,))
            return {"deleted": mid}
        with _api()._db() as con:
            row = con.execute("SELECT owner, kind FROM user_memory WHERE id=?",
                              (mid,)).fetchone()
            if not row or (row[0] or "") != owner:
                raise HTTPException(status_code=404, detail="记忆不存在")
            from ..memory_service import _has_revoked_col
            from .. import memory_recall as _mrec
            _old_r = con.execute("SELECT text, meta_json FROM user_memory WHERE id=?", (mid,)).fetchone()
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if row[1] == "fact" and _has_revoked_col(con):
                if "valid_to" in _mrec.user_memory_cols(con):
                    con.execute("UPDATE user_memory SET revoked=1, valid_to=?, updated_at=? WHERE id=?", (now, now, mid))
                else:
                    con.execute("UPDATE user_memory SET revoked=1, updated_at=? WHERE id=?", (now, mid))
                _mrec.remove_memory_artifacts(con, [mid], remove_fts=False, remove_vec=True)
            else:
                con.execute("DELETE FROM user_memory WHERE id=?", (mid,))
                _mrec.remove_memory_artifacts(con, [mid], remove_fts=True, remove_vec=True)
            _mrec.record_history(
                con, mem_id=mid, owner=owner, op="REVOKE",
                old_text=str(_old_r[0]) if _old_r else None,
                old_meta=_old_r[1] if _old_r else None,
                created_at=now,
            )
        return {"deleted": mid}

    @app.delete("/api/memory")
    @limiter.limit(os.environ.get("KAUYAN_MEMORY_CLEAR_LIMIT", "10/minute"))
    def memory_clear(request: Request):
        """清空**本人**记忆（note + 旧自动行 + thread summaries；不触他人/会话）。"""
        owner = _api()._owner(request)
        if not _api()._mem_enabled(owner):
            raise HTTPException(status_code=400,
                                detail="当前身份不支持记忆（请先登录）")
        with _api()._db() as con:
            from .. import memory_recall as _mrec
            n = con.execute("DELETE FROM user_memory WHERE owner=?",
                            (owner,)).rowcount
            m = con.execute(
                "UPDATE threads SET summary=NULL WHERE owner=?"
                " AND summary IS NOT NULL", (owner,)).rowcount
            _mrec.clear_owner_memory_artifacts(con, owner)
        return {"cleared": n, "summaries_cleared": m}

    _SURVEY_CAMPAIGN = "2027_launch_v1"
    _SURVEY_REWARD_DAY = 30

    @app.post("/api/feedback/direct")
    @limiter.limit(os.environ.get("KAUYAN_FEEDBACK_LIMIT", "20/minute"))
    def feedback_direct(request: Request, payload: dict):
        """主页独立反馈/纠错直通道（无需 thread_id，自动入 feedback 与 ops.db 工单）。"""
        owner = _api()._owner(request)
        if _api()._no_device(owner):
            raise HTTPException(status_code=403, detail="请携带设备标识（x-client-id）后提交")
        fb_type = str(payload.get("fb_type") or "other").strip()
        if fb_type not in ("data_error", "missing_data", "citation_bad", "feature", "other"):
            raise HTTPException(status_code=400, detail="不支持的反馈类型")
        comment = str(payload.get("comment") or "").strip()
        if len(comment) < 2:
            raise HTTPException(status_code=400, detail="请至少填写 2 个字的反馈说明")
        school = str(payload.get("school") or "").strip()[:80] or None
        mc = str(payload.get("major_code") or "").strip()[:16] or None
        y_raw = str(payload.get("year") or "").strip()
        year = int(y_raw) if y_raw.isdigit() else None
        contact = str(payload.get("contact") or "").strip()[:80]
        full_comment = f"{comment[:320]}" + (f" [联系:{contact}]" if contact else "")
        rating = -1 if fb_type in ("data_error", "missing_data", "citation_bad") else 1
        store_type = "other" if fb_type == "feature" else fb_type
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with _api()._db() as con:
            cur = con.execute(
                "INSERT INTO feedback(ts,thread_id,rating,comment,question,"
                "answer_head,owner,fb_type,school,major_code,year)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (now, "", rating, full_comment[:400], f"[主页反馈:{fb_type}] {(school or '')} {(mc or '')}".strip()[:200],
                 "", owner, store_type, school, mc, year),
            )
            fid = int(cur.lastrowid or 0)
        if fb_type in ("data_error", "missing_data", "citation_bad", "feature"):
            try:
                from .. import ops_events
                ops_events.record_event(
                    None, "user_feedback", f"direct_{fb_type}",
                    route=f"{school or 'homepage'}/{mc or ''}"[:200],
                    payload={
                        "feedback_id": fid,
                        "school": school or "",
                        "major_code": mc or "",
                        "year": year or 0,
                        "fb_type": fb_type,
                        "comment": comment[:140],
                    },
                )
            except Exception:
                pass
        try:
            from .. import telemetry
            _rt = _api()._runtime_target()
            _own = _api()._owner(request)
            telemetry.record_activity(_rt, _own, kind="fb")
            telemetry.bump_event(_rt, "thumb_up" if rating == 1 else "thumb_down", owner=_own)
            if fb_type in ("data_error", "missing_data", "citation_bad"):
                telemetry.bump_event(_rt, "correction_submit", owner=_own)
        except Exception:
            pass
        return {"ok": True, "feedback_id": fid}

    def _effective_daily_limit(con: sqlite3.Connection, owner: str) -> int:
        from .. import limits as _limits
        if owner.startswith("u:"):
            uname = owner[2:].strip().lower()
            try:
                r = con.execute(
                    "SELECT ask_per_day FROM user_limits WHERE username=?", (uname,)
                ).fetchone()
                if r and r[0] is not None:
                    return int(r[0])
                u = con.execute("SELECT role FROM users WHERE username=?", (uname,)).fetchone()
                role = (u[0] if u and u[0] in ("guest", "user", "vip", "admin") else "user")
                tr = con.execute("SELECT ask_per_day FROM tier_limits WHERE tier=?", (role,)).fetchone()
                if tr and tr[0] is not None:
                    return int(tr[0])
            except sqlite3.Error:
                pass
            return 50
        try:
            # 非登录身份与 /api/limits/me 共用 tier_limits 口径，避免问卷页显示 10 而限额页显示 30
            tier, over = _limits._role_override(con, owner)
            if over and over[1] is not None:
                return int(over[1])
            tr = con.execute("SELECT ask_per_day FROM tier_limits WHERE tier=?", (tier,)).fetchone()
            if tr and tr[0] is not None:
                return int(tr[0])
            dft = _limits.DEFAULT_TIERS.get(tier) or _limits.DEFAULT_TIERS.get("ip")
            if dft:
                return int(dft[1])
        except (sqlite3.Error, AttributeError, KeyError, IndexError, TypeError, ValueError):
            pass
        return 10

    def _grant_survey_day_quota(con: sqlite3.Connection, username: str, delta: int) -> int:
        from .. import auth as _auth
        uname = username.strip().lower()
        base = _effective_daily_limit(con, "u:" + uname)
        if base == 0:
            # 无限额度账号（如 admin）绝不降级成 80/天
            return 0
        # 确保 user_limits 行存在时取现有 ask_per_min
        cur_min = None
        try:
            r = con.execute("SELECT ask_per_min FROM user_limits WHERE username=?", (uname,)).fetchone()
            if r:
                cur_min = r[0]
        except sqlite3.Error:
            cur_min = None
        new_day = base + int(delta)
        con.execute(
            "INSERT INTO user_limits(username, ask_per_min, ask_per_day, updated_at) VALUES(?,?,?,?)"
            " ON CONFLICT(username) DO UPDATE SET ask_per_day=excluded.ask_per_day,"
            " updated_at=excluded.updated_at",
            (uname, cur_min, new_day, _auth.now_iso()),
        )
        try:
            _auth.audit(con, uname, "survey.reward", uname, f"+{delta}/day -> {new_day}")
        except sqlite3.Error:
            pass
        return new_day

    @app.get("/api/survey/status")
    def survey_status(request: Request, campaign_id: str = _SURVEY_CAMPAIGN):
        """查询当前用户/设备问卷完成与站内提额领奖状态。"""
        owner = _api()._owner(request)
        cid = (campaign_id or _SURVEY_CAMPAIGN).strip()[:64]
        is_guest = not owner.startswith("u:")
        with _api()._db() as con:
            row = con.execute(
                "SELECT reward_granted, reward_delta, created_at FROM survey_responses"
                " WHERE campaign_id=? AND owner=?",
                (cid, owner),
            ).fetchone()
            ask_per_day = _effective_daily_limit(con, owner)
        return {
            "campaign_id": cid,
            "completed": bool(row),
            "reward_granted": bool(row and row[0]),
            "reward_delta": int(row[1]) if row else _SURVEY_REWARD_DAY,
            "reward_offer_day": _SURVEY_REWARD_DAY,
            "is_guest": is_guest,
            "ask_per_day": ask_per_day,
        }

    @app.post("/api/survey/submit")
    @limiter.limit(os.environ.get("KAUYAN_SURVEY_LIMIT", "10/minute"))
    def survey_submit(request: Request, payload: dict):
        """提交有奖问卷：登录用户原子发 +30 次/日额度（防重复刷奖）；Q5 线索直通 ops.db。"""
        owner = _api()._owner(request)
        if _api()._no_device(owner):
            raise HTTPException(status_code=403, detail="请携带设备标识（x-client-id）后提交")
        cid = str(payload.get("campaign_id") or _SURVEY_CAMPAIGN).strip()[:64]
        if cid != _SURVEY_CAMPAIGN:
            raise HTTPException(status_code=400, detail="问卷活动不存在或已结束")
        answers = payload.get("answers")
        if not isinstance(answers, dict) or not answers.get("q1_stage"):
            raise HTTPException(status_code=400, detail="请至少完成必选题（Q1 当前备考阶段）")
        clean_json = json.dumps(answers, ensure_ascii=False)[:8000]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        is_logged_in = owner.startswith("u:")
        with _api()._db() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                "SELECT id, reward_granted, reward_delta FROM survey_responses"
                " WHERE campaign_id=? AND owner=?",
                (cid, owner),
            ).fetchone()
            if existing:
                cur_day = _effective_daily_limit(con, owner)
                return {
                    "ok": True,
                    "duplicate": True,
                    "reward_granted": bool(existing[1]),
                    "reward_delta": int(existing[2] or _SURVEY_REWARD_DAY),
                    "need_login_to_claim": not is_logged_in and not bool(existing[1]),
                    "ask_per_day": cur_day,
                }
            granted = 0
            delta = 0
            if is_logged_in:
                new_day = _grant_survey_day_quota(con, owner[2:], _SURVEY_REWARD_DAY)
                granted = 1
                delta = _SURVEY_REWARD_DAY
            else:
                new_day = _effective_daily_limit(con, owner)
            con.execute(
                "INSERT INTO survey_responses(campaign_id, owner, payload_json, reward_granted, reward_delta, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (cid, owner, clean_json, granted, delta, now),
            )
        # Q5 数据众包线索直通 ops_inbox
        q5_sch = str(answers.get("q5_school") or "").strip()[:80]
        q5_det = str(answers.get("q5_detail") or "").strip()[:200]
        if q5_sch or q5_det:
            try:
                from .. import ops_events
                ops_events.record_event(
                    None, "user_feedback", "survey_gap_clue",
                    route=f"survey/{q5_sch or 'general'}"[:200],
                    payload={"school": q5_sch, "detail": q5_det, "campaign_id": cid},
                )
            except Exception:
                pass
        return {
            "ok": True,
            "duplicate": False,
            "reward_granted": bool(granted),
            "reward_delta": _SURVEY_REWARD_DAY,
            "need_login_to_claim": not is_logged_in,
            "ask_per_day": new_day,
        }

    @app.post("/api/survey/claim")
    @limiter.limit("10/minute")
    def survey_claim_after_login(request: Request, payload: dict | None = None):
        """游客先填问卷、随后注册登录时，凭已登录 token + device_id 一次性补领 +30 次/日额度（每人每设备限一次）。"""
        owner = _api()._owner(request)
        if not owner.startswith("u:"):
            raise HTTPException(status_code=401, detail="请先注册或登录后领取站内提额奖励")
        cid = str((payload or {}).get("campaign_id") or _SURVEY_CAMPAIGN).strip()[:64]
        if cid != _SURVEY_CAMPAIGN:
            raise HTTPException(status_code=400, detail="问卷活动不存在或已结束")
        raw_dev = str((payload or {}).get("device_id") or "").strip()[:80]
        from .. import guest_session as _gs
        if raw_dev and (_gs.enabled() or (os.environ.get("KAUYAN_ENV") or "").strip().lower() == "prod"):
            tok = _gs.token_from_request(request)
            verified_payload = _gs.verify(tok) if tok else None
            verified_did = (
                verified_payload.get("device_id")
                if isinstance(verified_payload, dict)
                else verified_payload
            )
            bare_dev = raw_dev[2:] if raw_dev.startswith(("d:", "g:")) else raw_dev
            if not verified_did or verified_did != bare_dev:
                raise HTTPException(status_code=403, detail="设备凭证不匹配，请先在当前浏览器完成游客会话验证")
        if raw_dev.startswith(("d:", "g:")):
            dev_candidates = [raw_dev, "g:" + raw_dev[2:], "d:" + raw_dev[2:]]
        elif raw_dev:
            dev_candidates = ["g:" + raw_dev, "d:" + raw_dev]
        else:
            dev_candidates = []
        with _api()._db() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                "SELECT id, reward_granted FROM survey_responses WHERE campaign_id=? AND owner=?",
                (cid, owner),
            ).fetchone()
            if existing and existing[1]:
                return {
                    "ok": True,
                    "already_claimed": True,
                    "reward_granted": True,
                    "ask_per_day": _effective_daily_limit(con, owner),
                }
            guest_row = None
            if not existing:
                for dk in dev_candidates:
                    r = con.execute(
                        "SELECT id, payload_json, reward_granted FROM survey_responses"
                        " WHERE campaign_id=? AND owner=?",
                        (cid, dk),
                    ).fetchone()
                    if r and not r[2]:
                        guest_row = r
                        break
                if guest_row is None:
                    raise HTTPException(status_code=400, detail="请先完成有奖问卷后再领取额度奖励")
            new_day = _grant_survey_day_quota(con, owner[2:], _SURVEY_REWARD_DAY)
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if existing:
                con.execute(
                    "UPDATE survey_responses SET reward_granted=1, reward_delta=? WHERE id=?",
                    (_SURVEY_REWARD_DAY, existing[0]),
                )
            else:
                con.execute(
                    "INSERT INTO survey_responses(campaign_id, owner, payload_json, reward_granted, reward_delta, created_at)"
                    " VALUES(?,?,?,1,?,?)",
                    (cid, owner, guest_row[1], _SURVEY_REWARD_DAY, now),
                )
                con.execute(
                    "UPDATE survey_responses SET reward_granted=1, reward_delta=? WHERE id=?",
                    (_SURVEY_REWARD_DAY, guest_row[0]),
                )
        return {
            "ok": True,
            "already_claimed": False,
            "reward_granted": True,
            "reward_delta": _SURVEY_REWARD_DAY,
            "ask_per_day": new_day,
        }

