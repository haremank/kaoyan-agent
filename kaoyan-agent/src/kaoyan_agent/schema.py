# -*- coding: utf-8 -*-
"""主库与瞬态库表结构单源（CEP-20261122-01 A2 + PLAN-KAOYAN-OPT-20261126-01）。

新增：
- `SCHEMA_VERSION` + `migrate_runtime_db`：基于 `PRAGMA user_version` 与跨进程
  `.migrate.lock` 文件锁的无痕升级引擎；升级前在事务外用 `con.backup()` 拍校验快照，
  严禁事务内 `VACUUM INTO` 触发 SQLite 语法报错。
- `init_ephemeral_schema`：瞬态库（`rate_events` + `captcha_used`）独立建表。
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from pathlib import Path

_log = logging.getLogger("kaoyan.schema")

SCHEMA_VERSION = 9

_DDL = """
CREATE TABLE IF NOT EXISTS threads(
  thread_id TEXT PRIMARY KEY, title TEXT, updated_at TEXT, slots_json TEXT,
  owner TEXT, slots_updated_at TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS thread_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT, role TEXT, content TEXT,
  meta_json TEXT);
CREATE INDEX IF NOT EXISTS idx_msg_thread ON thread_messages(thread_id, role, id);
CREATE TABLE IF NOT EXISTS feedback(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, thread_id TEXT,
  rating INTEGER, comment TEXT, question TEXT, answer_head TEXT, owner TEXT);
CREATE TABLE IF NOT EXISTS shares(
  sid TEXT PRIMARY KEY, ts TEXT, payload TEXT, owner TEXT);
CREATE TABLE IF NOT EXISTS thread_images(
  id TEXT PRIMARY KEY, thread_id TEXT, msg_id INTEGER, mime TEXT, b64 TEXT,
  created_at TEXT);
CREATE TABLE IF NOT EXISTS user_memory(
  id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL,
  text TEXT NOT NULL, src_thread TEXT, created_at TEXT, updated_at TEXT,
  meta_json TEXT);
CREATE INDEX IF NOT EXISTS idx_mem_owner ON user_memory(owner, updated_at);
"""

_EPHEMERAL_DDL = """
CREATE TABLE IF NOT EXISTS rate_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  key TEXT NOT NULL,
  ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_rate_events_key_ts ON rate_events(key, ts);
