"""P0 Ops Inbox 事件层（PLAN-KAOYAN-OPS-INBOX-20261207-03）。

职责：统一记录主站 5xx / 运维事件到独立 ops.db，提供只读查询。
纪律：
- 生产 `system.db` 零写入；ops.db 由环境变量 KAUYAN_OPS_DB 指定，默认 <repo>/data/ops.db；
- 所有写入都必须 fail-open：ops.db 不可用时绝不影响问答主链路；
- 不落 owner / IP / 原文；payload 先做密钥键剔除与 PII 打码；
- 同一天同指纹事件合并（hits 计数），避免刷屏。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config as app_config
from . import ops_metrics

_log = logging.getLogger("kaoyan.ops-events")

_DEFAULT_DB = Path(__file__).resolve().parents[2] / "data" / "ops.db"
_SECRET_KEYS = ("token", "secret", "password", "authorization", "cookie",
                "api_key", "apikey")


_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)KAUYAN_[A-Z0-9_]*(?:SECRET|TOKEN|PASS|KEY)\s*[:=]\s*(?:Bearer\s+)?[^\s,;]+|"
    r"(?:API|ACCESS|REFRESH|AUTH)[_-]?(?:KEY|TOKEN|SECRET|PASSWORD)"
    r"\s*[:=]\s*(?:Bearer\s+)?[^\s,;]+|(?i:\btoken|secret|password|authorization|cookie)"
    r"\s*[:=]\s*(?:Bearer\s+)?[^\s,;]+|\bBearer\s+[A-Za-z0-9._~+/-]+=*|"
    r"\bsk-[A-Za-z0-9_-]{20,}\b|\bsk_(?:live|test)_[A-Za-z0-9]{12,}\b|"
    r"\brk_(?:live|test)_[A-Za-z0-9]{12,}\b|"
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|"
    r"\bAIza[0-9A-Za-z_-]{35}\b|\bxox[abposr]-[A-Za-z0-9-]{10,}\b")

_STORM_LOCK = threading.Lock()
_STORM_WINDOW: dict[tuple[str, str], tuple[float, int]] = {}
_STORM_THRESHOLD = 20
_STORM_WINDOW_S = 10.0


def contains_sensitive_value(value: str) -> bool:
    return bool(_SENSITIVE_VALUE_RE.search(str(value or "")))


def clean_ops_text(value, limit: int) -> str:
    text = ops_metrics._mask_pii(str(value or "")[:limit])
    return _SENSITIVE_VALUE_RE.sub("[REDACTED]", text)


def _clean_text(value, limit: int) -> str:
    """标量入库文本统一打码（与 payload 同一隐私保证）。"""
    return clean_ops_text(value, limit)


def _same_file(left: Path, right: Path) -> bool:
    """Detect hard-link aliases that resolve() cannot see."""
    try:
        return left.exists() and right.exists() and os.path.samefile(left, right)
    except OSError:
        return False


def validate_ops_db_path(path: str | Path) -> Path:
    """Reject runtime/catalog databases and unsafe aliases before SQLite open."""
    try:
        resolved = Path(path).expanduser().resolve(strict=False)
        runtime_paths = {
            app_config.db_path(),
            app_config.catalog_db_path(),
            app_config.runtime_db_path(),
            app_config.ephemeral_db_path(),
            app_config.forecast_db_path(),
        }
        if any(resolved == candidate.expanduser().resolve(strict=False)
               or _same_file(resolved, candidate.expanduser().resolve(strict=False))
               for candidate in runtime_paths):
            raise ValueError("ops DB path targets a configured application database")
        name = resolved.name.casefold()
        if (name in {"system.db", "runtime.db", "catalog.db", "ephemeral.db",
                     "forecast.db"}
                or name.endswith((".fts.db", ".panel.db"))):
            raise ValueError("ops DB path targets a protected database file")
        if name.endswith(("-wal", "-shm", "-journal")):
            raise ValueError("ops DB path targets a SQLite sidecar")
        if resolved.suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
            raise ValueError("ops DB path is not a database file")
    except (OSError, RuntimeError) as exc:
        raise ValueError("ops DB path cannot be resolved") from exc
    return resolved


def _connect_ops_db(path: str | Path, *, timeout: float = 5) -> sqlite3.Connection:
    """Open only a validated ops DB path."""
    target = validate_ops_db_path(path)
    return sqlite3.connect(str(target), timeout=timeout)


def ops_db_path() -> Path:
    raw = (os.environ.get("KAUYAN_OPS_DB") or "").strip()
    candidate = Path(raw) if raw else _DEFAULT_DB
    try:
        return validate_ops_db_path(candidate)
    except ValueError as exc:
        _log.warning("ops_db_path rejected configured path: %s", exc)
        return _DEFAULT_DB.resolve()


def open_ops_db_readonly(path: str | Path, *, timeout: float = 5) -> sqlite3.Connection:
    """Open a validated ops DB in SQLite read-only mode."""
    target = validate_ops_db_path(path)
    return sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True, timeout=timeout)


def _tz8_day() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def _sanitize(payload: dict | None) -> str:
    safe: dict[str, str] = {}
    for k, v in (payload or {}).items():
        key = str(k)[:40]
        if any(s in key.lower() for s in _SECRET_KEYS):
            continue
        text = clean_ops_text(v, 200)
        if contains_sensitive_value(key) or contains_sensitive_value(text):
            continue
        safe[key] = text
    return json.dumps(safe, ensure_ascii=False, sort_keys=True)[:1000]


def fingerprint_of(source: str, kind: str, route: str | None,
                   status_code: int | None, error_class: str | None) -> str:
    raw = f"{source}|{kind}|{route or '-'}|{status_code or '-'}|{error_class or '-'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def init_ops_db(path: Path | None = None) -> bool:
    """建表（幂等）。主站 create_app 与 admin create_admin_app 启动时各调一次；
    writer 自带 schema，不依赖另一进程先建表；本身 fail-open。"""
    candidate = Path(path) if path is not None else ops_db_path()
    try:
        p = validate_ops_db_path(candidate)
    except ValueError as exc:
        _log.error("init_ops_db refused unsafe path: %s", exc)
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        con = _connect_ops_db(p, timeout=5)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA busy_timeout=5000")
            con.execute(
                "CREATE TABLE IF NOT EXISTS ops_event("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " ts TEXT NOT NULL, day TEXT NOT NULL,"
                " source TEXT NOT NULL, kind TEXT NOT NULL,"
                " request_id TEXT, route TEXT, status_code INTEGER,"
                " error_class TEXT, fingerprint TEXT NOT NULL,"
                " category TEXT NOT NULL DEFAULT 'other',"
                " severity TEXT NOT NULL DEFAULT 'unknown',"
                " payload_json TEXT NOT NULL DEFAULT '{}',"
                " ticket_id TEXT, hits INTEGER NOT NULL DEFAULT 1,"
                " UNIQUE(day, fingerprint))")
            con.execute("CREATE INDEX IF NOT EXISTS idx_ops_event_day"
                        " ON ops_event(day DESC)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_ops_event_ticket"
                        " ON ops_event(ticket_id)")
            con.execute(
                "CREATE TABLE IF NOT EXISTS ops_ticket("
                " id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,"
                " lane TEXT NOT NULL DEFAULT 'other',"
                " state TEXT NOT NULL DEFAULT 'new',"
                " title TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',"
                " evidence_json TEXT NOT NULL DEFAULT '[]',"
                " root_cause TEXT, fix_plan TEXT, patch_ref TEXT,"
                " owner TEXT, sla_due TEXT, terminal_reason TEXT,"
                " source_event_id TEXT, source_feedback_id TEXT,"
                " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_ops_ticket_state"
                        " ON ops_ticket(state, updated_at DESC)")
            con.execute(
                "CREATE TABLE IF NOT EXISTS ops_evidence("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " ticket_id TEXT NOT NULL, kind TEXT NOT NULL,"
                " ref TEXT, excerpt TEXT, created_at TEXT NOT NULL)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_ops_evidence_ticket"
                        " ON ops_evidence(ticket_id)")
            con.execute(
                "CREATE TABLE IF NOT EXISTS ops_audit("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,"
                " actor TEXT, action TEXT NOT NULL,"
                " target TEXT, detail TEXT)")
            con.execute(
                "CREATE TABLE IF NOT EXISTS ops_run("
                " id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL,"
                " kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'running',"
                " worker_id TEXT, lease_until TEXT, result_json TEXT,"
                " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_ops_run_lease"
                        " ON ops_run(status, lease_until)")
            con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ops_run_single_flight"
                        " ON ops_run(ticket_id) WHERE status='running'")
            con.execute(
                "CREATE TABLE IF NOT EXISTS ops_rule("
                " id TEXT PRIMARY KEY, pattern TEXT NOT NULL UNIQUE,"
                " lane TEXT NOT NULL DEFAULT 'other', action TEXT NOT NULL,"
                " note TEXT, enabled INTEGER NOT NULL DEFAULT 1,"
                " created_at TEXT NOT NULL)")
            con.commit()
        finally:
            con.close()
        return True
    except (OSError, sqlite3.Error) as exc:
        _log.warning("init_ops_db skipped: %r", exc)
        return False


def record_event(path: Path | None, source: str, kind: str,
                 *, request_id: str | None = None, route: str | None = None,
                 status_code: int | None = None, error_class: str | None = None,
                 payload: dict | None = None, promote: bool = True,
                 category: str = "other") -> dict:
    """写一条事件；fail-open。返回 ok / inserted / dedup / fingerprint / sample_id。"""
    fp = fingerprint_of(source, kind, route, status_code, error_class)
    fb_id = payload.get("feedback_id") if isinstance(payload, dict) else None
    result = {"ok": False, "inserted": False, "dedup": False,
              "fingerprint": fp, "sample_id": fp[:8], "event_id": None,
              "source": source[:40], "kind": kind[:40], "route": (route or "")[:200],
              "status_code": status_code, "error_class": (error_class or "")[:80],
              "payload": payload if isinstance(payload, dict) else {},
              "source_feedback_id": str(fb_id) if fb_id else None}
    try:
        candidate = Path(path) if path is not None else ops_db_path()
        p = validate_ops_db_path(candidate)
        now_m = time.monotonic()
        with _STORM_LOCK:
            if len(_STORM_WINDOW) > 512:
                expired = [k for k, v in _STORM_WINDOW.items() if (now_m - v[0]) > _STORM_WINDOW_S]
                for k in expired:
                    _STORM_WINDOW.pop(k, None)
            win = _STORM_WINDOW.get((str(p), fp))
            if win and (now_m - win[0]) <= _STORM_WINDOW_S:
                cnt = win[1] + 1
                _STORM_WINDOW[(str(p), fp)] = (win[0], cnt)
                if cnt > _STORM_THRESHOLD:
                    return result | {"ok": True, "dedup": True, "throttled": True, "hits": cnt}
            else:
                _STORM_WINDOW[(str(p), fp)] = (now_m, 1)
        con = _connect_ops_db(p, timeout=5)
        try:
            con.execute("PRAGMA busy_timeout=5000")
            day = _tz8_day()
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            existed = con.execute(
                "SELECT id, hits FROM ops_event WHERE day=? AND fingerprint=?",
                (day, fp)).fetchone()
            # 单语句原子 upsert：并发 5xx 不会因 UNIQUE 冲突丢事件。
            con.execute(
                "INSERT INTO ops_event(ts,day,source,kind,request_id,route,"
                "status_code,error_class,fingerprint,category,payload_json)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(day,fingerprint) DO UPDATE SET"
                " hits=hits+1, ts=excluded.ts",
                (now, day, _clean_text(source, 40), _clean_text(kind, 40),
                 _clean_text(request_id, 64), _clean_text(route, 200),
                 status_code, _clean_text(error_class, 80), fp,
                 _clean_text(category or "other", 40), _sanitize(payload)))
            row = con.execute(
                "SELECT id, hits FROM ops_event WHERE day=? AND fingerprint=?",
                (day, fp)).fetchone()
            result["dedup"] = existed is not None
            result["inserted"] = existed is None
            result["event_id"] = row[0] if row else None
            result["hits"] = row[1] if row else 1
            con.commit()
            result["ok"] = True
        finally:
            con.close()
    except Exception as exc:                      # fail-open：任何异常都不上抛
        _log.warning("record_event skipped: %r", exc)
    if result["ok"] and promote:
        # P1a：Fast Path 自动立案；失败同样 fail-open，不影响问答主链路。
        try:
            from . import ops_tickets
            decision = ops_tickets.promote_event(p, result)
            result["promotion"] = decision
        except Exception as exc:
            _log.warning("ticket promotion skipped: %r", exc)
            result["promotion"] = {"decision": "drop",
                                   "reason": type(exc).__name__}
    return result


def get_event(path: Path, event_id) -> dict:
    """按 id 只读单条事件（避免 admin 端全表扫描）。"""
    try:
        con = open_ops_db_readonly(path, timeout=5)
        try:
            row = con.execute("SELECT * FROM ops_event WHERE id=?",
                              (int(event_id),)).fetchone()
            if not row:
                return {}
            cols = [c[1] for c in con.execute("PRAGMA table_info(ops_event)")]
            return dict(zip(cols, row))
        finally:
            con.close()
    except (OSError, sqlite3.Error, ValueError):
        return {}


def list_events(path: Path | None, *, kind: str = "", category: str = "",
                limit: int = 50, offset: int = 0) -> dict:
    """只读查询（mode=ro）。失败返回空列表，不影响调用方。"""
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where, args = [], []
    if kind:
        where.append("kind=?")
        args.append(kind[:40])
    if category:
        where.append("category=?")
        args.append(category[:40])
    cond = (" WHERE " + " AND ".join(where)) if where else ""
    try:
        con = open_ops_db_readonly(path, timeout=5)
        try:
            total = con.execute("SELECT COUNT(*) FROM ops_event" + cond,
                                args).fetchone()[0]
            rows = con.execute(
                "SELECT id,ts,day,source,kind,request_id,route,status_code,"
                "error_class,fingerprint,category,severity,payload_json,"
                "ticket_id,hits FROM ops_event" + cond +
                " ORDER BY ts DESC,id DESC LIMIT ? OFFSET ?",
                args + [limit, offset]).fetchall()
        finally:
            con.close()
        cols = ("id", "ts", "day", "source", "kind", "request_id", "route",
                "status_code", "error_class", "fingerprint", "category",
                "severity", "payload_json", "ticket_id", "hits")
        return {"total": total, "items": [dict(zip(cols, r)) for r in rows],
                "limit": limit, "offset": offset}
    except (OSError, sqlite3.Error, ValueError) as exc:
        _log.warning("list_events failed: %r", exc)
        return {"total": 0, "items": [], "limit": limit, "offset": offset}
