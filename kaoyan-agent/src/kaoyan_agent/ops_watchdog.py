"""P1b Watchdog：租约 TTL 与外部巡检（PLAN v3）。

- Worker 通过 claim_run/heartbeat/finish_run 上报租约；
- 外部定时器调用 check_leases，超时 run 标 stuck 并把工单转 blocked（带原因）；
- 所有动作写 ops_audit，禁止静默跳过。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import ops_events, ops_tickets

_log = logging.getLogger("kaoyan.ops-watchdog")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def claim_run(path: Path, ticket_id: str, kind: str,
              *, worker_id: str = "local", lease_min: int = 15) -> dict:
    run_id = "run:" + uuid.uuid4().hex[:16]
    now = _iso(_now())
    lease = _iso(_now() + timedelta(minutes=max(1, min(int(lease_min), 120))))
    con = ops_events._connect_ops_db(path, timeout=5)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        try:
            # 部分唯一索引保证同一工单只有一个 running run（review C4：单飞）。
            con.execute(
                "INSERT INTO ops_run(id,ticket_id,kind,status,worker_id,lease_until,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (run_id, ticket_id, kind[:40], "running", worker_id[:40],
                 lease, now, now))
        except sqlite3.IntegrityError:
            con.rollback()
            return {"ok": False, "run_id": None,
                    "reason": "concurrent_run_active"}
        con.execute("INSERT INTO ops_audit(ts,actor,action,target,detail)"
                    " VALUES(?,?,?,?,?)",
                    (now, worker_id[:40], "run.claim", run_id,
                     f"ticket={ticket_id} lease={lease}"))
        con.commit()
        return {"ok": True, "run_id": run_id, "lease_until": lease}
    finally:
        con.close()


def heartbeat(path: Path, run_id: str, *, lease_min: int = 15) -> dict:
    lease = _iso(_now() + timedelta(minutes=max(1, min(int(lease_min), 120))))
    con = ops_events._connect_ops_db(path, timeout=5)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        cur = con.execute(
            "UPDATE ops_run SET lease_until=?, updated_at=?"
            " WHERE id=? AND status='running'",
            (lease, _iso(_now()), run_id))
        con.commit()
        return {"ok": cur.rowcount == 1, "lease_until": lease}
    finally:
        con.close()


def finish_run(path: Path, run_id: str, status: str,
               *, result: dict | None = None) -> dict:
    if status not in ("completed", "failed", "cancelled", "blocked"):
        raise ValueError("invalid run status")
    con = ops_events._connect_ops_db(path, timeout=5)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        cur = con.execute(
            "UPDATE ops_run SET status=?, result_json=?, updated_at=?"
            " WHERE id=? AND status='running'",
            (status, json.dumps(result or {}, ensure_ascii=False)[:2000],
             _iso(_now()), run_id))
        con.execute("INSERT INTO ops_audit(ts,actor,action,target,detail)"
                    " VALUES(?,?,?,?,?)",
                    (_iso(_now()), "worker", "run.finish", run_id, status))
        con.commit()
        return {"ok": cur.rowcount == 1, "status": status}
    finally:
        con.close()


def check_leases(path: Path, *, now: datetime | None = None) -> dict:
    """外部巡检：超时 run 标 stuck，工单转 blocked（若状态机允许）。"""
    stamp = _iso(now or _now())
    out = []
    # 只读快照先取出，避免持写锁时再开连接调 ticket.transition 造成自锁。
    ro = ops_events.open_ops_db_readonly(path, timeout=5)
    try:
        rows = ro.execute(
            "SELECT id,ticket_id,kind,worker_id,lease_until FROM ops_run"
            " WHERE status='running' AND lease_until < ?", (stamp,)).fetchall()
        healthy = {r[0] for r in ro.execute(
            "SELECT DISTINCT ticket_id FROM ops_run"
            " WHERE status='running' AND lease_until >= ?", (stamp,)).fetchall()}
    finally:
        ro.close()
    for run_id, tid, kind, worker, lease in rows:
        con = ops_events._connect_ops_db(path, timeout=5)
        try:
            con.execute("PRAGMA busy_timeout=5000")
            cur = con.execute(
                "UPDATE ops_run SET status='stuck', updated_at=?"
                " WHERE id=? AND status='running' AND lease_until=?",
                (stamp, run_id, lease))
            if cur.rowcount != 1:        # 快照后 worker 已 finish/续租 → 不误伤
                con.rollback()
                continue
            con.execute("INSERT INTO ops_audit(ts,actor,action,target,detail)"
                        " VALUES(?,?,?,?,?)",
                        (stamp, "watchdog", "run.stuck", run_id,
                         f"run={run_id} ticket={tid} kind={kind} "
                         f"worker={worker}"))
            con.commit()
        finally:
            con.close()
        # 多 run：该工单另有健康租约时不阻塞，但 stuck 仍需可见、可审计。
        if tid in healthy:
            out.append({"run_id": run_id, "ticket_id": tid,
                        "stuck": True, "ticket_blocked": False,
                        "reason": "healthy_run_exists"})
            continue
        try:
            ops_tickets.transition(path, tid, "blocked",
                                   actor="watchdog",
                                   reason=f"lease expired: {run_id}")
            blocked = True
        except ops_tickets.TicketError as exc:
            blocked = False
            _log.info("watchdog ticket transition skipped: %s", exc)
        out.append({"run_id": run_id, "ticket_id": tid,
                    "stuck": True, "ticket_blocked": blocked})
    return {"ok": True, "checked_at": stamp, "stuck": out}
