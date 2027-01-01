# -*- coding: utf-8 -*-
"""目录库身份指纹与预测快照版本判定（P0 / F1）。

预测快照必须能回答“它基于哪一版目录库生成”。本模块做三件事：
1. 对目录 SQLite 文件做 SHA-256（按 (path,size,mtime_ns) 进程内缓存）；
2. 对预测**实际依赖**的目录表做内容 SHA-256（按行哈希，与页布局无关，KAOYAN-AUDIT-OPT-20261227-01）；
3. 比较 forecast_meta 里的指纹与当前目录，给出可审计状态——内容指纹优先，文件指纹兜底。

只读：文件哈希读文件，内容哈希只对依赖表发 SELECT；不写任何库。
供 snapshot.py（生成时写入）与 query.py（查询时校验）共用。

为什么需要内容指纹：SQLite 官方 dbhash 文档（https://sqlite.org/dbhash.html）指出
VACUUM / PRAGMA page_size / journal_mode / REINDEX / ANALYZE 都会改变文件 SHA 而内容不变。
本地 dev 库 2026-12-22 被原地改写后 forecast.db 即被判 version_mismatch、预测数值静默熔断。
"""
from __future__ import annotations

import hashlib
import sqlite3
import threading
from pathlib import Path
from typing import Any

_CACHE: dict[tuple[str, int, int, int, int], str] = {}
_CONTENT_CACHE: dict[tuple[str, int, int, int, int], str] = {}
_CONTENT_INFLIGHT: dict[tuple[str, int, int, int, int], threading.Event] = {}
_LOCK = threading.Lock()
_MASK256 = (1 << 256) - 1

# 预测链路（contract/backtest/snapshot/query）实际读取的目录对象（12 表 + 2 视图）。
# 由 sqlite3.set_authorizer 自动化单测锁住完备性，防止新增读表后再次发生静默假绿。
FORECAST_DEPENDENCY_TABLES: tuple[str, ...] = (
    "fact_score_line",
    "fact_enrollment",
    "fact_plan_2027",
    "fact_subject_change",
    "fact_admission_unit",
    "dim_school",
    "dim_major",
    "dim_national_line",
    "t_discipline_eval",
    "enrollment_caliber_bridge",
    "mv_admission_difficulty",
    "mv_program_subject_summary",
    "v_score_line_effective",
    "v_admission_clean",
)


def _file_and_wal_key(path: Path) -> tuple[str, int, int, int, int]:
    """生成含可选 `-wal` 的缓存键，避免 WAL 模式下主文件 stat 不变导致命中旧缓存。"""
    stat = path.stat()
    wal = path.with_name(path.name + "-wal")
    if wal.is_file():
        wst = wal.stat()
        wal_mt, wal_sz = int(wst.st_mtime_ns), int(wst.st_size)
    else:
        wal_mt, wal_sz = 0, 0
    return (str(path.resolve()), int(stat.st_mtime_ns), int(stat.st_size), wal_mt, wal_sz)


def file_sha256(path: str | Path, chunk_size: int = 1 << 20) -> str:
    """流式计算文件 SHA-256，避免把 200MB 目录库整体读入内存。"""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def cached_file_sha256(path: str | Path) -> str:
    """按路径、主库与可选 `-wal` 的大小/mtime_ns 缓存；换库或 WAL 变更自动失效。"""
    p = Path(path).resolve()
    key = _file_and_wal_key(p)
    with _LOCK:
        hit = _CACHE.get(key)
    if hit:
        return hit
    digest = file_sha256(p)
    with _LOCK:
        if len(_CACHE) > 8:
            _CACHE.clear()
        _CACHE[key] = digest
    return digest


def catalog_content_sha256(path: str | Path) -> str | None:
    """预测依赖对象的内容指纹：schema 列名/类型 + 顺序无关多重集哈希，与页布局无关。

    同一 `(path, size, mtime_ns, wal_mtime_ns, wal_size)` 进程内缓存。任一依赖对象
    缺失或读失败返回 None——调用方据此退回文件指纹，绝不抛出。

    采用 O(N) 时间、O(1) 内存的顺序无关多重集哈希（逐行 SHA-256 整数和 mod 2^256
    叠加行数与 schema 哈希）：
    - 免疫 VACUUM / 隐式 rowid 重排；
    - 避免大表无索引 `ORDER BY` 导致的 temp B-tree 性能与内存尖峰；
    - 精确感知重复行增删、列名/类型变化。

    视图（`v_*`）只哈希 DDL 文本（其源表已全在列表中），避免重复扫描聚合视图。"""
    p = Path(path)
    ev = None
    owner = False
    try:
        key = _file_and_wal_key(p)
        with _LOCK:
            hit = _CONTENT_CACHE.get(key)
            if hit:
                return hit
            ev = _CONTENT_INFLIGHT.get(key)
            if ev is None:
                ev = threading.Event()
                _CONTENT_INFLIGHT[key] = ev
                owner = True
        if not owner:
            ev.wait(timeout=15.0)
            with _LOCK:
                return _CONTENT_CACHE.get(key)
        h = hashlib.sha256()
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            con.execute("PRAGMA query_only=ON")
            for tbl in FORECAST_DEPENDENCY_TABLES:
                h.update(f"\x00table:{tbl}\x00".encode())
                if tbl.startswith("v_"):
                    row = con.execute(
                        "SELECT sql FROM sqlite_master WHERE type='view' AND name=?", (tbl,)).fetchone()
                    if row is None:
                        return None
                    h.update(str(row[0]).encode("utf-8", "surrogatepass"))
                    continue
                try:
                    cols = con.execute(f'PRAGMA table_info("{tbl}")').fetchall()
                    if not cols:
                        return None
                    for c in cols:
                        h.update(f"{c[1]}:{c[2]}:{c[3]}:{c[5]};".encode("utf-8", "surrogatepass"))
                    cur = con.execute(f'SELECT * FROM "{tbl}"')
                except sqlite3.Error:
                    return None
                row_count = 0
                row_sum = 0
                for row in cur:
                    rd = hashlib.sha256(repr(row).encode("utf-8", "surrogatepass")).digest()
                    row_sum = (row_sum + int.from_bytes(rd, "big")) & _MASK256
                    row_count += 1
                h.update(f"\x00n={row_count}\x00".encode())
                h.update(row_sum.to_bytes(32, "big"))
        finally:
            con.close()
        digest = h.hexdigest()
        with _LOCK:
            if len(_CONTENT_CACHE) > 8:
                _CONTENT_CACHE.clear()
            _CONTENT_CACHE[key] = digest
        return digest
    except (OSError, sqlite3.Error):
        return None
    finally:
        if owner and ev is not None:
            with _LOCK:
                _CONTENT_INFLIGHT.pop(key, None)
            ev.set()


