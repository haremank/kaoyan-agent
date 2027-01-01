# -*- coding: utf-8 -*-
"""运行配置单源（CEP-20261122-01 A1 + PLAN-KAOYAN-OPT-20261126-01 三库分离）：

- 单库兼容模式：仅设 KAUYAN_DB 或默认 data/system.db 时，catalog/runtime/ephemeral
  全部指向同一路径，保障受保护测试与单库脚本 100% 向后兼容；
- 三库分离模式：显式设置 KAUYAN_CATALOG_DB / KAUYAN_RUNTIME_DB / KAUYAN_EPHEMERAL_DB
  时按职责物理分离（静态只读 immutable=1 / 动态 WAL+Litestream / 瞬态不备份）。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

# src/kaoyan_agent/config.py → kaoyan-agent 仓库根
# 不用 Path.resolve()：resolve 会跟随 kaoyan-work 的 Junction 落到 <private-workspace> 实路径，
# 让默认 data/system.db 显示成 .zcode 路径（同一文件）；abspath 保留调用入口路径。
_ROOT = Path(os.path.abspath(__file__)).parents[2]

_PIN_LOCK = threading.Lock()
_PINNED_CATALOG: dict[str, Path] = {}


def pin_catalog_realpath_enabled() -> bool:
    """Whether worker boot pins catalog symlink to an immutable realpath once."""
    raw = (os.environ.get("KAUYAN_PIN_CATALOG_REALPATH") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return (not bool(os.environ.get("PYTEST_CURRENT_TEST"))) and is_split_mode()


def _reset_pinned_catalog_for_test() -> None:
    with _PIN_LOCK:
        _PINNED_CATALOG.clear()


def _pin_catalog_once(raw_path: Path) -> Path:
    if not pin_catalog_realpath_enabled():
        return raw_path
    key = str(raw_path)
    with _PIN_LOCK:
        hit = _PINNED_CATALOG.get(key)
        if hit is not None:
            return hit
        if raw_path.exists() or raw_path.is_symlink():
            try:
                real = Path(os.path.realpath(key))
            except OSError:
                real = raw_path
            if real.exists():
                _PINNED_CATALOG[key] = real
                return real
        return raw_path


def release_rev_of(path: Path | str | None) -> str | None:
    """Return `<rev>` when `path` resides under `<data>/releases/<rev>/` or `<data>/rag_releases/<rev>/`."""
    if not path:
        return None
    p = Path(path)
    if p.parent.parent.name in ("releases", "rag_releases"):
        return p.parent.name
    return None


def data_root_dir(catalog_path: Path | None = None) -> Path:
    """Locate `<data>` root even when `catalog_path` is pinned inside `releases/<rev>/`."""
    env_dir = (os.environ.get("KAUYAN_DATA_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    if catalog_path is not None:
        cp = Path(catalog_path)
        if cp.parent.parent.name in ("releases", "rag_releases"):
            return cp.parent.parent.parent
        return cp.parent
    return _ROOT / "data"


def db_path(path: str | Path | None = None) -> Path:
    """运行时解析：显式参数 > KAUYAN_DB env > 缺省仓库 data/system.db。"""
    return Path(path or os.environ.get("KAUYAN_DB")
                or (_ROOT / "data" / "system.db"))


# import 时求值一次的单源值（与旧五处 `_DB = Path(os.environ.get(...))` 等价）
DEFAULT_DB = db_path()


def _auto_split() -> bool:
    """无 KAUYAN_DB 显式覆盖且 data/runtime.db 存在时，自动启用三库分离，防止运行态误写静态库。"""
    return (
        not (os.environ.get("KAUYAN_DB") or "").strip()
        and (_ROOT / "data" / "runtime.db").is_file()
    )


def is_split_mode() -> bool:
    """是否显式启用或本地自动启用三库分离。"""
    return any(
        bool((os.environ.get(k) or "").strip())
        for k in ("KAUYAN_CATALOG_DB", "KAUYAN_RUNTIME_DB", "KAUYAN_EPHEMERAL_DB")
    ) or _auto_split()


def catalog_db_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    raw = Path((os.environ.get("KAUYAN_CATALOG_DB") or "").strip() or db_path())
    return _pin_catalog_once(raw)


def runtime_db_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env_p = (os.environ.get("KAUYAN_RUNTIME_DB") or "").strip()
    if env_p:
        return Path(env_p)
    if _auto_split():
        return _ROOT / "data" / "runtime.db"
    return db_path()


def ephemeral_db_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env_p = (os.environ.get("KAUYAN_EPHEMERAL_DB") or "").strip()
    if env_p:
        return Path(env_p)
    if _auto_split():
        return _ROOT / "data" / "ephemeral.db"
    return db_path()


def forecast_db_path(path: str | Path | None = None) -> Path:
    """P0-B 离线预测只读快照库（物理隔离于 catalog/runtime/ephemeral）。"""
    if path is not None:
        return Path(path)
    return Path((os.environ.get("KAUYAN_FORECAST_DB") or "").strip()
                or (_ROOT / "data" / "forecast.db"))


def resolve_catalog_db(mod_db: Path | None = None) -> Path:
    """保留模块级 _DB monkeypatch 优先权；未 patch 时走三库/单库配置。"""
    if mod_db is not None and mod_db != DEFAULT_DB:
        return Path(mod_db)
    return catalog_db_path()


def resolve_runtime_db(mod_db: Path | None = None) -> Path:
    if mod_db is not None and mod_db != DEFAULT_DB:
        return Path(mod_db)
    return runtime_db_path()


def resolve_ephemeral_db(mod_db: Path | None = None) -> Path:
    if mod_db is not None and mod_db != DEFAULT_DB:
        return Path(mod_db)
    return ephemeral_db_path()


def catalog_uri(db: Path) -> str:
    """三库分离下静态库若无活跃 WAL 文件且非测试临时目录，启用 immutable=1 零锁读取。"""
    p = Path(db)
    s = str(p)
    if (
        is_split_mode()
        and p == catalog_db_path()
        and ".pytest_tmp" not in s
        and "pytest-of-" not in s
        and p.is_file()
        and not Path(f"{p}-wal").exists()
        and not Path(f"{p}-journal").exists()
    ):
        return f"file:{p.as_posix()}?mode=ro&immutable=1"
    return f"file:{p.as_posix()}?mode=ro"


def connect_catalog_ro(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(catalog_uri(db), uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    con.execute("PRAGMA busy_timeout=5000")
    try:
        con.execute("PRAGMA mmap_size=0")
        con.execute("PRAGMA cache_size=-1000")
    except sqlite3.Error:
        pass
    return con
