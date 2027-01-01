"""P1a Ops Inbox 工单层：Fast Path 自动立案、状态机、只读取证（PLAN v3）。

纪律：
- 工单 lives in ops.db；system.db 零写入；source_feedback_id 仅只读引用；
- Fast Path：同指纹同日只立一单；hits > RATE_LIMIT_HITS 不再立案（防刷屏）；
- 状态机禁止跳跃；终态必须给 reason；所有流转写 ops_audit；
- 只读取证仅聚合事件自身、同指纹命中数与缺口热点（只读 runtime DB）；
  git log 等代码侧取证留到 P2 本地 Worker，不在此处执行。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import ops_events, ops_metrics
from .config import resolve_runtime_db

_log = logging.getLogger("kaoyan.ops-tickets")

RATE_LIMIT_HITS = 10
TERMINAL_STATES = {"closed", "duplicate", "wontfix", "blocked"}
_ALLOWED = {
    "new": {"triaged", "duplicate", "wontfix", "blocked"},
    "triaged": {"investigating", "needs_info", "duplicate", "wontfix", "blocked"},
    "needs_info": {"triaged", "investigating", "wontfix", "blocked"},
    "investigating": {"reproduced", "needs_info", "blocked", "wontfix"},
    "reproduced": {"fix_ready", "blocked", "wontfix"},
    "fix_ready": {"pr_open", "blocked", "wontfix"},
    "pr_open": {"verified", "blocked", "wontfix"},
    "verified": {"closed", "blocked"},
}


class TicketError(ValueError):
    """状态流转非法（fail-closed，向上抛给 admin 端点转 400）。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return "tk:" + uuid.uuid4().hex[:16]


def _audit(con: sqlite3.Connection, actor: str, action: str,
           target: str, detail: str) -> None:
    con.execute("INSERT INTO ops_audit(ts,actor,action,target,detail)"
                " VALUES(?,?,?,?,?)", (_now(), ops_events.clean_ops_text(actor, 40),
                                       ops_events.clean_ops_text(action, 40),
                                       ops_events.clean_ops_text(target, 80),
                                       ops_events.clean_ops_text(detail, 300)))


def promote_event(path: Path, event: dict) -> dict:
    """Fast Path：事件→工单。每个非 created 决策都写审计，禁止静默跳过。"""
    result = {"ticket_id": None, "decision": "noop", "reason": ""}
    hits = int(event.get("hits") or 1)
    fp = str(event.get("fingerprint") or "")[:64]
    sample = ops_events.clean_ops_text(event.get("sample_id"), 8)
    source = ops_events.clean_ops_text(event.get("source"), 40)
    kind = ops_events.clean_ops_text(event.get("kind"), 40)
    try:
        con = ops_events._connect_ops_db(path, timeout=5)
        try:
            con.execute("PRAGMA busy_timeout=5000")
            if not event.get("ok"):
                result.update(decision="drop", reason="event_not_written")
                _audit(con, "fastpath", "ticket.promote_skipped", sample,
                       f"drop:event_not_written hits={hits}")
                con.commit()
                return result
            fp = str(event.get("fingerprint") or "")[:64]
            row = con.execute("SELECT id FROM ops_ticket WHERE fingerprint=?",
                              (fp,)).fetchone()
            from . import ops_rules
            probe = f"{fp} {source} {kind} {event.get('route') or ''}"
            matched = ops_rules.match(path, probe)
            if matched and matched.get("action") == "suppress":
                result.update(
                    decision="suppressed",
                    reason=f"rule:{str(matched.get('pattern') or '')[:60]}")
            elif hits > RATE_LIMIT_HITS:
                # 高频：仍回链既用工单，但不新建；决策必须审计。
                if row:
                    con.execute("UPDATE ops_event SET ticket_id=? WHERE id=?",
                                (row[0], event.get("event_id")))
                    result["ticket_id"] = row[0]
                result.update(decision="rate_limited",
                              reason=f"hits={hits}>{RATE_LIMIT_HITS}")
            elif row:
                con.execute("UPDATE ops_event SET ticket_id=? WHERE id=?",
                            (row[0], event.get("event_id")))
                result.update(ticket_id=row[0], decision="duplicate",
                              reason="existing fingerprint")
            else:
                tid = _new_id()
                now = _now()
                kind = ops_events.clean_ops_text(event.get("kind"), 40)
                # PR-5：零 LLM 确定性规则预分诊（覆盖全部 6 通道，不阻塞快路径、零 RCE）
                try:
                    from . import ops_triage as _ot
                    _rc = _ot.rule_classify(_ot._safe_event(event))
                    lane = _rc.get("lane") if _rc.get("lane") in _ot.LANES else "other"
                    if lane == "other":
                        if source == "user_feedback":
                            lane = "data_error"
                        elif kind == "http_5xx":
                            lane = "infra_ops"
                except Exception:
                    if source == "user_feedback":
                        lane = "data_error"
                    elif kind == "http_5xx":
                        lane = "infra_ops"
                    else:
                        lane = "other"
                sfb_id = event.get("source_feedback_id")
                title = (
                    f"[纠错] {ops_events.clean_ops_text(event.get('route') or sample, 80)}"
                    if source == "user_feedback"
                    else f"{kind or 'event'} {sample}"
                )
                con.execute(
                    "INSERT INTO ops_ticket(id,fingerprint,lane,state,title,summary,"
                    "source_event_id,source_feedback_id,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (tid, fp, lane, "new", title,
                     f"auto from event {ops_events.clean_ops_text(event.get('event_id'), 40)}",
                     ops_events.clean_ops_text(event.get("event_id"), 40),
                     str(sfb_id)[:40] if sfb_id else None, now, now))
                con.execute("UPDATE ops_event SET ticket_id=? WHERE id=?",
                            (tid, event.get("event_id")))
                _audit(con, "fastpath", "ticket.create", tid,
                       f"fingerprint={fp} hits={hits}")
                result.update(ticket_id=tid, decision="created", reason="new event")
            if result["decision"] != "created":
                # 5xx 风暴时限流命中只在首轮阈值与每 25 次写一条审计，避免 ops_audit 与写锁放大。
                if result["decision"] != "rate_limited" or hits == RATE_LIMIT_HITS + 1 or hits % 25 == 0:
                    _audit(con, "fastpath", "ticket.promote_skipped", sample,
                           f"{result['decision']}:{result['reason'][:100]} "
                           f"hits={hits} sample={sample}")
            con.commit()
        finally:
            con.close()
    except Exception as exc:
        _log.warning("promote_event skipped: %r", exc)
        result.update(decision="drop", reason=f"error:{type(exc).__name__}")
    # PR-5：新建 data_error 工单自动生成只读 handoff@1 提案（写 ops.db，零碰 system.db）
    if result.get("decision") == "created" and result.get("ticket_id") and source == "user_feedback":
        try:
            detail = get_ticket(path, result["ticket_id"])
            if detail and (detail.get("ticket") or {}).get("lane") == "data_error":
                from . import ops_data_handoff as _odh
                _odh.build_handoff(path, result["ticket_id"], actor="fastpath")
        except Exception:
            pass
    return result


