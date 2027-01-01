# -*- coding: utf-8 -*-
"""N-01 跨 worker 瞬态状态与背压层（ephemeral.db WAL）。

在 uvicorn --workers 2+ 下替代进程内字典/信号量，统一外置：
1. 幂等锁与缓存（idem_records：替代 _IDEMP / _IDEMP_BUSY）；
2. SSE 任务与帧缓冲（stream_jobs / stream_events：替代 _JOBS / _KEY_RID）；
3. 暂停续写上下文（paused_jobs：替代 _PAUSED_JOBS）；
4. 跨 worker 并发闸门租约（ask_leases：替代进程内 BoundedSemaphore）；
5. slowapi 限流存储（limiter_counters：SqliteLimiterStorage 实现 Storage ABC）；
6. 登录用户名防爆破桶（auth_login_hits：替代 _LOGIN_HITS）；
7. 实体轮次计数（entity_turns：替代 _ENTITY_TURNS）。

全部落瞬态库 ephemeral.db，零触碰 catalog.db / runtime.db；
开关 KAUYAN_CROSS_WORKER_DB=0 可一键回退进程内路径。
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from limits.storage.base import Storage

_LOCAL = threading.local()
_INIT_LOCK = threading.Lock()
_INIT_DONE: set[str] = set()
_CKPT_LOCK = threading.Lock()
_CKPT_PATHS: set[str] = set()
_CKPT_STARTED = False
_CKPT_INTERVAL_S = float(os.environ.get("KAUYAN_EPH_CKPT_INTERVAL_S", "3.0") or "3.0")


def _ensure_bg_checkpoint(path_str: str) -> None:
    """后台非阻塞 PASSIVE checkpoint 守护线程：把 WAL 刷盘移出用户请求线程。"""
    global _CKPT_STARTED
    with _CKPT_LOCK:
        _CKPT_PATHS.add(path_str)
        if _CKPT_STARTED:
            return
        _CKPT_STARTED = True

    def _loop() -> None:
        while True:
            time.sleep(max(0.5, _CKPT_INTERVAL_S))
            with _CKPT_LOCK:
                targets = list(_CKPT_PATHS)
            for p in targets:
                if not Path(p).is_file():
                    continue
                con = None
                try:
                    con = sqlite3.connect(p, timeout=2, isolation_level=None)
                    con.execute("PRAGMA busy_timeout=500")
                    con.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except sqlite3.Error:
                    pass
                finally:
                    if con is not None:
                        try:
                            con.close()
                        except sqlite3.Error:
                            pass

    threading.Thread(target=_loop, name="eph-wal-ckpt", daemon=True).start()

_EPHEMERAL_N01_DDL = """
CREATE TABLE IF NOT EXISTS idem_records(
  owner TEXT NOT NULL,
  idem_key TEXT NOT NULL,
  status TEXT NOT NULL,
  fp TEXT NOT NULL DEFAULT '',
  payload_json TEXT,
  ts REAL NOT NULL,
  PRIMARY KEY (owner, idem_key)
);
CREATE TABLE IF NOT EXISTS stream_jobs(
  rid TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  idem_key TEXT NOT NULL DEFAULT '',
  fp TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL,
  finished_at REAL,
  done INTEGER NOT NULL DEFAULT 0,
  outcome TEXT,
  cancelled INTEGER NOT NULL DEFAULT 0,
  user_cancelled INTEGER NOT NULL DEFAULT 0,
  orphan_at REAL,
  attached INTEGER NOT NULL DEFAULT 0,
  thread_id TEXT NOT NULL DEFAULT '',
  allow_bg INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_stream_jobs_key ON stream_jobs(owner, idem_key);
CREATE INDEX IF NOT EXISTS idx_stream_jobs_owner_active ON stream_jobs(owner, done, cancelled);
CREATE TABLE IF NOT EXISTS stream_events(
  rid TEXT NOT NULL,
  seq INTEGER NOT NULL,
  frame TEXT NOT NULL,
  PRIMARY KEY (rid, seq)
);
CREATE TABLE IF NOT EXISTS paused_jobs(
  owner TEXT NOT NULL,
  rid TEXT NOT NULL,
  data_json TEXT NOT NULL,
  ts REAL NOT NULL,
  claimed_at REAL,
  state TEXT NOT NULL DEFAULT 'pending',
  lease_until REAL,
  cont_rid TEXT,
  PRIMARY KEY (owner, rid)
);
CREATE TABLE IF NOT EXISTS continuation_claims(
  owner TEXT NOT NULL,
  rid TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  lease_until REAL,
  cont_rid TEXT,
  updated_at REAL NOT NULL,
  PRIMARY KEY (owner, rid)
);
CREATE TABLE IF NOT EXISTS ask_leases(
  slot_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  pid INTEGER NOT NULL,
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ask_leases_kind_exp ON ask_leases(kind, expires_at);
CREATE TABLE IF NOT EXISTS auth_login_hits(
  username TEXT NOT NULL,
  ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_auth_login_hits_user_ts ON auth_login_hits(username, ts);
CREATE TABLE IF NOT EXISTS entity_turns(
  owner TEXT PRIMARY KEY,
  turns INTEGER NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS limiter_counters(
  key TEXT PRIMARY KEY,
  count INTEGER NOT NULL,
  expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS l2_retrieval_cache(
  cache_key TEXT PRIMARY KEY,
  tool_name TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  is_negative INTEGER NOT NULL DEFAULT 0,
  stamp TEXT NOT NULL,
  expires_at REAL NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_l2_cache_exp ON l2_retrieval_cache(expires_at);
CREATE TABLE IF NOT EXISTS worker_metrics_counters(
  metric_key TEXT PRIMARY KEY,
  val INTEGER NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS thread_sticky_channels(
  thread_id TEXT PRIMARY KEY,
  channel_name TEXT NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sticky_ch_ts ON thread_sticky_channels(updated_at);
"""


def cross_worker_enabled() -> bool:
    """是否启用 ephemeral.db 跨 worker 状态（显式开关优先）。"""
    v = (os.environ.get("KAUYAN_CROSS_WORKER_DB") or "").strip().lower()
    if v in ("0", "false", "no", "off"):
        return False
    if v in ("1", "true", "yes", "on"):
        return True
    # 生产（KAUYAN_WINDOWS_DB=1）与显式拆分瞬态库（KAUYAN_EPHEMERAL_DB）自动启用
    return bool(os.environ.get("KAUYAN_EPHEMERAL_DB")
                or os.environ.get("KAUYAN_WINDOWS_DB") == "1")


def _init_tables(con: sqlite3.Connection) -> None:
    try:
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    con.executescript(_EPHEMERAL_N01_DDL)
    try:
        con.execute("ALTER TABLE paused_jobs ADD COLUMN claimed_at REAL")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise
    for ddl in (
        "ALTER TABLE paused_jobs ADD COLUMN state TEXT NOT NULL DEFAULT 'pending'",
        "ALTER TABLE paused_jobs ADD COLUMN lease_until REAL",
        "ALTER TABLE paused_jobs ADD COLUMN cont_rid TEXT",
        "ALTER TABLE stream_jobs ADD COLUMN outcome TEXT",
        "ALTER TABLE stream_jobs ADD COLUMN thread_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE stream_jobs ADD COLUMN allow_bg INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise


def close_thread_conns() -> None:
    """释放当前线程缓存的 SQLite 连接（供短生命周期线程池退出前调用）。"""
    conns = getattr(_LOCAL, "conns", None)
    if not isinstance(conns, dict):
        return
    for con in list(conns.values()):
        try:
            con.close()
        except sqlite3.Error:
            pass
    conns.clear()


def suppress_l2_writes(flag: bool) -> None:
    """线程局部开关：并行子查询工作线程内禁写 l2_retrieval_cache，防 WAL 写锁竞争。"""
    _LOCAL.suppress_l2_write = bool(flag)


def _l2_write_suppressed() -> bool:
    return bool(getattr(_LOCAL, "suppress_l2_write", False))


def _conn(path: Path) -> sqlite3.Connection:
    """线程局部复用连接，避免高频开闭 WAL checkpoint。"""
    conns = getattr(_LOCAL, "conns", None)
    if conns is None:
        conns = {}
        _LOCAL.conns = conns
    key = str(path)
    tmp_db = ".pytest_tmp" in key or "pytest-of-" in key
    con = conns.get(key) if not tmp_db else None
    if con is not None:
        try:
            con.execute("SELECT 1")
            return con
        except sqlite3.Error:
            try:
                con.close()
            except sqlite3.Error:
                pass
            conns.pop(key, None)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(key, timeout=10, isolation_level=None)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        con.execute("PRAGMA cache_size=-1000")
        con.execute("PRAGMA mmap_size=0")
        con.execute("PRAGMA temp_store=MEMORY")
        # 禁用请求线程同步 autocheckpoint，统一由后台守护线程每 3s 做非阻塞 PASSIVE checkpoint，
        # 彻底消除高并发写请求撞同步刷盘导致的百毫秒级 max 尾延迟尖刺。
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("PRAGMA journal_size_limit=33554432")
    except sqlite3.Error:
        pass
    jm = str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    con.execute("PRAGMA synchronous=NORMAL" if jm == "wal"
                else "PRAGMA synchronous=FULL")
    if tmp_db or key not in _INIT_DONE:
        with _INIT_LOCK:
            if tmp_db or key not in _INIT_DONE:
                _init_tables(con)
                if jm == "wal":
                    try:
                        con.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    except sqlite3.Error:
                        pass
                if not tmp_db:
                    _INIT_DONE.add(key)
    if not tmp_db:
        conns[key] = con
        _ensure_bg_checkpoint(key)
    return con


def _begin_immediate(con: sqlite3.Connection) -> None:
    """短事务写锁获取：遇瞬时 SQLITE_BUSY/locked 做轻量抖动指数退避（最多 4 次）。"""
    for attempt in range(5):
        try:
            con.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if attempt >= 4 or ("locked" not in msg and "busy" not in msg):
                raise
            time.sleep(0.005 * (2 ** attempt))


# ---------------- 1. 幂等锁与重放缓存 ----------------

def idem_begin(path: Path, owner: str, key: str, busy_ttl: float = 300.0) -> bool:
    if not key:
        return True
    now = time.time()
    con = _conn(path)
    _begin_immediate(con)
    try:
        con.execute(
            "DELETE FROM idem_records WHERE owner=? AND idem_key=?"
            " AND status='busy' AND ts < ?",
            (owner, key, now - busy_ttl),
        )
        row = con.execute(
            "SELECT status FROM idem_records WHERE owner=? AND idem_key=?",
            (owner, key),
        ).fetchone()
        if row and row[0] == "busy":
            con.execute("ROLLBACK")
            return False
        con.execute(
            "INSERT OR REPLACE INTO idem_records"
            "(owner, idem_key, status, fp, payload_json, ts)"
            " VALUES(?, ?, 'busy', '', NULL, ?)",
            (owner, key, now),
        )
        con.execute("COMMIT")
        return True
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def idem_end(path: Path, owner: str, key: str, payload: dict | None,
             fp: str = "", ttl: float = 600.0, max_rows: int = 256) -> None:
    if not key:
        return
    now = time.time()
    con = _conn(path)
    _begin_immediate(con)
    try:
        if payload is not None:
            con.execute(
                "DELETE FROM idem_records WHERE status='done' AND ts < ?",
                (now - ttl,),
            )
            con.execute(
                "INSERT OR REPLACE INTO idem_records"
                "(owner, idem_key, status, fp, payload_json, ts)"
                " VALUES(?, ?, 'done', ?, ?, ?)",
                (owner, key, fp, json.dumps(payload, ensure_ascii=False), now),
            )
            cnt = con.execute("SELECT COUNT(*) FROM idem_records").fetchone()[0]
            if cnt > max_rows:
                con.execute(
                    "DELETE FROM idem_records WHERE rowid IN ("
                    " SELECT rowid FROM idem_records WHERE status='done'"
                    " ORDER BY ts ASC LIMIT ?)",
                    (cnt - max_rows,),
                )
        else:
            con.execute(
                "DELETE FROM idem_records WHERE owner=? AND idem_key=?"
                " AND status='busy'",
                (owner, key),
            )
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def idem_get(path: Path, owner: str, key: str, fp: str,
             ttl: float = 600.0) -> tuple[dict | None, bool]:
    if not key:
        return None, True
    now = time.time()
    con = _conn(path)
    row = con.execute(
        "SELECT status, fp, payload_json, ts FROM idem_records"
        " WHERE owner=? AND idem_key=?",
        (owner, key),
    ).fetchone()
    if not row:
        return None, True
    status, stored_fp, pjson, ts = row
    if status != "done" or not pjson:
        return None, True
    if now - float(ts) > ttl:
        try:
            _begin_immediate(con)
            con.execute(
                "DELETE FROM idem_records WHERE owner=? AND idem_key=? AND status='done'",
                (owner, key),
            )
            con.execute("COMMIT")
        except sqlite3.Error:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        return None, True
    return json.loads(pjson), (stored_fp == fp)


# ---------------- 2. 暂停续写上下文 ----------------

def paused_save(path: Path, owner: str, rid: str, data: dict,
                ttl: float = 1800.0, max_rows: int = 128) -> None:
    now = time.time()
    con = _conn(path)
    _begin_immediate(con)
    try:
        con.execute("DELETE FROM paused_jobs WHERE ts < ? AND state != 'completed'", (now - ttl,))
        con.execute(
            "INSERT OR REPLACE INTO paused_jobs"
            "(owner, rid, data_json, ts, claimed_at, state, lease_until, cont_rid)"
            " VALUES(?, ?, ?, ?, 0, 'pending', 0, '')",
            (owner, rid, json.dumps(data, ensure_ascii=False), now),
        )
        con.execute(
            "INSERT OR REPLACE INTO continuation_claims(owner, rid, state, lease_until, cont_rid, updated_at)"
            " VALUES(?, ?, 'pending', 0, '', ?)",
            (owner, rid, now),
        )
        cnt = con.execute("SELECT COUNT(*) FROM paused_jobs").fetchone()[0]
        if cnt > max_rows:
            con.execute(
                "DELETE FROM paused_jobs WHERE rowid IN ("
                " SELECT rowid FROM paused_jobs ORDER BY ts ASC LIMIT ?)",
                (cnt - max_rows,),
            )
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def paused_get(path: Path, owner: str, rid: str,
               ttl: float = 1800.0) -> dict | None:
    now = time.time()
    con = _conn(path)
    row = con.execute(
        "SELECT data_json, ts FROM paused_jobs WHERE owner=? AND rid=?",
        (owner, rid),
    ).fetchone()
    if not row:
        return None
    if now - float(row[1]) > ttl:
        return None
    return json.loads(row[0])


def paused_state(path: Path, owner: str, rid: str) -> str | None:
    con = _conn(path)
    row = con.execute(
        "SELECT state FROM continuation_claims WHERE owner=? AND rid=?",
        (owner, rid),
    ).fetchone()
    return str(row[0]) if row else None


def paused_claim(path: Path, owner: str, rid: str,
                 ttl: float = 1800.0, lease_ttl: float = 60.0,
                 cont_rid: str = "") -> dict | None:
    """原子领取 paused 上下文；独立 claim 状态不受 paused TTL/淘汰影响。"""
    now = time.time()
    con = _conn(path)
    _begin_immediate(con)
    try:
        claim = con.execute(
            "SELECT state, lease_until, cont_rid FROM continuation_claims WHERE owner=? AND rid=?",
            (owner, rid),
        ).fetchone()
        if claim:
            state, lease_until, old_cont = claim
            if state == "completed":
                con.execute("COMMIT")
                return None
            if state == "running":
                if lease_until and now < float(lease_until):
                    con.execute("COMMIT")
                    return None
                if old_cont:
                    old_job = con.execute(
                        "SELECT done, outcome FROM stream_jobs WHERE rid=?", (old_cont,),
                    ).fetchone()
                    if old_job is not None:
                        if not int(old_job[0]):
                            con.execute("COMMIT")
                            return None
                        if int(old_job[0]) == 1 and old_job[1] == "completed":
                            con.execute(
                                "UPDATE continuation_claims SET state='completed', lease_until=0, updated_at=?"
                                " WHERE owner=? AND rid=?",
                                (now, owner, rid),
                            )
                            con.execute("COMMIT")
                            return None
        row = con.execute(
            "SELECT data_json, ts FROM paused_jobs WHERE owner=? AND rid=?",
            (owner, rid),
        ).fetchone()
        if not row or now - float(row[1]) > ttl:
            con.execute("COMMIT")
            return None
        con.execute(
            "INSERT OR REPLACE INTO continuation_claims"
            "(owner, rid, state, lease_until, cont_rid, updated_at)"
            " VALUES(?, ?, 'running', ?, ?, ?)",
            (owner, rid, now + lease_ttl, cont_rid, now),
        )
        con.execute("COMMIT")
        return json.loads(row[0])
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def paused_renew(path: Path, owner: str, rid: str, cont_rid: str,
                 lease_ttl: float = 60.0) -> bool:
    now = time.time()
    con = _conn(path)
    _begin_immediate(con)
    try:
        cur = con.execute(
            "UPDATE continuation_claims SET lease_until=?, updated_at=?"
            " WHERE owner=? AND rid=? AND state='running' AND cont_rid=?",
            (now + lease_ttl, now, owner, rid, cont_rid),
        )
        con.execute("COMMIT")
        return cur.rowcount > 0
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def paused_finish(path: Path, owner: str, rid: str, cont_rid: str,
                  state: str) -> None:
    if state not in ("completed", "failed"):
        raise ValueError("invalid paused state")
    now = time.time()
    con = _conn(path)
    _begin_immediate(con)
    try:
        con.execute(
            "UPDATE continuation_claims SET state=?, lease_until=0, updated_at=?"
            " WHERE owner=? AND rid=? AND cont_rid=?",
            (state, now, owner, rid, cont_rid),
        )
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


# ---------------- 3. 跨 worker SSE 任务与帧缓冲 ----------------

class DbStreamJob:
    """与 api._StreamJob 同接口的跨进程 SSE 任务代理（生产者/消费者通用）。"""

    PING_INTERVAL = 15.0

    def __init__(self, rid: str, owner: str, eph_path: Path,
                 sse_fmt: Callable[[str, object, str], str],
                 *, orphan_s: float = 20.0, is_producer: bool = True):
        self.rid = rid
        self.owner = owner
        self._path = eph_path
        self._sse_fmt = sse_fmt
        self._orphan_s = orphan_s
        self._is_producer = is_producer
        self.created = time.monotonic()
        self.created_wall = time.time()
        self.finished_at: float | None = None
        self.done = False
        self.outcome: str | None = None
        self.cancelled = False
        self.user_cancelled = False
        self.thread_id = ""
        self.allow_bg = False
        self.cancel_event = threading.Event()
        self.cond = threading.Condition()
        self._seq = 0
        self._watcher = None
        self._watcher_stop = threading.Event()

    def start_watcher(self) -> None:
        """job 注册成功后才启动取消桥接，避免失败请求泄漏 watcher。"""
        if self._is_producer and self._watcher is None:
            self._watcher = threading.Thread(
                target=self._watch_cancel, name=f"stream-watch-{self.rid}", daemon=True)
            self._watcher.start()

    def stop_watcher(self) -> None:
        self._watcher_stop.set()
        if self._watcher is not None:
            self._watcher.join(timeout=1.0)

    def _watch_cancel(self) -> None:
        """跨 worker 取消桥接：持续把 DB cancelled 状态同步到本线程 cancel_event。"""
        while not self.done and not self._watcher_stop.is_set():
            try:
                self.should_stop()
            except Exception:
                return
            self._watcher_stop.wait(0.1)

    def _sync_state(self) -> tuple[bool, bool, bool, float | None, int, bool]:
        con = _conn(self._path)
        row = con.execute(
            "SELECT done, cancelled, user_cancelled, orphan_at, attached, COALESCE(allow_bg, 0)"
            " FROM stream_jobs WHERE rid=?",
            (self.rid,),
        ).fetchone()
        if not row:
            return self.done, self.cancelled, self.user_cancelled, None, 0, self.allow_bg
        done, cancelled, ucancel, orphan_at, attached, allow_bg = (
            bool(row[0]), bool(row[1]), bool(row[2]), row[3], int(row[4] or 0), bool(row[5])
        )
        with self.cond:
            if done:
                self.done = True
            if allow_bg:
                self.allow_bg = True
            if cancelled:
                self.cancelled = True
                if ucancel:
                    self.user_cancelled = True
                self.cancel_event.set()
        return done, cancelled, ucancel, orphan_at, attached, allow_bg

    def mark_bg(self) -> None:
        con = _conn(self._path)
        _begin_immediate(con)
        try:
            con.execute(
                "UPDATE stream_jobs SET allow_bg=1, orphan_at=NULL WHERE rid=?",
                (self.rid,),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        with self.cond:
            self.allow_bg = True

    def cancel(self, *, by_user: bool = True) -> None:
        con = _conn(self._path)
        _begin_immediate(con)
        try:
            con.execute(
                "UPDATE stream_jobs SET cancelled=1,"
                " user_cancelled=CASE WHEN ? THEN 1 ELSE user_cancelled END"
                " WHERE rid=?",
                (1 if by_user else 0, self.rid),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        with self.cond:
            if by_user:
                self.user_cancelled = True
            self.cancelled = True
            self.cancel_event.set()
            self.cond.notify_all()

    def emit(self, event: str, data) -> None:
        with self.cond:
            if self.cancelled and not self.user_cancelled:
                return
            if self.done:
                return
            self._seq += 1
            seq = self._seq
            frame = self._sse_fmt(event, data, eid=f"{self.rid}:{seq}")
        # 先落库再唤醒，保证任何收到 id:<rid>:<seq> 的客户端立即可在另一 worker 续传
        con = _conn(self._path)
        _begin_immediate(con)
        try:
            con.execute(
                "INSERT INTO stream_events(rid, seq, frame) VALUES(?, ?, ?)",
                (self.rid, seq, frame),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        with self.cond:
            self.cond.notify_all()

    def finish(self, outcome: str = "completed") -> None:
        now = time.time()
        con = _conn(self._path)
        _begin_immediate(con)
        try:
            con.execute(
                "UPDATE stream_jobs SET done=1, outcome=?, finished_at=? WHERE rid=?",
                (outcome, now, self.rid),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        with self.cond:
            self.done = True
            self.outcome = outcome
            self.finished_at = time.monotonic()
            self.cond.notify_all()

    def attach(self) -> None:
        con = _conn(self._path)
        _begin_immediate(con)
        try:
            con.execute(
                "UPDATE stream_jobs SET attached=attached+1, orphan_at=NULL WHERE rid=?",
                (self.rid,),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def detach(self) -> None:
        now = time.time()
        con = _conn(self._path)
        _begin_immediate(con)
        try:
            con.execute(
                "UPDATE stream_jobs SET attached=MAX(0, attached-1),"
                " orphan_at=CASE WHEN MAX(0, attached-1)=0 AND done=0 THEN ? ELSE NULL END"
                " WHERE rid=?",
                (now, self.rid),
            )
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def should_stop(self) -> bool:
        done, cancelled, _, orphan_at, attached, allow_bg = self._sync_state()
        if cancelled:
            return True
        if allow_bg:
            return False
        if (orphan_at is not None and attached == 0 and not done
                and time.time() - float(orphan_at) > self._orphan_s):
            con = _conn(self._path)
            _begin_immediate(con)
            try:
                con.execute("UPDATE stream_jobs SET cancelled=1 WHERE rid=?", (self.rid,))
                con.execute("COMMIT")
            except Exception:
                try:
                    con.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            with self.cond:
                self.cancelled = True
                self.cancel_event.set()
            return True
        return False

    def iter_frames(self, after_seq: int = 0):
        self.attach()
        last_out = time.monotonic()
        try:
            seq = max(0, int(after_seq))
            deadline = time.monotonic() + 300.0
            while True:
                con = _conn(self._path)
                rows = con.execute(
                    "SELECT seq, frame FROM stream_events"
                    " WHERE rid=? AND seq > ? ORDER BY seq ASC",
                    (self.rid, seq),
                ).fetchall()
                if rows:
                    for s_no, frame in rows:
                        yield frame
                        seq = int(s_no)
                    last_out = time.monotonic()
                    continue
                done, cancelled, ucancel, _, _, _ = self._sync_state()
                now = time.monotonic()
                if done or (cancelled and not ucancel) or now >= deadline:
                    # 退出前再补读一次防止竞态漏尾帧
                    tail = con.execute(
                        "SELECT seq, frame FROM stream_events"
                        " WHERE rid=? AND seq > ? ORDER BY seq ASC",
                        (self.rid, seq),
                    ).fetchall()
                    for _, frame in tail:
                        yield frame
                    return
                if now - last_out >= self.PING_INTERVAL:
                    yield ": ping\n\n"
                    last_out = now
                if self._is_producer:
                    with self.cond:
                        self.cond.wait(timeout=min(0.1, self.PING_INTERVAL))
                else:
                    time.sleep(0.05)
        finally:
            self.detach()


def _finalize_claims_for_jobs(con: sqlite3.Connection, rids: list[str]) -> None:
    if not rids:
        return
    ph = ",".join("?" for _ in rids)
    rows = con.execute(
        f"SELECT rid, done, outcome FROM stream_jobs WHERE rid IN ({ph})", rids,
    ).fetchall()
    for rid, done, outcome in rows:
        state = "completed" if int(done or 0) == 1 and outcome == "completed" else "failed"
        con.execute(
            "UPDATE continuation_claims SET state=?, lease_until=0, updated_at=?"
            " WHERE cont_rid=? AND state='running'",
            (state, time.time(), rid),
        )


_JOB_PURGE_LOCK = threading.Lock()
_JOB_PURGE_LAST: dict[str, float] = {}


def job_purge(path: Path, now: float | None = None,
              job_ttl: float = 120.0, *, force: bool = False) -> None:
    now = now or time.time()
    pkey = str(path)
    if not force:
        with _JOB_PURGE_LOCK:
            last = _JOB_PURGE_LAST.get(pkey, 0.0)
            if now - last < 10.0:
                return
            _JOB_PURGE_LAST[pkey] = now
    con = _conn(path)
    dead = [
        r[0] for r in con.execute(
            "SELECT rid FROM stream_jobs"
            " WHERE (done=1 AND finished_at IS NOT NULL AND finished_at < ?)"
            " OR (done=0 AND created < ?)",
            (now - job_ttl, now - 300.0),
        ).fetchall()
    ]
    if not dead:
        return
    _begin_immediate(con)
    try:
        ph = ",".join("?" * len(dead))
        _finalize_claims_for_jobs(con, dead)
        con.execute(f"DELETE FROM stream_events WHERE rid IN ({ph})", dead)
        con.execute(f"DELETE FROM stream_jobs WHERE rid IN ({ph})", dead)
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def job_register(path: Path, job: DbStreamJob, owner: str,
                 idem_key: str = "", fp: str = "",
                 job_max: int = 64, thread_id: str = "") -> None:
    now = time.time()
    job_purge(path, now)
    con = _conn(path)
    tid_val = str(thread_id or getattr(job, "thread_id", "") or "")
    _begin_immediate(con)
    try:
        con.execute(
            "INSERT INTO stream_jobs"
            "(rid, owner, idem_key, fp, created, done, cancelled, user_cancelled, attached, thread_id, allow_bg)"
            " VALUES(?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?)",
            (job.rid, owner, idem_key or "", fp or "", now, tid_val, 1 if getattr(job, "allow_bg", False) else 0),
        )
        cnt = con.execute("SELECT COUNT(*) FROM stream_jobs").fetchone()[0]
        if cnt > job_max:
            victims = [
                r[0] for r in con.execute(
                    "SELECT rid FROM stream_jobs ORDER BY done DESC, created ASC LIMIT ?",
                    (cnt - job_max,),
                ).fetchall()
            ]
            if victims:
                ph = ",".join("?" * len(victims))
                _finalize_claims_for_jobs(con, victims)
                con.execute(f"DELETE FROM stream_events WHERE rid IN ({ph})", victims)
                con.execute(f"DELETE FROM stream_jobs WHERE rid IN ({ph})", victims)
        con.execute("COMMIT")
        job.start_watcher()
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def job_get(path: Path, rid: str,
            sse_fmt: Callable[[str, object, str], str]) -> DbStreamJob | None:
    job_purge(path)
    con = _conn(path)
    row = con.execute(
        "SELECT owner, done, outcome, cancelled, user_cancelled, COALESCE(thread_id, ''), COALESCE(allow_bg, 0)"
        " FROM stream_jobs WHERE rid=?",
        (rid,),
    ).fetchone()
    if not row:
        return None
    j = DbStreamJob(rid, str(row[0]), path, sse_fmt, is_producer=False)
    j.done = bool(row[1])
    j.outcome = str(row[2]) if row[2] else None
    j.cancelled = bool(row[3])
    j.user_cancelled = bool(row[4])
    j.thread_id = str(row[5] or "")
    j.allow_bg = bool(row[6])
    return j


def job_list_active(path: Path, owner: str) -> dict[str, str]:
    """返回指定 owner 当前未完成的 {thread_id: rid} 映射（供侧栏与重连显示）。"""
    if not owner:
        return {}
    con = _conn(path)
    now = time.time()
    rows = con.execute(
        "SELECT thread_id, rid FROM stream_jobs"
        " WHERE owner=? AND done=0 AND cancelled=0 AND thread_id != '' AND created >= ?"
        " ORDER BY created DESC",
        (owner, now - 300.0),
    ).fetchall()
    out: dict[str, str] = {}
    for tid, rid in rows:
        t_s = str(tid or "")
        if t_s and t_s not in out:
            out[t_s] = str(rid)
    return out


def job_set_thread(path: Path, rid: str, thread_id: str) -> None:
    if not rid or not thread_id:
        return
    con = _conn(path)
    _begin_immediate(con)
    try:
        con.execute("UPDATE stream_jobs SET thread_id=? WHERE rid=?", (str(thread_id), str(rid)))
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def job_by_key(path: Path, owner: str, key: str, fp: str,
               sse_fmt: Callable[[str, object, str], str]) -> tuple[DbStreamJob | None, bool]:
    if not key:
        return None, True
    job_purge(path)
    con = _conn(path)
    row = con.execute(
        "SELECT rid, fp FROM stream_jobs WHERE owner=? AND idem_key=?"
        " ORDER BY created DESC LIMIT 1",
        (owner, key),
    ).fetchone()
    if not row:
        return None, True
    j = job_get(path, str(row[0]), sse_fmt)
    return j, (j is not None and str(row[1]) == fp)


# ---------------- 4. 跨 worker AskGate 租约 ----------------

class DbGateBackend:
    """ephemeral.db 租约后端：保证多 worker 下 AskGate 总并发与深槽上限严格受控。"""

    def __init__(self, path: Path, *, lease_ttl: float = 300.0):
        self.path = path
        self.lease_ttl = lease_ttl
        self.pid = os.getpid()
        self._last_prune = 0.0
        self._prune_lock = threading.Lock()

    def _prune(self, con: sqlite3.Connection, now: float, *, force: bool = False) -> None:
        if not force:
            with self._prune_lock:
                if now - self._last_prune < 10.0:
                    return
                self._last_prune = now
        con.execute("DELETE FROM ask_leases WHERE expires_at < ?", (now,))

    def try_acquire(self, kind: str, cap: int) -> str | None:
        if cap <= 0:
            return None
        now = time.time()
        sid = uuid.uuid4().hex
        con = _conn(self.path)
        _begin_immediate(con)
        try:
            self._prune(con, now)
            cnt = con.execute(
                "SELECT COUNT(*) FROM ask_leases WHERE kind=?", (kind,)
            ).fetchone()[0]
            if int(cnt) >= cap:
                # 仅在满载时强制清一次过期租约，平时免写锁开销且死 worker 租约秒级回收
                self._prune(con, now, force=True)
                cnt = con.execute(
                    "SELECT COUNT(*) FROM ask_leases WHERE kind=?", (kind,)
                ).fetchone()[0]
                if int(cnt) >= cap:
                    con.execute("ROLLBACK")
                    return None
            con.execute(
                "INSERT INTO ask_leases(slot_id, kind, pid, created_at, expires_at)"
                " VALUES(?, ?, ?, ?, ?)",
                (sid, kind, self.pid, now, now + self.lease_ttl),
            )
            con.execute("COMMIT")
            return sid
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def renew(self, slot_id: str | None) -> bool:
        """Extend a live lease so long answers keep the guest slot."""
        if not slot_id:
            return False
        now = time.time()
        con = _conn(self.path)
        _begin_immediate(con)
        try:
            cur = con.execute(
                "UPDATE ask_leases SET expires_at=? WHERE slot_id=?",
                (now + self.lease_ttl, slot_id),
            )
            con.execute("COMMIT")
            return cur.rowcount > 0
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def renew_many(self, slot_ids: list[str]) -> int:
        """Extend multiple live leases in a single transaction."""
        ids = [s for s in slot_ids if s]
        if not ids:
            return 0
        now = time.time()
        con = _conn(self.path)
        _begin_immediate(con)
        try:
            ph = ",".join("?" for _ in ids)
            cur = con.execute(
                f"UPDATE ask_leases SET expires_at=? WHERE slot_id IN ({ph})",
                [now + self.lease_ttl, *ids],
            )
            con.execute("COMMIT")
            return int(cur.rowcount)
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def release(self, slot_id: str | None) -> None:
        if not slot_id:
            return
        con = _conn(self.path)
        _begin_immediate(con)
        try:
            con.execute("DELETE FROM ask_leases WHERE slot_id=?", (slot_id,))
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def enter_wait(self) -> str:
        now = time.time()
        wid = "w-" + uuid.uuid4().hex
        con = _conn(self.path)
        _begin_immediate(con)
        try:
            self._prune(con, now)
            con.execute(
                "INSERT INTO ask_leases(slot_id, kind, pid, created_at, expires_at)"
                " VALUES(?, 'wait', ?, ?, ?)",
                (wid, self.pid, now, now + self.lease_ttl),
            )
            con.execute("COMMIT")
            return wid
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def wait_count(self) -> int:
        now = time.time()
        con = _conn(self.path)
        return int(con.execute(
            "SELECT COUNT(*) FROM ask_leases WHERE kind='wait' AND expires_at >= ?",
            (now,),
        ).fetchone()[0])

    def active_count(self, kind: str = "main") -> int:
        now = time.time()
        con = _conn(self.path)
        return int(con.execute(
            "SELECT COUNT(*) FROM ask_leases WHERE kind=? AND expires_at >= ?",
            (kind, now),
        ).fetchone()[0])


# ---------------- 5. 登录桶 & 实体轮次 ----------------

def login_bucket_ok(path: Path, username: str, limit: int = 5,
                    window: float = 60.0) -> bool:
    now = time.time()
    key = (username or "")[:64].lower()
    con = _conn(path)
    _begin_immediate(con)
    try:
        con.execute("DELETE FROM auth_login_hits WHERE ts <= ?", (now - window,))
        cnt = con.execute(
            "SELECT COUNT(*) FROM auth_login_hits WHERE username=? AND ts > ?",
            (key, now - window),
        ).fetchone()[0]
        if int(cnt) >= limit:
            con.execute("COMMIT")
            return False
        con.execute(
            "INSERT INTO auth_login_hits(username, ts) VALUES(?, ?)",
            (key, now),
        )
        con.execute("COMMIT")
        return True
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def entity_turns_get(path: Path, owner: str) -> int:
    con = _conn(path)
    row = con.execute(
        "SELECT turns FROM entity_turns WHERE owner=?", (owner or "",)
    ).fetchone()
    return int(row[0]) if row else 0


def entity_turns_inc(path: Path, owner: str, max_rows: int = 500) -> int:
    now = time.time()
    key = owner or ""
    con = _conn(path)
    _begin_immediate(con)
    try:
        con.execute(
            "INSERT INTO entity_turns(owner, turns, updated_at) VALUES(?, 1, ?)"
            " ON CONFLICT(owner) DO UPDATE SET turns=turns+1, updated_at=excluded.updated_at",
            (key, now),
        )
        val = int(con.execute(
            "SELECT turns FROM entity_turns WHERE owner=?", (key,)
        ).fetchone()[0])
        cnt = con.execute("SELECT COUNT(*) FROM entity_turns").fetchone()[0]
        if cnt > max_rows:
            con.execute(
                "DELETE FROM entity_turns WHERE owner IN ("
                " SELECT owner FROM entity_turns WHERE owner != ?"
                " ORDER BY updated_at ASC LIMIT ?)",
                (key, cnt - max_rows),
            )
        con.execute("COMMIT")
        return val
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


# ---------------- 6. slowapi Storage (ephemeral.db) ----------------

class SqliteLimiterStorage(Storage):
    """基于 ephemeral.db 的 slowapi FixedWindow 存储，消除双 worker 限流翻倍。"""

    STORAGE_SCHEME = ["sqlite-eph"]

    def __init__(self, path_fn: Callable[[], Path], uri: str | None = None,
                 wrap_exceptions: bool = False, **_):
        self._path_fn = path_fn
        super().__init__(uri or "sqlite-eph://", wrap_exceptions=wrap_exceptions)

    @property
    def base_exceptions(self):
        return (sqlite3.Error,)

    def incr(self, key: str, expiry: float, amount: int = 1) -> int:
        now = time.time()
        con = _conn(self._path_fn())
        _begin_immediate(con)
        try:
            row = con.execute(
                "SELECT count, expires_at FROM limiter_counters WHERE key=?",
                (key,),
            ).fetchone()
            if not row or float(row[1]) <= now:
                new_val = int(amount)
                exp = now + float(expiry)
            else:
                new_val = int(row[0]) + int(amount)
                exp = float(row[1])
            con.execute(
                "INSERT INTO limiter_counters(key, count, expires_at)"
                " VALUES(?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET"
                " count=excluded.count, expires_at=excluded.expires_at",
                (key, new_val, exp),
            )
            _maybe_prune_in_tx(con, now)
            con.execute("COMMIT")
            return new_val
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def get(self, key: str) -> int:
        now = time.time()
        con = _conn(self._path_fn())
        row = con.execute(
            "SELECT count, expires_at FROM limiter_counters WHERE key=?", (key,)
        ).fetchone()
        if not row or float(row[1]) <= now:
            return 0
        return int(row[0])

    def get_expiry(self, key: str) -> float:
        now = time.time()
        con = _conn(self._path_fn())
        row = con.execute(
            "SELECT expires_at FROM limiter_counters WHERE key=?", (key,)
        ).fetchone()
        if not row or float(row[0]) <= now:
            return now
        return float(row[0])

    def clear(self, key: str) -> None:
        con = _conn(self._path_fn())
        _begin_immediate(con)
        try:
            con.execute("DELETE FROM limiter_counters WHERE key=?", (key,))
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def reset(self) -> int | None:
        con = _conn(self._path_fn())
        _begin_immediate(con)
        try:
            cur = con.execute("DELETE FROM limiter_counters")
            n = cur.rowcount
            con.execute("COMMIT")
            return n
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    def check(self) -> bool:
        try:
            _conn(self._path_fn()).execute("SELECT 1")
            return True
        except sqlite3.Error:
            return False


# ============ N-02：纯检索/工具层 L2 跨 worker 缓存与安全短负缓存 ============
_MAX_NEGATIVE_TTL_S = 1800.0


def l2_cache_enabled() -> bool:
    """`KY_L2_CACHE=1` 启用工具层 L2 缓存；默认 0。"""
    return os.environ.get("KY_L2_CACHE", "0").strip().lower() in ("1", "true", "on")


def build_retrieval_cache_key(
    *,
    tool_name: str,
    school: str = "",
    major_code: str = "",
    year: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    study_mode: str = "",
    subject_scheme: str = "",
    doc_type: str = "",
    norm_query: str = "",
    rerank_flag: bool = False,
    rerank_mode: str = "none",
    parent_expand: bool = False,
    limit: int = 4,
    stage1_k: int = 24,
    catalog_mtime: float = 0.0,
    fts_mtime: float = 0.0,
) -> str:
    """全维度隔离键：严禁混用学习方式/制式/索引版本/返回上限/精排模式。"""
    raw = json.dumps({
        "tool": str(tool_name),
        "school": str(school or ""),
        "major_code": str(major_code or ""),
        "year": year,
        "yf": year_from,
        "yt": year_to,
        "study_mode": str(study_mode or ""),
        "subject_scheme": str(subject_scheme or ""),
        "doc_type": str(doc_type or ""),
        "q": str(norm_query or ""),
        "rerank": bool(rerank_flag),
        "rerank_mode": str(rerank_mode or "none"),
        "parent_expand": bool(parent_expand),
        "limit": int(limit or 4),
        "stage1_k": int(stage1_k or 24),
        "cat": round(float(catalog_mtime or 0.0), 3),
        "fts": round(float(fts_mtime or 0.0), 3),
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _resolve_cache_path(path: Path | None) -> Path:
    if path is not None:
        return Path(path)
    from . import config
    return config.ephemeral_db_path()


def l2_cache_get(cache_key: str, *, stamp: str, path: Path | None = None) -> dict | None:
    if not l2_cache_enabled() or not cache_key or not stamp:
        return None
    try:
        con = _conn(_resolve_cache_path(path))
        now = time.time()
        row = con.execute(
            "SELECT payload_json, stamp, expires_at FROM l2_retrieval_cache"
            " WHERE cache_key=?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None
        payload_json, ent_stamp, exp = row[0], str(row[1]), float(row[2])
        if ent_stamp != str(stamp) or exp <= now:
            return None
        return json.loads(payload_json)
    except Exception:
        return None


# ---------------- 7. 高频表周期性批量过期清理 (GEMINI-F11) ----------------

_PRUNE_LOCK = threading.Lock()
_PRUNE_STATE = {"last": 0.0, "writes": 0}


def _prune_tables_in_tx(con: sqlite3.Connection, now: float, *,
                        max_batch: int = 500, claim_ttl: float = 86400.0) -> dict[str, int]:
    """在既有写事务内分批清理过期瞬态行（单批封顶，防长写锁）。"""
    counts: dict[str, int] = {}
    lim = max(1, int(max_batch))
    c1 = con.execute(
        "DELETE FROM limiter_counters WHERE key IN ("
        " SELECT key FROM limiter_counters WHERE expires_at <= ? LIMIT ?)",
        (now, lim),
    ).rowcount
    counts["limiter_counters"] = max(0, int(c1))
    c2 = con.execute(
        "DELETE FROM l2_retrieval_cache WHERE cache_key IN ("
        " SELECT cache_key FROM l2_retrieval_cache WHERE expires_at <= ? LIMIT ?)",
        (now, lim),
    ).rowcount
    counts["l2_retrieval_cache"] = max(0, int(c2))
    cutoff = now - float(claim_ttl)
    c3 = con.execute(
        "DELETE FROM continuation_claims WHERE rowid IN ("
        " SELECT rowid FROM continuation_claims"
        " WHERE state != 'running' AND updated_at < ? LIMIT ?)",
        (cutoff, lim),
    ).rowcount
    counts["continuation_claims"] = max(0, int(c3))
    c4 = con.execute(
        "DELETE FROM paused_jobs WHERE rowid IN ("
        " SELECT rowid FROM paused_jobs"
        " WHERE state = 'completed' AND ts < ? LIMIT ?)",
        (cutoff, lim),
    ).rowcount
    counts["paused_jobs_completed"] = max(0, int(c4))
    try:
        c5 = con.execute(
            "DELETE FROM captcha_used WHERE challenge IN ("
            " SELECT challenge FROM captcha_used WHERE expires_at < ? LIMIT ?)",
            (now, lim),
        ).rowcount
        counts["captcha_used"] = max(0, int(c5))
    except sqlite3.OperationalError:
        counts["captcha_used"] = 0
    return counts


def _maybe_prune_in_tx(con: sqlite3.Connection, now: float) -> None:
    with _PRUNE_LOCK:
        _PRUNE_STATE["writes"] += 1
        if now - _PRUNE_STATE["last"] < 60.0 and _PRUNE_STATE["writes"] < 200:
            return
        _PRUNE_STATE["last"] = now
        _PRUNE_STATE["writes"] = 0
    try:
        _prune_tables_in_tx(con, now)
    except sqlite3.Error:
        pass


def prune_ephemeral(path: Path, *, max_batch: int = 500,
                    claim_ttl: float = 86400.0, now: float | None = None) -> dict[str, int]:
    """显式触发一次分批 TTL 清理（测试与周期巡检入口）。"""
    ts = float(now if now is not None else time.time())
    con = _conn(path)
    _begin_immediate(con)
    try:
        counts = _prune_tables_in_tx(con, ts, max_batch=max_batch, claim_ttl=claim_ttl)
        con.execute("COMMIT")
        return counts
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def l2_cache_put(
    cache_key: str,
    *,
    tool_name: str,
    payload: dict,
    stamp: str,
    is_negative: bool = False,
    ttl_s: float = 3600.0,
    db_ok: bool = True,
    degraded: bool = False,
    path: Path | None = None,
) -> bool:
    """仅写确定性只读结果；故障/降级/超时空结果禁入负缓存；负缓存封顶 <=30m。"""
    if not l2_cache_enabled() or _l2_write_suppressed() or not cache_key or not stamp:
        return False
    if not db_ok or degraded:
        return False
    eff_ttl = min(float(ttl_s), _MAX_NEGATIVE_TTL_S) if is_negative else float(ttl_s)
    if eff_ttl <= 0:
        return False
    try:
        con = _conn(_resolve_cache_path(path))
        now = time.time()
        blob = json.dumps(payload, ensure_ascii=False, default=str)
        _begin_immediate(con)
        try:
            con.execute(
                "INSERT OR REPLACE INTO l2_retrieval_cache"
                "(cache_key, tool_name, payload_json, is_negative, stamp, expires_at, created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (cache_key, str(tool_name), blob, 1 if is_negative else 0,
                 str(stamp), now + eff_ttl, now),
            )
            _maybe_prune_in_tx(con, now)
            con.execute("COMMIT")
            return True
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return False
    except Exception:
        return False


_METRICS_BUF_LOCK = threading.Lock()
_METRICS_BUF: dict[str, dict[str, int]] = {}
_METRICS_FLUSH_STARTED = False
_METRICS_FLUSH_INTERVAL_S = float(os.environ.get("KAUYAN_METRICS_FLUSH_INTERVAL_S", "1.5") or "1.5")
_METRICS_BUF_CAP = 1024


def _flush_metrics_target(path_str: str) -> bool:
    """原子交换并刷写单个目标库的内存计数器增量；失败时有界回填防止静默丢计数。"""
    with _METRICS_BUF_LOCK:
        pending = _METRICS_BUF.pop(path_str, None)
    if not pending:
        return True
    items = [(str(k)[:120], int(v)) for k, v in pending.items() if v]
    if not items:
        return True
    try:
        con = _conn(Path(path_str))
        now = time.time()
        _begin_immediate(con)
        try:
            con.executemany(
                "INSERT INTO worker_metrics_counters(metric_key, val, updated_at)"
                " VALUES(?, ?, ?)"
                " ON CONFLICT(metric_key) DO UPDATE SET"
                " val = worker_metrics_counters.val + excluded.val,"
                " updated_at = excluded.updated_at",
                [(k, v, now) for k, v in items],
            )
            con.execute("COMMIT")
            return True
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    except Exception:
        with _METRICS_BUF_LOCK:
            dst = _METRICS_BUF.setdefault(path_str, {})
            for k, v in items:
                if len(dst) >= _METRICS_BUF_CAP and k not in dst:
                    break
                dst[k] = dst.get(k, 0) + v
        return False


def flush_metrics_buffer(path: Path | None = None) -> bool:
    """立即刷写内存增量缓冲（供 /api/metrics 抓取前与进程退出时调用）。"""
    if path is not None:
        return _flush_metrics_target(str(Path(path)))
    with _METRICS_BUF_LOCK:
        keys = list(_METRICS_BUF.keys())
    ok = True
    for p in keys:
        if not _flush_metrics_target(p):
            ok = False
    return ok


def _ensure_metrics_flusher() -> None:
    global _METRICS_FLUSH_STARTED
    with _METRICS_BUF_LOCK:
        if _METRICS_FLUSH_STARTED:
            return
        _METRICS_FLUSH_STARTED = True

    def _loop() -> None:
        interval = max(0.2, _METRICS_FLUSH_INTERVAL_S)
        while True:
            time.sleep(interval)
            try:
                flush_metrics_buffer()
            except Exception:
                pass

    th = threading.Thread(target=_loop, name="eph-metrics-flush", daemon=True)
    th.start()
    atexit.register(flush_metrics_buffer)


def metrics_inc_batch(
    deltas: dict[str, int],
    path: Path | None = None,
    *,
    flush_now: bool = False,
) -> bool:
    """跨 worker 指标增量缓冲（后台定时批量 UPSERT 至 WAL ephemeral.db，fail-open）。"""
    if not cross_worker_enabled() or not deltas:
        return False
    items = [(str(k)[:120], int(v)) for k, v in deltas.items() if v]
    if not items:
        return False
    try:
        from . import config as _cfg
        target_str = str(Path(path) if path is not None else _cfg.resolve_ephemeral_db())
        with _METRICS_BUF_LOCK:
            dst = _METRICS_BUF.setdefault(target_str, {})
            for k, v in items:
                if len(dst) >= _METRICS_BUF_CAP and k not in dst:
                    continue
                dst[k] = dst.get(k, 0) + v
        _ensure_metrics_flusher()
        if flush_now:
            return _flush_metrics_target(target_str)
        return True
    except Exception:
        return False


def metrics_snapshot(prefix: str = "", path: Path | None = None) -> dict[str, int]:
    """读取跨 worker 聚合计数器（读取前先刷写本 worker 缓冲确保立即可见）。"""
    if not cross_worker_enabled():
        return {}
    try:
        from . import config as _cfg
        target = Path(path) if path is not None else _cfg.resolve_ephemeral_db()
        _flush_metrics_target(str(target))
        if not target.is_file():
            return {}
        con = _conn(target)
        if prefix:
            rows = con.execute(
                "SELECT metric_key, val FROM worker_metrics_counters WHERE metric_key LIKE ?",
                (f"{prefix}%",),
            ).fetchall()
        else:
            rows = con.execute("SELECT metric_key, val FROM worker_metrics_counters").fetchall()
        return {str(r[0]): int(r[1] or 0) for r in rows}
    except Exception:
        return {}


def sticky_channel_get(
    thread_id: str,
    *,
    ttl_s: float = 3600.0,
    path: Path | None = None,
) -> tuple[str, float] | None:
    """读取跨 worker 共享的 thread_id -> (channel_name, wall_ts) 粘性映射（fail-open）。"""
    tid = str(thread_id or "").strip()
    if not tid or not cross_worker_enabled():
        return None
    try:
        from . import config as _cfg
        target = Path(path) if path is not None else _cfg.resolve_ephemeral_db()
        if not target.is_file():
            return None
        con = _conn(target)
        row = con.execute(
            "SELECT channel_name, updated_at FROM thread_sticky_channels WHERE thread_id=?",
            (tid,),
        ).fetchone()
        if not row:
            return None
        ch, ts = str(row[0] or ""), float(row[1] or 0.0)
        if not ch or (time.time() - ts) > float(ttl_s):
            return None
        return ch, ts
    except Exception:
        return None


def sticky_channel_set(
    thread_id: str,
    channel_name: str,
    *,
    ttl_s: float = 3600.0,
    max_rows: int = 4096,
    path: Path | None = None,
) -> bool:
    """写入跨 worker 共享的 thread_id 粘性健康渠道，返回是否相对旧记录发生跨渠道切换。"""
    tid = str(thread_id or "").strip()
    ch = str(channel_name or "").strip()
    if not tid or not ch or not cross_worker_enabled():
        return False
    now = time.time()
    try:
        from . import config as _cfg
        target = Path(path) if path is not None else _cfg.resolve_ephemeral_db()
        con = _conn(target)
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute(
                "SELECT channel_name, updated_at FROM thread_sticky_channels WHERE thread_id=?",
                (tid,),
            ).fetchone()
            switched = bool(
                row
                and (now - float(row[1] or 0.0)) <= float(ttl_s)
                and str(row[0] or "") != ch
            )
            con.execute(
                "INSERT INTO thread_sticky_channels(thread_id, channel_name, updated_at) "
                "VALUES(?, ?, ?) "
                "ON CONFLICT(thread_id) DO UPDATE SET channel_name=excluded.channel_name, "
                "updated_at=excluded.updated_at",
                (tid, ch, now),
            )
            # 仅在过期清理后仍超出上限时按超量精准淘汰，避免误踢活跃会话
            if hash(tid) & 0xF == 0:
                cnt = int(con.execute("SELECT COUNT(*) FROM thread_sticky_channels").fetchone()[0])
                if cnt > int(max_rows):
                    con.execute(
                        "DELETE FROM thread_sticky_channels WHERE updated_at < ?",
                        (now - float(ttl_s),),
                    )
                    remaining = int(con.execute("SELECT COUNT(*) FROM thread_sticky_channels").fetchone()[0])
                    if remaining > int(max_rows):
                        drop_n = remaining - int(max_rows * 0.75)
                        con.execute(
                            "DELETE FROM thread_sticky_channels WHERE thread_id IN ("
                            "SELECT thread_id FROM thread_sticky_channels ORDER BY updated_at ASC LIMIT ?)",
                            (max(1, drop_n),),
                        )
            con.execute("COMMIT")
            return switched
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
    except Exception:
        return False


def sticky_channel_reset(path: Path | None = None) -> None:
    """清空跨 worker 粘性渠道映射（供测试隔离使用）。"""
    if not cross_worker_enabled():
        return
    try:
        from . import config as _cfg
        target = Path(path) if path is not None else _cfg.resolve_ephemeral_db()
        if not target.is_file():
            return
        con = _conn(target)
        con.execute("DELETE FROM thread_sticky_channels")
        con.commit()
    except Exception:
        pass
