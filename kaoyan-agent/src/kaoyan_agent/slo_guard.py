# -*- coding: utf-8 -*-
"""Enterprise SRE / SLO guardrails (zero heavy dependencies, pure stdlib).

Provides four bounded primitives for single-node / multi-worker production:
1. ``CostBudgetGuard``: daily/monthly LLM cost tracking with optional SQLite
   cross-worker persistence (``BEGIN IMMEDIATE`` atomic upsert + 2s cache),
   80% warning, 100% anonymous load-shedding, and honest ``disabled_no_usage``
   reporting when ``KAUYAN_LLM_USAGE`` is off.
2. ``AlertStateStore``: SQLite-backed alert fingerprint deduplication with
   one-time DDL init, ``BEGIN IMMEDIATE`` race safety, consecutive hysteresis,
   cooldown suppression, and auto-resolve tracking.
3. ``release_identity``: immutable triad ``(git_sha, db_versions, crag_config_sha)``
   cached by file ``(ino, mtime_ns, size)`` with per-path lock against herds.
4. ``check_readiness``: deep ``/api/readyz`` check (table-level DB readability,
   accidental ``onnxruntime`` import guard, cost budget state, pooled emb probe).
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_FP_SHA_CACHE: dict[str, tuple[tuple[int, int, int], str]] = {}
_FP_SHA_LOCK = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()
_EMB_CLIENT: Any = None
_EMB_CLIENT_LOCK = threading.Lock()


def _get_path_lock(key: str) -> threading.Lock:
    with _PATH_LOCKS_GUARD:
        lk = _PATH_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _PATH_LOCKS[key] = lk
        return lk


def _tz8_now() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=8)


def _file_fp(path: Path) -> tuple[int, int, int]:
    try:
        st = path.stat()
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0, -1)


def _fast_file_sha12(path: Path) -> str | None:
    """Fast content hash prefix for small DBs (<=128MB) or sampled hash for large DBs."""
    if not path.is_file():
        return None
    fp = _file_fp(path)
    key = str(path)
    with _FP_SHA_LOCK:
        hit = _FP_SHA_CACHE.get(key)
        if hit is not None and hit[0] == fp:
            return hit[1]
    # Per-path lock prevents thundering-herd parallel hashing of 128MB DBs.
    with _get_path_lock(key):
        with _FP_SHA_LOCK:
            hit = _FP_SHA_CACHE.get(key)
            if hit is not None and hit[0] == fp:
                return hit[1]
        size = fp[2]
        try:
            h = hashlib.sha256()
            if size <= 128 * 1024 * 1024:
                with path.open("rb") as f:
                    while True:
                        chunk = f.read(1024 * 1024)
                        if not chunk:
                            break
                        h.update(chunk)
            else:
                h.update(f"size={size}:mtime={fp[1]}".encode("ascii"))
                with path.open("rb") as f:
                    for off in (0, max(0, size // 2 - 524288), max(0, size - 1048576)):
                        f.seek(off)
                        h.update(f.read(1048576))
            digest = h.hexdigest()[:12]
        except OSError:
            return None
        with _FP_SHA_LOCK:
            if len(_FP_SHA_CACHE) > 64:
                _FP_SHA_CACHE.clear()
            _FP_SHA_CACHE[key] = (fp, digest)
        return digest


def db_version_fingerprint(catalog_path: Path) -> dict[str, str | None]:
    """Return short version fingerprints for the three core read-only SQLite stores."""
    from .config import data_root_dir
    data_dir = data_root_dir(catalog_path)
    fts_v12 = data_dir / "official_docs_v12.fts.db"
    forecast = data_dir / "forecast.db"
    return {
        "catalog": _fast_file_sha12(catalog_path),
        "forecast": _fast_file_sha12(forecast),
        "official_fts": _fast_file_sha12(fts_v12),
    }


def crag_config_sha() -> str:
    """Deterministic SHA12 of active retrieval/CRAG/guardrail runtime knobs."""
    keys = (
        "KY_RERANK",
        "KY_CRAG_GATE",
        "KAUYAN_VEC_BACKEND",
        "KAUYAN_CRAG_LOW",
        "KAUYAN_CRAG_HIGH",
        "KAUYAN_LLM_TTFT_TIMEOUT",
        "KAUYAN_RAG_ALLOW_INPROC_ONNX",
        "KAUYAN_LLM_USAGE",
    )
    payload = {k: os.environ.get(k, "") for k in keys}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def release_identity(catalog_path: Path, git_sha: str | None = None) -> dict[str, Any]:
    """Build immutable release triad for /api/version, /api/readyz, and trace logs."""
    return {
        "git_sha": git_sha,
        "db_versions": db_version_fingerprint(catalog_path),
        "crag_config_sha": crag_config_sha(),
    }


class CostBudgetGuard:
    """Cross-worker daily/monthly LLM cost cap (unit: fen / CNY cents).

    When ``persist_path`` (or ``KAUYAN_EPHEMERAL_DB`` when running multi-worker)
    is available, totals are atomically persisted via ``BEGIN IMMEDIATE`` in
    ``cost_guard_state`` and cached in-process for ``cache_ttl_s`` seconds so
    all 4 workers share a single consistent budget across restarts.
    """

    _DDL = """
    CREATE TABLE IF NOT EXISTS cost_guard_state (
        scope TEXT NOT NULL,
        bucket TEXT NOT NULL,
        fen REAL NOT NULL DEFAULT 0,
        unpriced_tokens INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY (scope, bucket)
    )
    """

    def __init__(self, persist_path: Path | str | None = None, *, cache_ttl_s: float = 2.0) -> None:
        self._lock = threading.Lock()
        self._persist_override = Path(persist_path) if persist_path else None
        self._cache_ttl_s = cache_ttl_s
        self._inited_db: str = ""
        self._cache_at = 0.0
        self._day = _tz8_now().strftime("%Y-%m-%d")
        self._month = self._day[:7]
        self._day_fen = 0.0
        self._month_fen = 0.0
        self._unpriced_tokens = 0

    def _target_db(self) -> Path | None:
        if self._persist_override is not None:
            return self._persist_override
        raw = (os.environ.get("KAUYAN_BUDGET_DB") or os.environ.get("KAUYAN_EPHEMERAL_DB") or "").strip()
        if raw:
            return Path(raw)
        try:
            from . import config as _cfg
            if _cfg.is_split_mode():
                return _cfg.resolve_ephemeral_db()
        except Exception:
            pass
        return None

    def _ensure_table(self, db_path: Path) -> None:
        key = str(db_path)
        if self._inited_db == key and db_path.is_file():
            return
        db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(db_path), timeout=5)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA busy_timeout=5000")
            con.execute(self._DDL)
            con.commit()
            self._inited_db = key
        finally:
            con.close()

    def _roll_locked(self) -> None:
        day = _tz8_now().strftime("%Y-%m-%d")
        month = day[:7]
        if day != self._day:
            self._day = day
            self._day_fen = 0.0
            self._cache_at = 0.0
        if month != self._month:
            self._month = month
            self._month_fen = 0.0
            self._cache_at = 0.0

    @staticmethod
    def _budget_env(name: str) -> float:
        raw = (os.environ.get(name) or "0").strip()
        try:
            return max(0.0, float(raw))
        except ValueError:
            return 0.0

    @staticmethod
    def _usage_enabled() -> bool:
        return (os.environ.get("KAUYAN_LLM_USAGE", "").strip().lower() in ("1", "true", "on", "yes", "auto"))

    @staticmethod
    def _price_for(model: str) -> tuple[float, float] | None:
        raw = os.environ.get("KAUYAN_PRICE_TABLE") or ""
        if not raw:
            return None
        try:
            tbl = json.loads(raw)
        except ValueError:
            return None
        hit = tbl.get(model) or tbl.get("*")
        if not isinstance(hit, (list, tuple)) or len(hit) < 2:
            return None
        try:
            return (float(hit[0]), float(hit[1]))
        except (TypeError, ValueError):
            return None

    def _persist_delta(self, db_path: Path, day: str, month: str, cost: float, unpriced: int) -> None:
        try:
            self._ensure_table(db_path)
            now = time.time()
            con = sqlite3.connect(str(db_path), timeout=5, isolation_level=None)
            try:
                con.execute("PRAGMA busy_timeout=5000")
                con.execute("BEGIN IMMEDIATE")
                for scope, bucket in (("day", day), ("month", month)):
                    con.execute(
                        """
                        INSERT INTO cost_guard_state(scope, bucket, fen, unpriced_tokens, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(scope, bucket) DO UPDATE SET
                            fen = cost_guard_state.fen + excluded.fen,
                            unpriced_tokens = cost_guard_state.unpriced_tokens + excluded.unpriced_tokens,
                            updated_at = excluded.updated_at
                        """,
                        (scope, bucket, cost, unpriced, now),
                    )
                con.execute("COMMIT")
            except Exception:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                con.close()
        except sqlite3.Error:
            # Fail-open: never break live LLM answer flow on budget persistence hiccup.
            pass

    def _refresh_from_db(self, db_path: Path, day: str, month: str) -> tuple[float, float, int] | None:
        if not db_path.is_file():
            return None
        try:
            self._ensure_table(db_path)
            con = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True, timeout=2)
            try:
                rows = con.execute(
                    "SELECT scope, fen, unpriced_tokens FROM cost_guard_state "
                    "WHERE (scope='day' AND bucket=?) OR (scope='month' AND bucket=?)",
                    (day, month),
                ).fetchall()
            finally:
                con.close()
            day_fen = month_fen = 0.0
            unpriced = 0
            for scope, fen, up in rows:
                if scope == "day":
                    day_fen = float(fen or 0.0)
                elif scope == "month":
                    month_fen = float(fen or 0.0)
                    unpriced = int(up or 0)
            return day_fen, month_fen, unpriced
        except sqlite3.Error:
            return None

    def record_usage(self, model: str, usage: dict[str, Any] | None) -> float:
        if not isinstance(usage, dict):
            return 0.0
        pt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        ct = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        if pt <= 0 and ct <= 0:
            return 0.0
        price = self._price_for(model)
        cost = 0.0
        unpriced = 0
        if price is not None:
            # 单一缓存 token 抽取源：兼容 prompt_cache_hit_tokens / cached_tokens / cache_read_input_tokens
            from . import llm as _llm_mod
            cm = _llm_mod.extract_cache_usage(usage)
            cached = max(0, min(int(cm["cached_tokens"]), pt))
            uncached = pt - cached
            cost = ((uncached * price[0]) + (cached * price[0] * 0.2) + (ct * price[1])) / 1000.0
        else:
            unpriced = pt + ct
        with self._lock:
            self._roll_locked()
            day_key, month_key = self._day, self._month
            self._day_fen += cost
            self._month_fen += cost
            self._unpriced_tokens += unpriced
            self._cache_at = 0.0  # force fresh read after write
        db_p = self._target_db()
        if db_p is not None:
            self._persist_delta(db_p, day_key, month_key, cost, unpriced)
        return cost

    def snapshot(self) -> dict[str, Any]:
        day_cap = self._budget_env("KAUYAN_LLM_DAY_BUDGET_FEN")
        month_cap = self._budget_env("KAUYAN_LLM_MONTH_BUDGET_FEN")
        has_cap = (day_cap > 0) or (month_cap > 0)
        usage_on = self._usage_enabled()
        now = time.monotonic()
        with self._lock:
            self._roll_locked()
            day_key, month_key = self._day, self._month
            need_refresh = (now - self._cache_at) >= self._cache_ttl_s
            day_fen, month_fen, unpriced = self._day_fen, self._month_fen, self._unpriced_tokens
        db_p = self._target_db()
        if need_refresh and db_p is not None:
            loaded = self._refresh_from_db(db_p, day_key, month_key)
            if loaded is not None:
                day_fen, month_fen, unpriced = loaded
                with self._lock:
                    self._day_fen, self._month_fen, self._unpriced_tokens = day_fen, month_fen, unpriced
                    self._cache_at = now
        ratios = []
        if day_cap > 0:
            ratios.append(day_fen / day_cap)
        if month_cap > 0:
            ratios.append(month_fen / month_cap)
        max_ratio = max(ratios) if ratios else 0.0
        if has_cap and not usage_on and day_fen == 0.0 and month_fen == 0.0:
            state, code = "disabled_no_usage", -1
        elif max_ratio >= 1.0:
            state, code = "shed_100", 2
        elif max_ratio >= 0.8:
            state, code = "warn_80", 1
        else:
            state, code = "ok", 0
        return {
            "state": state,
            "state_code": code,
            "usage_enabled": usage_on,
            "day": day_key,
            "month": month_key,
            "day_fen": round(day_fen, 4),
            "month_fen": round(month_fen, 4),
            "day_budget_fen": day_cap,
            "month_budget_fen": month_cap,
            "max_ratio": round(max_ratio, 4),
            "unpriced_tokens": unpriced,
        }

    def should_shed_guest(self) -> bool:
        return self.snapshot()["state"] == "shed_100"

    def reset_for_tests(self) -> None:
        with self._lock:
            self._day = _tz8_now().strftime("%Y-%m-%d")
            self._month = self._day[:7]
            self._day_fen = 0.0
            self._month_fen = 0.0
            self._unpriced_tokens = 0
            self._cache_at = 0.0
            self._inited_db = ""


COST_GUARD = CostBudgetGuard()


@dataclass
class AlertDecision:
    notify: bool
    kind: str  # "fire" | "resolved" | "suppressed" | "hysteresis" | "noop"
    fingerprint: str
    count: int


class AlertStateStore:
    """SQLite-backed alert dedup with one-time DDL init and BEGIN IMMEDIATE safety."""

    _DDL = """
    CREATE TABLE IF NOT EXISTS alert_state (
        fingerprint TEXT PRIMARY KEY,
        component TEXT NOT NULL,
        severity TEXT NOT NULL,
        first_seen REAL NOT NULL,
        last_seen REAL NOT NULL,
        last_notified REAL NOT NULL DEFAULT 0,
        count INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 0,
        last_message TEXT NOT NULL DEFAULT '',
        resolved_at REAL
    )
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._inited = False
        self._init_lock = threading.Lock()

    def _ensure_init(self) -> None:
        if self._inited and self.db_path.is_file():
            return
        with self._init_lock:
            if self._inited and self.db_path.is_file():
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(self.db_path), timeout=5)
            try:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("PRAGMA busy_timeout=5000")
                con.execute(self._DDL)
                con.commit()
                self._inited = True
            finally:
                con.close()

    def _connect_tx(self) -> sqlite3.Connection:
        self._ensure_init()
        con = sqlite3.connect(str(self.db_path), timeout=5, isolation_level=None)
        con.execute("PRAGMA busy_timeout=5000")
        return con

    def record_failure(
        self,
        fingerprint: str,
        component: str,
        severity: str,
        message: str,
        *,
        now: float | None = None,
        min_consecutive: int = 2,
        cooldown_s: float = 1800.0,
    ) -> AlertDecision:
        ts = time.time() if now is None else float(now)
        msg = (message or "")[:240]
        con = self._connect_tx()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT first_seen, last_notified, count, active FROM alert_state WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
            if row is None or int(row[3]) == 0:
                new_cnt = 1
                first_seen = ts
                last_notified = 0.0
            else:
                first_seen = float(row[0])
                last_notified = float(row[1])
                new_cnt = int(row[2]) + 1
            should_fire = new_cnt >= max(1, min_consecutive) and (ts - last_notified >= cooldown_s)
            new_notified = ts if should_fire else last_notified
            con.execute(
                """
                INSERT INTO alert_state(
                    fingerprint, component, severity, first_seen, last_seen,
                    last_notified, count, active, last_message, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, NULL)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    component=excluded.component,
                    severity=excluded.severity,
                    first_seen=CASE WHEN alert_state.active=0 THEN excluded.first_seen ELSE alert_state.first_seen END,
                    last_seen=excluded.last_seen,
                    last_notified=excluded.last_notified,
                    count=excluded.count,
                    active=1,
                    last_message=excluded.last_message,
                    resolved_at=NULL
                """,
                (fingerprint, component, severity, first_seen, ts, new_notified, new_cnt, msg),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()
        if should_fire:
            return AlertDecision(True, "fire", fingerprint, new_cnt)
        if new_cnt < max(1, min_consecutive):
            return AlertDecision(False, "hysteresis", fingerprint, new_cnt)
        return AlertDecision(False, "suppressed", fingerprint, new_cnt)

    def record_ok(self, fingerprint: str, *, now: float | None = None) -> AlertDecision:
        ts = time.time() if now is None else float(now)
        con = self._connect_tx()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT active, last_notified, count FROM alert_state WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
            if row is None or int(row[0]) == 0:
                con.execute("COMMIT")
                return AlertDecision(False, "noop", fingerprint, 0)
            was_notified = float(row[1]) > 0.0
            cnt = int(row[2])
            con.execute(
                "UPDATE alert_state SET active=0, count=0, last_seen=?, resolved_at=? WHERE fingerprint=?",
                (ts, ts, fingerprint),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()
        return AlertDecision(was_notified, "resolved" if was_notified else "noop", fingerprint, cnt)


def _check_sqlite_readable(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"ok": False, "error": "missing"}
    try:
        con = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            if row is None:
                return {"ok": False, "error": "empty_schema"}
        finally:
            con.close()
        return {"ok": True}
    except sqlite3.Error as exc:
        return {"ok": False, "error": type(exc).__name__}


def _get_emb_client():
    global _EMB_CLIENT
    if _EMB_CLIENT is None:
        with _EMB_CLIENT_LOCK:
            if _EMB_CLIENT is None:
                import httpx
                _EMB_CLIENT = httpx.Client(timeout=1.5, trust_env=False)
    return _EMB_CLIENT


def check_readiness(
    catalog_path: Path,
    runtime_path: Path,
    ephemeral_path: Path,
    *,
    emb_probe_url: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Deep readiness probe for ``/api/readyz`` (never mutates production DB rows)."""
    cat_check = _check_sqlite_readable(catalog_path)
    rt_check = _check_sqlite_readable(runtime_path) if runtime_path.is_file() else {"ok": True, "note": "absent"}
    eph_check = _check_sqlite_readable(ephemeral_path) if ephemeral_path.is_file() else {"ok": True, "note": "absent"}

    onnx_loaded = "onnxruntime" in sys.modules
    allow_onnx = (os.environ.get("KAUYAN_RAG_ALLOW_INPROC_ONNX", "0").strip().lower() in ("1", "true", "on", "yes"))
    onnx_ok = (not onnx_loaded) or allow_onnx

    emb_check: dict[str, Any] = {"ok": True, "checked": False}
    if emb_probe_url:
        try:
            r = _get_emb_client().get(emb_probe_url)
            emb_check = {"ok": r.status_code < 500, "checked": True, "status": r.status_code}
        except Exception as exc:
            emb_check = {"ok": True, "degraded": True, "checked": True, "error": type(exc).__name__}

    budget = COST_GUARD.snapshot()
    ready = bool(cat_check["ok"] and rt_check["ok"] and eph_check["ok"] and onnx_ok)
    from .config import release_rev_of
    cat_fts = catalog_path.with_name(catalog_path.stem + ".fts.db")
    cat_real = os.path.realpath(str(catalog_path)) if (catalog_path.exists() or catalog_path.is_symlink()) else str(catalog_path)
    fts_real = os.path.realpath(str(cat_fts)) if (cat_fts.exists() or cat_fts.is_symlink()) else str(cat_fts)
    payload = {
        "status": "ready" if ready else "not_ready",
        "checks": {
            "catalog_db": cat_check,
            "runtime_db": rt_check,
            "ephemeral_db": eph_check,
            "onnx_guard": {"ok": onnx_ok, "onnx_loaded": onnx_loaded},
            "embedding": emb_check,
            "llm_budget": {"ok": budget["state"] != "shed_100", "state": budget["state"]},
        },
        "db_versions": db_version_fingerprint(catalog_path),
        "catalog_rev": release_rev_of(cat_real),
        "fts_rev": release_rev_of(fts_real),
        "crag_config_sha": crag_config_sha(),
    }
    return ready, payload