CREATE INDEX IF NOT EXISTS idx_rate_events_ts ON rate_events(ts);
CREATE TABLE IF NOT EXISTS captcha_used(
  challenge TEXT PRIMARY KEY,
  expires_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_captcha_exp ON captcha_used(expires_at);
"""


def init_schema(con: sqlite3.Connection) -> None:
    """建表 + 存量库补列 + 旧摘要回填（幂等，可重复执行）。"""
    con.executescript(_DDL)
    try:
        con.execute("ALTER TABLE shares ADD COLUMN owner TEXT")
    except sqlite3.OperationalError:
        pass
    for ddl in ("ALTER TABLE threads ADD COLUMN title TEXT",
                "ALTER TABLE threads ADD COLUMN updated_at TEXT",
                "ALTER TABLE threads ADD COLUMN slots_json TEXT",
                "ALTER TABLE threads ADD COLUMN owner TEXT",
                "ALTER TABLE threads ADD COLUMN slots_updated_at TEXT",
                "ALTER TABLE threads ADD COLUMN summary TEXT",
                "ALTER TABLE feedback ADD COLUMN owner TEXT",
                "ALTER TABLE thread_messages ADD COLUMN meta_json TEXT",
                "ALTER TABLE invite_codes ADD COLUMN code TEXT",
                "ALTER TABLE user_memory ADD COLUMN meta_json TEXT"):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError:
            pass
    for idx_sql in (
        "CREATE INDEX IF NOT EXISTS idx_threads_owner_upd ON threads(COALESCE(owner,''), updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_threads_slots_upd ON threads(owner, COALESCE(slots_updated_at, updated_at) DESC)",
    ):
        try:
            con.execute(idx_sql)
        except sqlite3.OperationalError:
            pass
    try:
        con.execute(
            "UPDATE threads SET summary=("
            " SELECT text FROM user_memory"
            " WHERE kind='session' AND src_thread=threads.thread_id"
            " ORDER BY updated_at DESC, rowid DESC LIMIT 1)"
            " WHERE summary IS NULL OR summary=''")
    except sqlite3.Error:
        pass


def init_ephemeral_schema(con: sqlite3.Connection) -> None:
    """初始化瞬态库 DDL（rate_events + captcha_used + N-01 跨 worker 表）。"""
    try:
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    con.executescript(_EPHEMERAL_DDL)
    from . import ephemeral_state
    con.executescript(ephemeral_state._EPHEMERAL_N01_DDL)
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
    ):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
    try:
        con.execute("DROP INDEX IF EXISTS idx_captcha_expires")
    except sqlite3.Error:
        pass


def _acquire_migrate_lock(db_path: Path, timeout_s: float = 30.0):
    lock_dir = db_path.parent / ".migrate-build"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        lcon = sqlite3.connect(str(lock_dir / f"{db_path.stem}.migrate.lock"),
                               timeout=timeout_s, isolation_level=None)
        lcon.execute("BEGIN IMMEDIATE")
        return lcon
    except (sqlite3.Error, OSError) as e:
        _log.error("migrate lock unavailable: %r", e)
        raise sqlite3.OperationalError(f"migrate lock unavailable: {e}") from e


def _release_migrate_lock(lcon) -> None:
    if lcon is None:
        return
    try:
        lcon.execute("ROLLBACK")
    except sqlite3.Error:
        pass
    try:
        lcon.close()
    except sqlite3.Error:
        pass


def _backup_before_upgrade(src: sqlite3.Connection, db_path: Path,
                           target_ver: int) -> None:
    """在事务外拍一张迁移前校验快照（不使用事务内 VACUUM INTO）。"""
    bak_dir = db_path.parent / ".migrate-build"
    bak_dir.mkdir(parents=True, exist_ok=True)
    tmp = bak_dir / f"{db_path.stem}.pre-v{target_ver}.{int(time.time())}.bak.tmp"
    dst = bak_dir / f"{db_path.stem}.pre-v{target_ver}.bak"
    bcon = sqlite3.connect(str(tmp))
    try:
        src.backup(bcon)
        ok = bcon.execute("PRAGMA quick_check").fetchone()[0]
        if ok != "ok":
            raise sqlite3.DatabaseError(f"pre-upgrade backup check failed: {ok}")
    finally:
        bcon.close()
    os.replace(str(tmp), str(dst))


def _migrate_v2(con: sqlite3.Connection) -> None:
    """v1 → v2：threads (owner/slots) 表达式联合索引（零锁 Expand-only）+ 去重 captcha 索引。"""
    for ddl in (
        "ALTER TABLE threads ADD COLUMN updated_at TEXT",
        "ALTER TABLE threads ADD COLUMN owner TEXT",
        "ALTER TABLE threads ADD COLUMN slots_updated_at TEXT",
    ):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_threads_owner_upd"
        " ON threads(COALESCE(owner,''), updated_at DESC)"
    )
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_threads_slots_upd"
        " ON threads(owner, COALESCE(slots_updated_at, updated_at) DESC)"
    )
    con.execute("DROP INDEX IF EXISTS idx_captcha_expires")


# 增量版本迁移表（v2 起每版只做 Expand-only 兼容迁移，不直接在事务内调 executescript）
def _migrate_v3(con: sqlite3.Connection) -> None:
    """v2 → v3：反馈扩列（纠错工单，PLAN-KAOYAN-W2SCHEMA-20261129-01）
    + 未命中/缺口事件 + 成本账本 + 运营日汇总（全部 Expand-only）。
    注意：事务内禁 executescript，逐条 con.execute（同 _migrate_v2 纪律）。"""
    for ddl in (
        "ALTER TABLE feedback ADD COLUMN fb_type TEXT NOT NULL DEFAULT 'other'",
        "ALTER TABLE feedback ADD COLUMN school TEXT",
        "ALTER TABLE feedback ADD COLUMN major_code TEXT",
        "ALTER TABLE feedback ADD COLUMN year INTEGER",
        "ALTER TABLE feedback ADD COLUMN msg_id INTEGER",
        "ALTER TABLE feedback ADD COLUMN status TEXT NOT NULL DEFAULT 'open'",
        "ALTER TABLE feedback ADD COLUMN resolved_release TEXT",
        "ALTER TABLE feedback ADD COLUMN resolved_at TEXT",
        # 未命中/缺口事件：UNIQUE(day,q_hash,miss_reason) 天然日内去重防爬虫膨胀
        "CREATE TABLE IF NOT EXISTS unanswered_events("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " ts TEXT NOT NULL, day TEXT NOT NULL, miss_reason TEXT NOT NULL,"
        " school TEXT, major_code TEXT, year INTEGER,"
        " q_hash TEXT NOT NULL, q_head TEXT NOT NULL,"
        " UNIQUE(day, q_hash, miss_reason))",
        "CREATE INDEX IF NOT EXISTS idx_unanswered_day_reason"
        " ON unanswered_events(day DESC, miss_reason)",
        "CREATE INDEX IF NOT EXISTS idx_unanswered_school"
        " ON unanswered_events(school, major_code, year)",
        # 成本账本（usage_source=exact|estimated 诚实打标；单价折算 Phase C 接）
        "CREATE TABLE IF NOT EXISTS cost_ledger_daily("
        " day TEXT NOT NULL,"
        " channel TEXT NOT NULL DEFAULT 'unattributed',"
        " model TEXT NOT NULL DEFAULT 'unknown',"
        " stage TEXT NOT NULL DEFAULT 'compose',"
        " usage_source TEXT NOT NULL DEFAULT 'exact',"
        " calls INTEGER NOT NULL DEFAULT 0,"
        " prompt_tokens INTEGER NOT NULL DEFAULT 0,"
        " completion_tokens INTEGER NOT NULL DEFAULT 0,"
        " est_cost_fen REAL NOT NULL DEFAULT 0.0,"
        " PRIMARY KEY(day, channel, model, stage, usage_source))",
        # 运营日汇总（双 worker 各自 upsert，跨进程可加和）
        "CREATE TABLE IF NOT EXISTS ask_metrics_daily("
        " day TEXT PRIMARY KEY,"
        " ok INTEGER NOT NULL DEFAULT 0, no_data INTEGER NOT NULL DEFAULT 0,"
        " rejected INTEGER NOT NULL DEFAULT 0, error INTEGER NOT NULL DEFAULT 0,"
        " limited INTEGER NOT NULL DEFAULT 0,"
        " semcache_hits INTEGER NOT NULL DEFAULT 0,"
        " semcache_misses INTEGER NOT NULL DEFAULT 0,"
        " lat_buckets_json TEXT NOT NULL DEFAULT '{}')",
        "CREATE INDEX IF NOT EXISTS idx_feedback_status_ts"
        " ON feedback(status, ts DESC)",
    ):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            # duplicate column 等幂等冲突放行；其余（语法/权限）照抛
            if "duplicate column" not in str(e).lower():
                raise


def _migrate_v4(con: sqlite3.Connection) -> None:
    """v3 → v4：W5 订阅/动态/资产元数据/快慢轨计数（PLAN-KAOYAN-W5ZERO-20261129-01，Expand-only）。

    - subscriptions/feed_items 列统一 NOT NULL DEFAULT（空串/0=不限）：
      SQLite UNIQUE 中 NULL≠NULL，可空列会让单校订阅重复提交无限插重（agy P0-3）；
    - feed_items UNIQUE(release_name, kind, school, major_code, year) 作 release 更新幂等键；
    - assets 只存元数据（本体落盘 data/assets/YYYYMM/，禁 BLOB 进 runtime.db——
      Litestream 1s 同步+168h 快照会写放大，agy P0-1），id 用随机不可预测 hex；
    - ask_metrics_daily 补 lane_fast_count/lane_deep_count 两列（W5b 快慢轨看板）。
    注意：事务内禁 executescript，逐条 con.execute（同 _migrate_v2 纪律）。"""
    for ddl in (
        "ALTER TABLE ask_metrics_daily ADD COLUMN lane_fast_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE ask_metrics_daily ADD COLUMN lane_deep_count INTEGER NOT NULL DEFAULT 0",
        # 订阅（校/专业/话题三形态；空串=不限，year 0=不限）
        "CREATE TABLE IF NOT EXISTS subscriptions("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " owner TEXT NOT NULL,"
        " kind TEXT NOT NULL,"
        " school TEXT NOT NULL DEFAULT '',"
        " major_code TEXT NOT NULL DEFAULT '',"
        " year INTEGER NOT NULL DEFAULT 0,"
        " topic TEXT NOT NULL DEFAULT '',"
        " created_at TEXT NOT NULL,"
        " UNIQUE(owner, kind, school, major_code, year, topic))",
        # 动态 feed（生成侧写入：release_diff 摘要 / SLA 告警；UNIQUE 作 release 幂等键）
        "CREATE TABLE IF NOT EXISTS feed_items("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " kind TEXT NOT NULL,"
        " school TEXT NOT NULL DEFAULT '',"
        " major_code TEXT NOT NULL DEFAULT '',"
        " year INTEGER NOT NULL DEFAULT 0,"
        " topic TEXT NOT NULL DEFAULT '',"
        " title TEXT NOT NULL,"
        " body TEXT NOT NULL,"
        " release_name TEXT NOT NULL DEFAULT '',"
        " created_at TEXT NOT NULL,"
        " UNIQUE(release_name, kind, school, major_code, year))",
        # 资产元数据（本体在 data/assets/YYYYMM/<id>.bin，行 <1KB）
        "CREATE TABLE IF NOT EXISTS assets("
        " id TEXT PRIMARY KEY,"
        " owner TEXT,"
        " thread_id TEXT,"
        " msg_id INTEGER,"
        " kind TEXT NOT NULL,"
        " mime TEXT NOT NULL,"
        " size_bytes INTEGER NOT NULL,"
        " sha256 TEXT NOT NULL,"
        " summary TEXT NOT NULL,"
        " meta_json TEXT,"
        " storage_relpath TEXT NOT NULL,"
        " expires_at TEXT,"
        " created_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS idx_sub_owner ON subscriptions(owner, kind)",
        "CREATE INDEX IF NOT EXISTS idx_feed_created ON feed_items(created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_feed_school ON feed_items(school, major_code, year)",
    ):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            # duplicate column 等幂等冲突放行；其余（语法/权限）照抛
            if "duplicate column" not in str(e).lower():
                raise


def _migrate_v5(con: sqlite3.Connection) -> None:
    """v4 → v5：有奖问卷调查响应与站内提额留痕（PLAN-KAOYAN-SURVEY-MON-20261216-01）。"""
    for ddl in (
        "CREATE TABLE IF NOT EXISTS survey_responses("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " campaign_id TEXT NOT NULL,"
        " owner TEXT NOT NULL,"
        " payload_json TEXT NOT NULL,"
        " reward_granted INTEGER NOT NULL DEFAULT 0,"
        " reward_delta INTEGER NOT NULL DEFAULT 0,"
        " created_at TEXT NOT NULL,"
        " UNIQUE(campaign_id, owner))",
        "CREATE INDEX IF NOT EXISTS idx_survey_campaign_ts"
        " ON survey_responses(campaign_id, created_at DESC)",
    ):
        con.execute(ddl)


def _migrate_v6(con: sqlite3.Connection) -> None:
    """v5 → v6：user_memory 三层结构化扩展（Expand-only，零破坏旧行）。"""
    for ddl in (
        "ALTER TABLE user_memory ADD COLUMN tier TEXT DEFAULT 'fact'",
        "ALTER TABLE user_memory ADD COLUMN dim TEXT DEFAULT ''",
        "ALTER TABLE user_memory ADD COLUMN expires_at TEXT",
        "ALTER TABLE user_memory ADD COLUMN evidence TEXT",
        "ALTER TABLE user_memory ADD COLUMN revoked INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise


def _migrate_v7(con: sqlite3.Connection) -> None:
    """v6 → v7：user_memory 高频复合索引（Expand-only，零锁加速过滤与去重）。"""
    for ddl in (
        "CREATE INDEX IF NOT EXISTS idx_mem_owner_kind_rev"
        " ON user_memory(owner, kind, revoked, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_mem_owner_text"
        " ON user_memory(owner, kind, text)",
    ):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            if "already exists" not in str(e).lower():
                raise


def _migrate_v8(con: sqlite3.Connection) -> None:
    """v7 → v8：Phase 3 记忆体系升级（Expand-only，零新外部服务）。

    - user_memory 新增 slot_key / valid_from / valid_to / confidence；
    - user_memory_history：ADD/UPDATE/SUPERSEDE/REVOKE/RESTORE 审计链（借 Mem0）；
    - user_memory_vec：可选 normalized float32 BLOB 向量表（零扩展加载风险）；
    - user_memory_fts：FTS5 虚表（配合 jieba 中文分词，支持 BM25 + RRF）。
    """
    for col_ddl in (
        "ALTER TABLE user_memory ADD COLUMN slot_key TEXT",
        "ALTER TABLE user_memory ADD COLUMN valid_from TEXT",
        "ALTER TABLE user_memory ADD COLUMN valid_to TEXT",
        "ALTER TABLE user_memory ADD COLUMN confidence REAL",
    ):
        try:
            con.execute(col_ddl)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise
    for ddl in (
        "CREATE INDEX IF NOT EXISTS idx_mem_owner_slot"
        " ON user_memory(owner, slot_key, revoked)",
        "CREATE INDEX IF NOT EXISTS idx_mem_owner_valid"
        " ON user_memory(owner, valid_to)",
        "CREATE TABLE IF NOT EXISTS user_memory_history ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " mem_id TEXT NOT NULL,"
        " owner TEXT NOT NULL,"
        " op TEXT NOT NULL,"
        " old_text TEXT,"
        " new_text TEXT,"
        " old_meta TEXT,"
        " new_meta TEXT,"
        " src_thread TEXT,"
        " created_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS idx_mem_hist_owner_mem"
        " ON user_memory_history(owner, mem_id, id DESC)",
        "CREATE TABLE IF NOT EXISTS user_memory_vec ("
        " mem_id TEXT PRIMARY KEY,"
        " owner TEXT NOT NULL,"
        " model TEXT NOT NULL,"
        " dim INTEGER NOT NULL,"
        " vec BLOB NOT NULL,"
        " updated_at TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS idx_mem_vec_owner"
        " ON user_memory_vec(owner)",
        "CREATE VIRTUAL TABLE IF NOT EXISTS user_memory_fts USING fts5("
        " mem_id UNINDEXED, owner UNINDEXED, kind UNINDEXED, tokens)",
    ):
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            if "already exists" not in str(e).lower():
                raise
    # Phase 3.1（F-P0-01）：同事务幂等回填存量 user_memory 的 v8 字段与 user_memory_fts
    from . import memory_recall as _mrec
    _mrec.backfill_memory_v8(con, dry_run=False, prune_orphans=False, prune_history=False)


def _migrate_v9(con: sqlite3.Connection) -> None:
    """v8 → v9：检索驱动再巩固（Retrieval-Driven Reconsolidation，arXiv 2609.16053）。

    Expand-only：为 user_memory 新增 access_count / last_recalled_at 两列，
    使高频被召回命中的偏好自然延寿，低频试探噪声按衰减自然淘汰。
    """
    for col_ddl in (
        "ALTER TABLE user_memory ADD COLUMN access_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE user_memory ADD COLUMN last_recalled_at TEXT",
    ):
        try:
            con.execute(col_ddl)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise


MIGRATIONS: list[tuple[int, object]] = [
    (2, _migrate_v2),
    (3, _migrate_v3),
    (4, _migrate_v4),
    (5, _migrate_v5),
    (6, _migrate_v6),
    (7, _migrate_v7),
    (8, _migrate_v8),
    (9, _migrate_v9),
]


def migrate_runtime_db(con: sqlite3.Connection, db_path: Path,
                       init_auth_fn=None) -> int:
    """基于 PRAGMA user_version + .migrate.lock 的跨进程无痕迁移。

    - 若库已处于 SCHEMA_VERSION 且未带 legacy 缺失表，快速放行；
    - 多 worker / admin 并发启动时通过文件锁串行化；
    - 从旧已版本化库升级前，在事务外做 online backup 校验，再推进版本。
    """
    try:
        cur_ver = int(con.execute("PRAGMA user_version").fetchone()[0] or 0)
    except sqlite3.Error:
        cur_ver = 0
    if cur_ver >= SCHEMA_VERSION:
        # 仍确保首次空库/缺表兼容（若 test_seed 只带核心表而 user_version==0 不会进此分支）
        return cur_ver

    lcon = _acquire_migrate_lock(Path(db_path))
    if lcon is None:
        raise sqlite3.OperationalError("migrate lock unavailable")
    try:
        try:
            cur_ver = int(con.execute("PRAGMA user_version").fetchone()[0] or 0)
        except sqlite3.Error:
            cur_ver = 0
        if cur_ver >= SCHEMA_VERSION:
            return cur_ver

        if Path(db_path).is_file() and Path(db_path).stat().st_size > 0:
            try:
                _backup_before_upgrade(con, Path(db_path), SCHEMA_VERSION)
            except (sqlite3.Error, OSError) as e:
                _log.error("pre-upgrade backup failed: %r", e)
                raise sqlite3.OperationalError(f"pre-upgrade backup failed: {e}") from e

        try:
            con.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass

        has_base = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feedback'"
        ).fetchone() is not None
        if cur_ver < 1 or not has_base:
            init_schema(con)
            if init_auth_fn is not None:
                init_auth_fn(con)
            con.commit()
            if cur_ver < 1:
                cur_ver = 1

        if con.in_transaction:
            con.commit()

        for ver, step_fn in MIGRATIONS:
            if cur_ver < ver:
                if not con.in_transaction:
                    con.execute("BEGIN IMMEDIATE")
                try:
                    step_fn(con)
                    con.execute(f"PRAGMA user_version = {int(ver)}")
                    con.commit()
                    cur_ver = ver
                except Exception:
                    con.rollback()
                    raise

        if cur_ver < SCHEMA_VERSION:
            cur_ver = SCHEMA_VERSION
        con.execute(f"PRAGMA user_version = {int(cur_ver)}")
        con.commit()
        return cur_ver
    finally:
        _release_migrate_lock(lcon)
