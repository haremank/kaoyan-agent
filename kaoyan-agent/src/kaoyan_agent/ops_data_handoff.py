"""P3 数据纠错 handoff（PLAN v3）：只产提案，不改 system.db / golden_set。

冻结契约 kaoyan-data/handoff@1：
{ticket_id, school, major_code, year, expected, actual, source_ref,
 provenance_check[], evidence_refs[], created_at}
消费方（kaoyan-data）按该 schema 读取；本模块只写 ops.db 的 ops_evidence。
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import ops_events, ops_guard, ops_metrics, ops_tickets
from .config import resolve_runtime_db

SCHEMA = "kaoyan-data/handoff@1"


def _clean(value, limit: int = 300) -> str:
    """handoff 自由文本统一复用 ops_events.clean_ops_text（单源 PII 打码 + 全量凭据正则）。"""
    text = ops_events.clean_ops_text(value, limit)
    for marker in ops_guard.SECRET_MARKERS:
        text = text.replace(marker, "[REDACTED]")
    return text


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _feedback_row(fid: str) -> dict:
    """只读引用 feedback.id（system.db 零写入）。"""
    if not str(fid or "").strip().isdigit():
        return {}
    try:
        db_path = Path(resolve_runtime_db()).expanduser().resolve(strict=False)
        # 静默副本无 WAL/journal 时用 immutable 只读，避免为读取创建 sidecar；
        # 活跃生产库通常已有 -wal，走 mode=ro 正常读。
        sidecar = any(Path(f"{db_path}{suffix}").exists()
                      for suffix in ("-wal", "-journal"))
        uri = f"{db_path.as_uri()}?{'mode=ro' if sidecar else 'immutable=1'}"
        con = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            row = con.execute(
                "SELECT id,fb_type,school,major_code,year,comment,question"
                " FROM feedback WHERE id=?", (int(fid),)).fetchone()
        finally:
            con.close()
        if not row:
            return {}
        return dict(zip(("id", "fb_type", "school", "major_code", "year",
                         "comment", "question"), row))
    except sqlite3.Error as exc:
        raise ops_tickets.TicketError("feedback read failed") from exc


def build_handoff(path: Path, ticket_id: str, *, actor: str = "admin") -> dict:
    detail = ops_tickets.get_ticket(path, ticket_id)
    if not detail:
        raise ops_tickets.TicketError("ticket not found")
    t = detail["ticket"]
    if t["lane"] != "data_error":
        raise ops_tickets.TicketError("handoff only for data_error lane")
    fb = _feedback_row(t.get("source_feedback_id"))
    evidence = [{"kind": _clean(e.get("kind"), 40), "ref": _clean(e.get("ref"), 80),
                 "excerpt": _clean(e.get("excerpt"))}
                for e in detail.get("evidence", [])]
    payload = {
        "schema": SCHEMA,
        "ticket_id": ticket_id,
        "school": _clean(fb.get("school"), 80),
        "major_code": _clean(fb.get("major_code"), 40),
        "year": fb.get("year"),
        "expected": _clean(fb.get("comment")),
        "actual": _clean(t.get("summary")),
        "source_ref": f"feedback:{fb['id']}" if fb else None,
        "provenance_check": ["evidence_ref", "evidence_url", "checked_at",
                             "cross_source_consistency"],
        "evidence_refs": evidence,
        "created_at": _now(),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    # KY-SEP-P2: Shrink structured fields BEFORE serializing instead of slicing JSON mid-token.
    if len(blob) > 2000:
        trimmed = dict(payload)
        refs = list(trimmed.get("evidence_refs") or [])
        while refs and len(json.dumps({**trimmed, "evidence_refs": refs}, ensure_ascii=False, sort_keys=True)) > 2000:
            refs.pop()
        trimmed["evidence_refs"] = refs
        trimmed["truncated_refs"] = max(0, len(evidence) - len(refs))
        blob = json.dumps(trimmed, ensure_ascii=False, sort_keys=True)
        if len(blob) > 2000:
            trimmed["expected"] = str(trimmed.get("expected") or "")[:120]
            trimmed["actual"] = str(trimmed.get("actual") or "")[:120]
            blob = json.dumps(trimmed, ensure_ascii=False, sort_keys=True)
    if not ops_tickets.append_evidence(path, ticket_id, "handoff",
                                       ref=SCHEMA, excerpt=blob):
        raise ops_tickets.TicketError("handoff evidence write failed")
    con = ops_events._connect_ops_db(path, timeout=5)
    try:
        con.execute("INSERT INTO ops_audit(ts,actor,action,target,detail)"
                    " VALUES(?,?,?,?,?)",
                    (_now(), actor[:40], "ticket.handoff", ticket_id,
                     f"schema={SCHEMA} bytes={len(blob)}"))
        con.commit()
    finally:
        con.close()
    return {"ok": True, "schema": SCHEMA, "ticket_id": ticket_id,
            "payload": payload}
