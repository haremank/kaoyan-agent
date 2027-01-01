"""P3 规则沉淀：wontfix/人工覆盖 → ops_rule（PLAN v3）。"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import ops_events, ops_tickets


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def upsert(path: Path, pattern: str, lane: str = "other",
           action: str = "suppress", note: str = "") -> dict:
    rid = "rule:" + uuid.uuid4().hex[:12]
    con = ops_events._connect_ops_db(path, timeout=5)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        con.execute(
            "INSERT INTO ops_rule(id,pattern,lane,action,note,enabled,created_at)"
            " VALUES(?,?,?,?,?,1,?)"
            " ON CONFLICT(pattern) DO UPDATE SET lane=excluded.lane,"
            " action=excluded.action, note=excluded.note",
            (rid, pattern[:200], lane[:40], action[:40], note[:300], _now()))
        con.commit()
        return {"ok": True, "pattern": pattern[:200]}
    finally:
        con.close()


def match(path: Path, text: str) -> dict | None:
    try:
        con = ops_events.open_ops_db_readonly(path, timeout=5)
        try:
            rows = con.execute(
                "SELECT pattern,lane,action FROM ops_rule WHERE enabled=1"
                ).fetchall()
        finally:
            con.close()
        for pattern, lane, action in rows:
            if pattern and pattern in (text or ""):
                return {"pattern": pattern, "lane": lane, "action": action}
    except sqlite3.Error:
        return None
    return None


def list_rules(path: Path) -> list[dict]:
    try:
        con = ops_events.open_ops_db_readonly(path, timeout=5)
        try:
            rows = con.execute(
                "SELECT id,pattern,lane,action,note,enabled,created_at"
                " FROM ops_rule ORDER BY created_at DESC").fetchall()
        finally:
            con.close()
        cols = ("id", "pattern", "lane", "action", "note", "enabled",
                "created_at")
        return [dict(zip(cols, r)) for r in rows]
    except sqlite3.Error:
        return []


def promote_from_ticket(path: Path, ticket_id: str,
                        *, actor: str = "admin") -> dict:
    """仅 wontfix 终态沉淀 suppress 规则；blocked/duplicate 不固化（review C8）。"""
    detail = ops_tickets.get_ticket(path, ticket_id)
    if not detail:
        raise ops_tickets.TicketError("ticket not found")
    t = detail["ticket"]
    if t["state"] != "wontfix":
        raise ops_tickets.TicketError("only wontfix tickets can become rules")
    if not t.get("terminal_reason"):
        raise ops_tickets.TicketError("terminal reason required")
    pattern = t["fingerprint"]
    action = "suppress"
    out = upsert(path, pattern, t["lane"], action,
                 f"from {ticket_id}: {t['terminal_reason']}")
    con = ops_events._connect_ops_db(path, timeout=5)
    try:
        con.execute("INSERT INTO ops_audit(ts,actor,action,target,detail)"
                    " VALUES(?,?,?,?,?)",
                    (_now(), actor[:40], "ticket.rule", ticket_id,
                     f"pattern={pattern} action={action}"))
        con.commit()
    finally:
        con.close()
    return out | {"ticket_id": ticket_id}
