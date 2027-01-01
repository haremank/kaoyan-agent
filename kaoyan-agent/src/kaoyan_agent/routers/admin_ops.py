"""P0/P1a Ops Inbox 管理台路由（只读事件/工单 + 受审计状态流转）。

只挂到独立 kaoyan-admin（127.0.0.1:8796 / tailscale 8451），主站不注册。
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import Form, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .. import (ops_data_handoff, ops_events, ops_guard, ops_rules,
                ops_tickets, ops_triage, ops_watchdog, ops_worker)


def register_admin_ops_routes(app, db, limiter, require_admin):
    @app.get("/api/admin/ops/events")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def ops_events_list(request: Request, kind: str = "", category: str = "",
                        limit: int = 50, offset: int = 0):
        require_admin(request)
        return ops_events.list_events(ops_events.ops_db_path(), kind=kind,
                                      category=category, limit=limit,
                                      offset=offset)

    @app.get("/api/admin/telemetry/overview")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def admin_telemetry_overview(request: Request, days: int = 14):
        require_admin(request)
        from .. import config, telemetry
        return telemetry.overview(config.runtime_db_path() if hasattr(config, "runtime_db_path") else config.db_path(), days=days)

    @app.get("/api/admin/ops/tickets")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def ops_tickets_list(request: Request, state: str = "", lane: str = "",
                         limit: int = 50, offset: int = 0):
        require_admin(request)
        return ops_tickets.list_tickets(ops_events.ops_db_path(), state=state,
                                        lane=lane, limit=limit, offset=offset)

    @app.get("/api/admin/ops/tickets/{ticket_id}")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def ops_ticket_detail(request: Request, ticket_id: str):
        require_admin(request)
        data = ops_tickets.get_ticket(ops_events.ops_db_path(), ticket_id)
        if not data:
            raise HTTPException(status_code=404, detail="工单不存在")
        return data

    @app.post("/api/admin/ops/tickets/{ticket_id}/transition")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def ops_ticket_transition(request: Request, ticket_id: str,
                              state: str = Form(...),
                              reason: str = Form(default="")):
        actor = require_admin(request)
        try:
            return ops_tickets.transition(
                ops_events.ops_db_path(), ticket_id, state,
                actor=actor, reason=reason)
        except ops_tickets.TicketError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/admin/ops/tickets/{ticket_id}/evidence/collect")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def ops_ticket_collect(request: Request, ticket_id: str):
        require_admin(request)
        if not ops_tickets.get_ticket(ops_events.ops_db_path(), ticket_id):
            raise HTTPException(status_code=404, detail="工单不存在")
        return ops_tickets.collect_local_evidence(ops_events.ops_db_path(),
                                                  ticket_id)

    @app.get("/api/admin/ops/triage/lanes")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def ops_triage_lanes(request: Request):
        require_admin(request)
        return {"lanes": ops_triage.LANES,
                "llm_enabled": ops_triage.llm_enabled(),
                "worker_enabled": os.environ.get("KAUYAN_OPS_WORKER_ENABLED", "0") == "1"}

    @app.post("/api/admin/ops/tickets/{ticket_id}/triage")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def ops_ticket_triage(request: Request, ticket_id: str):
        require_admin(request)
        path = ops_events.ops_db_path()
        detail = ops_tickets.get_ticket(path, ticket_id)
        if not detail:
            raise HTTPException(status_code=404, detail="工单不存在")
        source_id = str(detail["ticket"].get("source_event_id") or "")
        event = ops_events.get_event(path, source_id)
        if not event:
            raise HTTPException(status_code=404, detail="来源事件缺失")
        result = ops_triage.classify_event(event, db_path=path)
        return ops_triage.apply_to_ticket(path, ticket_id, result) | {
            "triage": result}

    @app.post("/api/admin/ops/watchdog/check")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def ops_watchdog_check(request: Request):
        require_admin(request)
        try:
            return ops_watchdog.check_leases(ops_events.ops_db_path())
        except Exception:
            return JSONResponse(status_code=503,
                                content={"detail": "watchdog check unavailable"})

    @app.post("/api/admin/ops/tickets/{ticket_id}/approve-fix")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def ops_approve_fix(request: Request, ticket_id: str):
        actor = require_admin(request)
        try:
            return ops_worker.approve_fix(ops_events.ops_db_path(), ticket_id,
                                          actor=actor)
        except ops_tickets.TicketError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/admin/ops/tickets/{ticket_id}/run-fix")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_RUN_FIX_LIMIT", "2/minute"))
    async def ops_run_fix(request: Request, ticket_id: str,
                          clean_clone: str = Form(...),
                          full_gate: bool = Form(default=False),
                          negative_control: bool = Form(default=False)):
        require_admin(request)
        if os.environ.get("KAUYAN_OPS_WORKER_ENABLED", "0") != "1":
            raise HTTPException(status_code=503, detail="修复执行功能暂未启用")
        try:
            clone_path = Path(clean_clone).resolve(strict=False)
            allowed_root = ops_guard.clone_root().resolve(strict=False)
            if not clone_path.is_relative_to(allowed_root):
                raise HTTPException(status_code=400, detail="clean_clone 超出允许根目录")
            return await run_in_threadpool(
                ops_worker.run_fix, ops_events.ops_db_path(), ticket_id,
                clean_clone=clone_path, full_gate=full_gate,
                negative_control=negative_control)
        except ops_tickets.TicketError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/admin/ops/tickets/{ticket_id}/handoff")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def ops_handoff(request: Request, ticket_id: str):
        actor = require_admin(request)
        try:
            return ops_data_handoff.build_handoff(
                ops_events.ops_db_path(), ticket_id, actor=actor)
        except ops_tickets.TicketError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/admin/ops/tickets/{ticket_id}/preflight")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    async def ops_preflight(request: Request, ticket_id: str):
        actor = require_admin(request)
        try:
            return await run_in_threadpool(
                ops_worker.preflight_worktree,
                ops_events.ops_db_path(), ticket_id, actor=actor)
        except ops_tickets.TicketError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/admin/ops/rules")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def ops_rules_list(request: Request):
        require_admin(request)
        return {"items": ops_rules.list_rules(ops_events.ops_db_path())}

    @app.post("/api/admin/ops/tickets/{ticket_id}/promote-rule")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def ops_promote_rule(request: Request, ticket_id: str):
        actor = require_admin(request)
        try:
            return ops_rules.promote_from_ticket(
                ops_events.ops_db_path(), ticket_id, actor=actor)
        except ops_tickets.TicketError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
