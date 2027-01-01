# -*- coding: utf-8 -*-
"""S 级脱敏产品埋点（Zero-PII Cohort Digest + Daily Funnel Counters）。

设计原则：
1. 严格零 PII：不存 IP、UA、原始问句、明文邮箱或明文 `owner`；
   使用独立 env `KAUYAN_TELEMETRY_SALT` 做不可逆 `HMAC-SHA256[:16]` 摘要。
2. 自动排除内部测试/探针账号（`u:__*`、`u:canary*`、`u:smoke*`）。
3. 全部 fail-open：观测失败绝不影响业务主链路。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_log = logging.getLogger("kaoyan.telemetry")

ALLOWED_EVENTS = frozenset({
    "query_search",
    "compare_open",
    "ask_complete",
    "brief_card_view",
    "thumb_up",
    "thumb_down",
    "correction_submit",
    "correction_accepted",
    "correction_notified",
    "watchlist_add",
    "survey_completed",
})

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS telemetry_active_days (
        day TEXT NOT NULL,
        actor_digest TEXT NOT NULL,
        cohort_type TEXT NOT NULL,
        is_authed INTEGER NOT NULL DEFAULT 0,
        ask_cnt INTEGER NOT NULL DEFAULT 0,
        read_cnt INTEGER NOT NULL DEFAULT 0,
        fb_cnt INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, actor_digest)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_funnel_daily (
        day TEXT NOT NULL,
        event_name TEXT NOT NULL,
        cnt INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, event_name)
    )
    """,
)


def _tz8_day(offset_days: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8, days=offset_days)).strftime("%Y-%m-%d")


def _salt() -> bytes:
    raw = (os.environ.get("KAUYAN_TELEMETRY_SALT") or os.environ.get("KAUYAN_SECRET") or "").strip()
    return raw.encode("utf-8") if raw else b"kaoyan-telemetry-ephemeral-default"


def is_internal_owner(owner: str | None) -> bool:
    s = str(owner or "").strip().lower()
    if not s:
        return True
    if s.startswith(("u:__", "u:canary", "u:smoke", "u:test_")):
        return True
    return False


def cohort_of(owner: str | None) -> tuple[str, int]:
    s = str(owner or "").strip()
    if s.startswith("u:"):
        return "registered", 1
    if s.startswith("g:"):
        return "signed_guest", 0
    return "anon_device", 0


def actor_digest(owner: str) -> str:
    ctype, _ = cohort_of(owner)
    msg = f"{ctype}:{owner}".encode("utf-8")
    return hmac.new(_salt(), msg, hashlib.sha256).hexdigest()[:16]


def _connect_rw(db_path: str | Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(Path(db_path)), timeout=5)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=3000")
    except sqlite3.Error:
        pass
    return con


def init_schema(db_path: str | Path) -> None:
    con = _connect_rw(db_path)
    try:
        for stmt in _DDL:
            con.execute(stmt)
        con.commit()
    finally:
        con.close()


def record_activity(
    db_path: str | Path,
    owner: str | None,
    *,
    kind: str = "ask",
    day: str | None = None,
) -> bool:
    """记录匿名日活（fail-open）。kind ∈ ask | read | fb。"""
    if is_internal_owner(owner):
        return False
    col = {"ask": "ask_cnt", "read": "read_cnt", "fb": "fb_cnt"}.get(kind)
    if not col:
        return False
    d = day or _tz8_day()
    ctype, is_authed = cohort_of(owner)
    dig = actor_digest(str(owner))
    try:
        con = _connect_rw(db_path)
        try:
            for stmt in _DDL:
                con.execute(stmt)
            con.execute(
                f"INSERT INTO telemetry_active_days(day, actor_digest, cohort_type, is_authed, {col})"
                f" VALUES(?,?,?,?,1)"
                f" ON CONFLICT(day, actor_digest) DO UPDATE SET {col}={col}+1",
                (d, dig, ctype, is_authed),
            )
            con.commit()
        finally:
            con.close()
        return True
    except sqlite3.Error as exc:
        _log.debug("telemetry record_activity skipped: %r", exc)
        return False


def bump_event(
    db_path: str | Path,
    event_name: str,
    *,
    owner: str | None = None,
    day: str | None = None,
) -> bool:
    """记录白名单漏斗事件日计数（fail-open）。"""
    if event_name not in ALLOWED_EVENTS:
        return False
    if owner is not None and is_internal_owner(owner):
        return False
    d = day or _tz8_day()
    try:
        con = _connect_rw(db_path)
        try:
            for stmt in _DDL:
                con.execute(stmt)
            con.execute(
                "INSERT INTO telemetry_funnel_daily(day, event_name, cnt)"
                " VALUES(?,?,1)"
                " ON CONFLICT(day, event_name) DO UPDATE SET cnt=cnt+1",
                (d, event_name),
            )
            con.commit()
        finally:
            con.close()
        return True
    except sqlite3.Error as exc:
        _log.debug("telemetry bump_event skipped: %r", exc)
        return False


def overview(db_path: str | Path, *, days: int = 14) -> dict[str, Any]:
    """只读聚合：DAU/WAU、D1/D7 留存、点赞率与纠错采纳率（零 PII）。"""
    days = max(1, min(90, int(days)))
    start_day = _tz8_day(-(days - 1))
    wau_start = _tz8_day(-6)
    today = _tz8_day(0)
    try:
        p = Path(db_path)
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            dau = int(con.execute(
                "SELECT COUNT(DISTINCT actor_digest) FROM telemetry_active_days WHERE day=?", (today,)
            ).fetchone()[0] or 0)
            wau = int(con.execute(
                "SELECT COUNT(DISTINCT actor_digest) FROM telemetry_active_days WHERE day>=?", (wau_start,)
            ).fetchone()[0] or 0)
            authed_wau = int(con.execute(
                "SELECT COUNT(DISTINCT actor_digest) FROM telemetry_active_days WHERE day>=? AND is_authed=1",
                (wau_start,),
            ).fetchone()[0] or 0)
            funnel_rows = con.execute(
                "SELECT event_name, SUM(cnt) FROM telemetry_funnel_daily WHERE day>=? GROUP BY event_name",
                (start_day,),
            ).fetchall()
            funnel = {str(k): int(v or 0) for k, v in funnel_rows}
            # 简化留存：前 7 天活跃用户在后续日期仍有活跃的比例
            d1_base = {r[0] for r in con.execute(
                "SELECT actor_digest FROM telemetry_active_days WHERE day=?", (_tz8_day(-1),)
            ).fetchall()}
            d1_ret = {r[0] for r in con.execute(
                "SELECT actor_digest FROM telemetry_active_days WHERE day=?", (today,)
            ).fetchall()}
            d1_rate = round(len(d1_base & d1_ret) / len(d1_base), 4) if d1_base else None
            up = funnel.get("thumb_up", 0)
            down = funnel.get("thumb_down", 0)
            corr_sub = funnel.get("correction_submit", 0)
            corr_acc = funnel.get("correction_accepted", 0)
            return {
                "window_days": days,
                "dau": dau,
                "wau": wau,
                "authed_wau": authed_wau,
                "d1_retention": d1_rate,
                "thumb_up_rate": round(up / (up + down), 4) if (up + down) else None,
                "correction_accept_rate": round(corr_acc / corr_sub, 4) if corr_sub else None,
                "funnel": funnel,
            }
        finally:
            con.close()
    except sqlite3.Error:
        return {"window_days": days, "dau": 0, "wau": 0, "authed_wau": 0,
                "d1_retention": None, "thumb_up_rate": None,
                "correction_accept_rate": None, "funnel": {}}