def _meta_build(con: sqlite3.Connection) -> dict[str, str]:
    try:
        return dict(con.execute("SELECT key, value FROM meta_build").fetchall())
    except sqlite3.Error:
        return {}


_META_BUILD_CACHE: dict[tuple[str, int, int, int, int], dict[str, str]] = {}


def catalog_identity(path: str | Path | None) -> dict[str, Any]:
    """返回目录库不可变身份；文件不存在时明确 available=False。"""
    if path is None:
        return {
            "available": False,
            "path": None,
            "sha256": None,
            "content_sha256": None,
            "size": None,
            "built_at": None,
            "release_version": None,
        }
    p = Path(path)
    if not p.is_file():
        return {
            "available": False,
            "path": str(p),
            "sha256": None,
            "content_sha256": None,
            "size": None,
            "built_at": None,
            "release_version": None,
        }
    stat = p.stat()
    ck = _file_and_wal_key(p)
    with _LOCK:
        build = _META_BUILD_CACHE.get(ck)
    if build is None:
        try:
            con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
            con.execute("PRAGMA query_only=ON")
            con.execute("PRAGMA mmap_size=0")
            con.execute("PRAGMA cache_size=-1000")
            try:
                build = _meta_build(con)
            finally:
                con.close()
        except sqlite3.Error:
            build = {}
        with _LOCK:
            if len(_META_BUILD_CACHE) > 16:
                _META_BUILD_CACHE.clear()
            _META_BUILD_CACHE[ck] = build
    return {
        "available": True,
        "path": str(p),
        "sha256": cached_file_sha256(p),
        "content_sha256": catalog_content_sha256(p),
        "size": int(stat.st_size),
        "built_at": build.get("built_at"),
        "release_version": build.get("release_version"),
    }


def forecast_meta(con: sqlite3.Connection) -> dict[str, str]:
    """读取 forecast_meta；旧库无此表时返回空字典，由上层判 version_unknown。"""
    try:
        return dict(con.execute("SELECT key, value FROM forecast_meta").fetchall())
    except sqlite3.Error:
        return {}


def identity_status(meta: dict[str, str], catalog_path: str | Path | None) -> dict[str, Any]:
    """判定预测快照与当前目录库是否同源。

    比对顺序（KAOYAN-AUDIT-OPT-20261227-01）：
    1. 快照带 `catalog_content_sha256` 且当前库能算出内容指纹 → **只比内容**。内容一致即 ok，
       即便文件 SHA 因 VACUUM / page_size / 无关表改动而变化；内容不一致即 version_mismatch。
    2. 否则退回旧的文件指纹比对（旧快照 / 内容指纹不可得）。

    状态：
    - ok                 指纹一致
    - version_unknown    快照缺 catalog_sha256（旧格式）
    - catalog_unavailable 当前目录库不可读
    - version_mismatch   指纹不一致
    """
    fc_sha = str(meta.get("catalog_sha256") or "").strip()
    fc_content = str(meta.get("catalog_content_sha256") or "").strip()
    current = catalog_identity(catalog_path)
    cur_content = current.get("content_sha256")

    if not fc_sha and not fc_content:
        status = "version_unknown"
        reason = "预测快照缺少 catalog_sha256（旧格式），无法证明与当前目录同源"
    elif not current.get("available"):
        status = "catalog_unavailable"
        reason = "当前目录库不可用，无法校验预测快照版本"
    elif fc_content and cur_content:
        if fc_content == cur_content:
            status = "ok"
            reason = "" if fc_sha == current.get("sha256") else (
                "依赖表内容一致（文件指纹变化源于页布局/无关表，不影响预测）")
        else:
            status = "version_mismatch"
            reason = "预测快照与当前目录库依赖表内容指纹不一致"
    elif fc_sha != current.get("sha256"):
        status = "version_mismatch"
        reason = "预测快照与当前目录库文件指纹不一致"
    else:
        status = "ok"
        reason = ""

    return {
        "status": status,
        "reason": reason,
        "numeric_disabled": status != "ok",
        "history_available": True,
        "forecast_catalog_sha256": fc_sha or None,
        "forecast_catalog_content_sha256": fc_content or None,
        "forecast_catalog_built_at": meta.get("catalog_built_at"),
        "current_catalog_sha256": current.get("sha256"),
        "current_catalog_content_sha256": cur_content,
        "current_catalog_built_at": current.get("built_at"),
        "current_catalog_release": current.get("release_version"),
    }