def transition(path: Path, ticket_id: str, to_state: str,
               *, actor: str = "admin", reason: str = "") -> dict:
    """合法状态流转；终态必须 reason；非法即 fail-closed。"""
    reason = ops_events.clean_ops_text(reason, 300)
    actor = ops_events.clean_ops_text(actor, 40)
    if to_state not in _ALLOWED and to_state not in TERMINAL_STATES:
        raise TicketError(f"unknown state: {to_state}")
    if to_state in TERMINAL_STATES and not reason.strip():
        raise TicketError("terminal state requires reason")
    con = ops_events._connect_ops_db(path, timeout=5)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("BEGIN IMMEDIATE")            # C1：读-判-写-审计同一写事务
        row = con.execute("SELECT state FROM ops_ticket WHERE id=?",
                          (ticket_id,)).fetchone()
        if not row:
            con.rollback()
            raise TicketError("ticket not found")
        current = row[0]
        if current in TERMINAL_STATES:
            con.rollback()
            raise TicketError(f"terminal ticket cannot transition: {current}")
        if to_state not in _ALLOWED.get(current, set()):
            con.rollback()
            raise TicketError(f"illegal transition: {current}->{to_state}")
        cur = con.execute(
            "UPDATE ops_ticket SET state=?, terminal_reason=?, updated_at=?"
            " WHERE id=? AND state=?",
            (to_state, reason[:300] if to_state in TERMINAL_STATES else None,
             _now(), ticket_id, current))
        if cur.rowcount != 1:                     # CAS 失败：并发已被别人改走
            con.rollback()
            raise TicketError("concurrent transition lost; retry")
        _audit(con, actor, "ticket.transition", ticket_id,
               f"{current}->{to_state}: {reason[:200]}")
        con.commit()
        return {"ok": True, "from": current, "to": to_state,
                "ticket_id": ticket_id}
    finally:
        con.close()


