# -*- coding: utf-8 -*-
"""OPT-ALGO-S2：L1 结构化查询语义缓存（agy P1-7，报告 v2 P1 项）。

挂点 = query_intent.execute（唯一 DB 出口）——key 是 normalize 后的全部
槽位，天然等价「normalized_intent+槽位」语义键。纪律：
- 默认关：KAUYAN_SEMCACHE=1 才启用（零行为变更，热季才开）；
- TTL 24h；库文件 mtime 变化 → 全量失效（staleness 联动，防旧数字）；
- LRU 上限 MAX_ENTRIES 条 / rows 总量 MAX_ROWS（600MB 红线内，最坏数 MB）；
- 只缓存成功非空结果；deepcopy 双向隔离（写读都不共享可变对象）；
- stats() 供埋点读数；db_stamp() 取不到 → 缓存整体停用（不拖垮链路）。
"""
from __future__ import annotations

import copy
import os
import threading
import time
from collections import OrderedDict

TTL_S = 24 * 3600
MAX_ENTRIES = 64
MAX_ROWS = 4096

_lock = threading.Lock()
_store: OrderedDict = OrderedDict()      # key -> (written_at, db_stamp, out)
_last_stamp = None
_rows_now = 0
_stats = {"hits": 0, "misses": 0, "evictions": 0,
          "db_invalidations": 0, "writes": 0}


def _now() -> float:
    """时间源（测试可注入）。"""
    return time.time()


def enabled() -> bool:
    return (os.environ.get("KAUYAN_SEMCACHE") or "").strip().lower() in (
        "1", "true", "yes", "on")


def db_stamp() -> tuple | None:
    """库文件指纹（复用 ro_cache.file_fp 1s 节流缓存，含主库与可选 -wal）。"""
    try:
        from pathlib import Path
        from . import ro_cache
        from .config import resolve_catalog_db
        from .tools.db import _DB
        cat = resolve_catalog_db(_DB)
        if not cat.exists():
            return None
        main_fp = ro_cache.file_fp(cat)
        if main_fp == (0, 0, 0):
            return None
        wal = Path(f"{cat}-wal")
        if wal.is_file():
            return (main_fp, ro_cache.file_fp(wal))
        return main_fp
    except (ImportError, AttributeError, OSError):
        return None


def _hashable(v):
    if isinstance(v, list):
        return tuple(sorted(str(x) for x in v))
    if isinstance(v, set):
        return tuple(sorted(str(x) for x in v))
    if isinstance(v, tuple):
        return tuple(_hashable(x) for x in v)
    return v


def key(q) -> tuple:
    """normalize 后 QueryIntent 的全槽位元组（语义键，兼容 list/set 集合字段）。"""
    return tuple(
        _hashable(getattr(q, attr, None))
        for attr in (
            "school", "schools", "major_code", "major_codes",
            "major_prefixes", "subject_filter",
            "year", "year_from", "year_to",
            "study_mode", "degree_type", "exam_type",
        )
    )


def _nrows(out: dict) -> int:
    return len(out.get("rows") or [])


def _drop_all_locked() -> None:
    global _rows_now, _last_stamp
    _store.clear()
    _rows_now = 0
    _last_stamp = None


def get(key):
    """命中返回 deepcopy；未启用/未命中/换库/过期 → None。"""
    if not enabled():
        return None
    stamp = db_stamp()
    if stamp is None:
        return None
    raw_out = None
    with _lock:
        global _last_stamp, _rows_now
        if _last_stamp is not None and _last_stamp != stamp:
            _drop_all_locked()
            _last_stamp = stamp
            _stats["db_invalidations"] += 1
            return None
        _last_stamp = stamp
        ent = _store.get(key)
        if ent is None:
            _stats["misses"] += 1
            return None
        written_at, ent_stamp, out = ent
        if ent_stamp != stamp:            # 库已更换：全量失效
            _drop_all_locked()
            _last_stamp = stamp
            _stats["db_invalidations"] += 1
            return None
        if _now() - written_at > TTL_S:
            del _store[key]
            _rows_now = max(0, _rows_now - _nrows(out))
            _stats["evictions"] += 1
            return None
        _store.move_to_end(key)
        _stats["hits"] += 1
        raw_out = out
    # deepcopy 移出锁外，降低高并发下对 _lock 的争用
    return copy.deepcopy(raw_out)


def put(key, out: dict) -> None:
    """只缓存成功非空且不超过 MAX_ROWS 的结果；换库清旧 stamp；LRU + rows 封顶。"""
    if not enabled():
        return
    stamp = db_stamp()
    if stamp is None:
        return
    rows = out.get("rows") or []
    n_new = len(rows)
    # MF-P1-10：单条超大结果拒绝入缓存，避免清空全部热缓存并突破 MAX_ROWS
    if not rows or out.get("error") or n_new > MAX_ROWS:
        return
    frozen = copy.deepcopy(out)
    with _lock:
        global _rows_now, _last_stamp
        if _last_stamp is not None and _last_stamp != stamp:
            _drop_all_locked()
            _stats["db_invalidations"] += 1
        _last_stamp = stamp
        if key in _store:
            _, _, old = _store.pop(key)
            _rows_now -= _nrows(old)
        while _store and (len(_store) >= MAX_ENTRIES
                          or _rows_now + n_new > MAX_ROWS):
            _k, _ent = _store.popitem(last=False)   # popitem 返回 (key, value)
            _rows_now -= _nrows(_ent[2])
            _stats["evictions"] += 1
        _store[key] = (_now(), stamp, frozen)
        _rows_now += n_new
        _stats["writes"] += 1


def stats() -> dict:
    """埋点读数（副本，调用方改写不影响内部计数）。"""
    with _lock:
        return dict(_stats)


def _reset_for_test() -> None:
    with _lock:
        _drop_all_locked()
        for k in _stats:
            _stats[k] = 0