def append_evidence(path: Path, ticket_id: str, kind: str,
                    *, ref: str = "", excerpt: str = "") -> bool:
    if (str(kind or "").casefold() == "patch"
            and ops_events.contains_sensitive_value(excerpt)):
        return False
    try:
        con = ops_events._connect_ops_db(path, timeout=5)
        try:
            con.execute("PRAGMA busy_timeout=5000")
            con.execute(
                "INSERT INTO ops_evidence(ticket_id,kind,ref,excerpt,created_at)"
                " VALUES(?,?,?,?,?)",
                (ticket_id, ops_events.clean_ops_text(kind, 40),
                 ops_events.clean_ops_text(ref, 200),
                 ops_events.clean_ops_text(excerpt, 2000), _now()))
            con.commit()
            return True
        finally:
            con.close()
    except sqlite3.Error as exc:
        _log.warning("append_evidence skipped: %r", exc)
        return False


def collect_local_evidence(path: Path, ticket_id: str) -> dict:
    """只读取证：事件自身 + 同指纹命中数 + 缺口热点（不碰 git / 生产写）。"""
    items = []
    try:
        con = ops_events.open_ops_db_readonly(path, timeout=5)
        try:
            t = con.execute("SELECT fingerprint FROM ops_ticket WHERE id=?",
                            (ticket_id,)).fetchone()
            if not t:
                return {"ok": False, "items": []}
            rows = con.execute(
                "SELECT id,ts,source,kind,route,status_code,error_class,hits"
                " FROM ops_event WHERE fingerprint=? ORDER BY ts DESC LIMIT 5",
                (t[0],)).fetchall()
            for r in rows:
                excerpt = json.dumps(dict(zip(
                    ("id", "ts", "source", "kind", "route", "status",
                     "error_class", "hits"), r)), ensure_ascii=False)
                items.append({"kind": "event", "ref": str(r[0]),
                              "excerpt": excerpt[:500]})
        finally:
            con.close()
    except sqlite3.Error as exc:
        _log.warning("collect_local_evidence(db) skipped: %r", exc)
    try:
        hotspots = ops_metrics.hotspot_rows(resolve_runtime_db(),
                                            days=7, limit=5)
        for h in hotspots:
            items.append({"kind": "hotspot", "ref": str(h.get("school") or ""),
                          "excerpt": json.dumps(h, ensure_ascii=False)[:500]})
    except Exception as exc:
        _log.warning("collect_local_evidence(hotspot) skipped: %r", exc)
    for it in items:
        append_evidence(path, ticket_id, it["kind"], ref=it["ref"],
                        excerpt=it["excerpt"])
    return {"ok": True, "items": items}


def get_ticket(path: Path, ticket_id: str) -> dict:
    try:
        con = ops_events.open_ops_db_readonly(path, timeout=5)
        try:
            row = con.execute("SELECT * FROM ops_ticket WHERE id=?",
                              (ticket_id,)).fetchone()
            if not row:
                return {}
            cols = [c[1] for c in con.execute("PRAGMA table_info(ops_ticket)")]
            ticket = dict(zip(cols, row))
            ev = [dict(zip(("id", "kind", "ref", "excerpt", "created_at"), r))
                  for r in con.execute(
                      "SELECT id,kind,ref,excerpt,created_at FROM ops_evidence"
                      " WHERE ticket_id=? ORDER BY id", (ticket_id,))]
            audit = [dict(zip(("ts", "actor", "action", "target", "detail"), r))
                     for r in con.execute(
                         "SELECT ts,actor,action,target,detail FROM ops_audit"
                         " WHERE target=? ORDER BY id", (ticket_id,))]
            return {"ticket": ticket, "evidence": ev, "audit": audit}
        finally:
            con.close()
    except sqlite3.Error as exc:
        _log.warning("get_ticket failed: %r", exc)
        return {}


def list_tickets(path: Path, *, state: str = "", lane: str = "",
                 limit: int = 50, offset: int = 0) -> dict:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where, args = [], []
    if state:
        where.append("state=?")
        args.append(state[:40])
    if lane:
        where.append("lane=?")
        args.append(lane[:40])
    cond = (" WHERE " + " AND ".join(where)) if where else ""
    try:
        con = ops_events.open_ops_db_readonly(path, timeout=5)
        try:
            total = con.execute("SELECT COUNT(*) FROM ops_ticket" + cond,
                                args).fetchone()[0]
            rows = con.execute(
                "SELECT id,fingerprint,lane,state,title,owner,sla_due,"
                "terminal_reason,created_at,updated_at FROM ops_ticket" + cond +
                " ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?",
                args + [limit, offset]).fetchall()
        finally:
            con.close()
        cols = ("id", "fingerprint", "lane", "state", "title", "owner",
                "sla_due", "terminal_reason", "created_at", "updated_at")
        return {"total": total, "items": [dict(zip(cols, r)) for r in rows],
                "limit": limit, "offset": offset}
    except sqlite3.Error as exc:
        _log.warning("list_tickets failed: %r", exc)
        return {"total": 0, "items": [], "limit": limit, "offset": offset}
