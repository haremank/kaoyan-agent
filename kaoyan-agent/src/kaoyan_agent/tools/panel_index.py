# -*- coding: utf-8 -*-
"""OPT-20261123-01C：面板物化伴随库（<core>.panel.db）。

问题：v_score_line_effective 按 (university_id, year, major_code, subject_scheme)
聚合 fact_score_line；SQLite 不能把外层 school 谓词下推进视图，单年查询也要
物化全国该年 3.4 万行（本机 dev 库实测 p50 426-586ms）。

方案：把视图输出原样物化为 panel_effective（列集逐列一致），建
(university_id, year, major_code) 索引；查询时 ATTACH 伴随库并把
`FROM v_score_line_effective e` 换成 `FROM panel.panel_effective e`。
- core 只读不动（与 tools/fts.py 伴随库同款模式）；
- 缺失/过期/构建失败一律返回 None → 调用方回退原视图（结果不变，只是慢）；
- 查询路径只校验不重建（避免把 3-5s 构建塞进用户请求）；重建只在启动
  warmup 或显式调用 ensure_panel_companion 时发生。

PANEL-BUILD-CONC-20261125-01：双 worker（uvicorn --workers 2）并发构建失败修复。
- `_BUILD_LOCK` 仍做**进程内**串行；新增 SQLite 文件锁做**跨进程互斥**
  （BEGIN IMMEDIATE，进程崩溃由 OS 自动释放，无陈旧锁；Windows/Linux 同一路径）；
- 构建中间件（tmp 与锁）放 `<core 同目录>/.panel-build/`：点号隐藏目录，
  deploy.sh 7b 的 `ls -1 data/` 默认不显示；与目标同盘，`os.replace` 原子改名；
- 构建异常、替换失败、进程被杀后的下次构建都会清理 tmp（含 -journal），不再
  遗留 `*.building` 撞 data 清单断言。
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

_log = logging.getLogger("kaoyan.panel")

_BUILD_LOCK = threading.Lock()   # 进程内串行（跨进程互斥见 _acquire_build_lock）
_LOCK_TIMEOUT_S = 30.0           # 跨进程锁等待上限；超时 fail-open，不构建
_STATE_LOCK = threading.Lock()
_STATE: dict = {"key": None, "path": None}


def companion_path(core: Path) -> Path:
    """core 只读库的面板伴随库路径（同目录，<stem>.panel.db；测试缺省时落隔离目录）。"""
    cand = core.with_name(core.stem + ".panel.db")
    alt_dir = (os.environ.get("KAUYAN_TEST_COMPANION_DIR") or "").strip()
    cat_env = (os.environ.get("KAUYAN_CATALOG_DB") or "").strip()
    if alt_dir and cat_env and Path(core) == Path(cat_env) and not cand.exists():
        return Path(alt_dir) / cand.name
    return cand


def build_root(core: Path) -> Path:
    """构建中间件目录（<core 同目录>/.panel-build）：点号隐藏，ls 默认不可见。"""
    return Path(core).parent / ".panel-build"


def _mtime(core: Path) -> float:
    try:
        return core.stat().st_mtime
    except OSError:
        return 0.0


def _stamp(core: Path) -> str:
    return f"{_mtime(core):.3f}"


def _fp(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime, st.st_size, st.st_ctime, st.st_ino)
    except OSError:
        return None


def _meta_value(panel: Path, key: str) -> str | None:
    try:
        con = sqlite3.connect(f"file:{panel.as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT value FROM meta WHERE key=?",
                              (key,)).fetchone()
            return row[0] if row else None
        finally:
            con.close()
    except sqlite3.Error:
        return None


def _remember(core: Path, panel: Path | None) -> None:
    key = (str(core), _stamp(core), _fp(panel) if panel else None)
    with _STATE_LOCK:
        _STATE.update(key=key, path=panel)


def _cleanup(tmp: Path) -> None:
    for suf in ("", "-wal", "-shm", "-journal"):
        try:
            Path(str(tmp) + suf).unlink()
        except OSError:
            pass


def _acquire_build_lock(root: Path):
    """跨进程构建锁：对 <root>/panel-build.lock 做 SQLite BEGIN IMMEDIATE。

    返回持锁连接；目录不可用或等待超时返回 None（调用方 fail-open，不构建）。
    锁由操作系统文件锁实现：进程崩溃即自动释放，不会产生陈旧锁文件。
    """
    try:
        root.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(root / "panel-build.lock"),
                              timeout=_LOCK_TIMEOUT_S, isolation_level=None)
    except (sqlite3.Error, OSError) as e:
        _log.warning("panel build lock unavailable: %r", e)
        return None
    try:
        con.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as e:
        _log.warning("panel build lock timeout: %r", e)
        try:
            con.close()
        except sqlite3.Error:
            pass
        return None
    return con


def _release_build_lock(con) -> None:
    try:
        con.execute("ROLLBACK")
    except sqlite3.Error:
        pass
    try:
        con.close()
    except sqlite3.Error:
        pass


def ensure_panel_companion(core: Path | None = None,
                           force: bool = False) -> Path | None:
    """确保伴随库存在且与 core mtime 一致；返回路径，失败/缺失返回 None。

    多进程并发（双 worker warmup）时：进程内锁 → 跨进程文件锁 → 锁内二次
    校验；后到进程直接复用先到进程的构建结果；取锁超时则 fail-open
    （返回 None，查询回退原视图，结果不变只是慢）。
    """
    if core is None:
        from ..config import resolve_catalog_db
        core = resolve_catalog_db()
    core = Path(core)
    panel = companion_path(core)
    stamp = _stamp(core)
    with _BUILD_LOCK:
        if (not force and panel.is_file()
                and _meta_value(panel, "core_mtime") == stamp):
            _remember(core, panel)
            return panel
        if not core.is_file():
            _remember(core, None)
            return None
        root = build_root(core)
        lock = _acquire_build_lock(root)
        if lock is None:
            _remember(core, None)
            return None
        try:
            # 跨进程锁下二次校验：他进程已建好 → 直接复用（force 仍强制重建）
            if (not force and panel.is_file()
                    and _meta_value(panel, "core_mtime") == stamp):
                _remember(core, panel)
                return panel
            tmp = root / (panel.name + ".building")
            _cleanup(panel.with_name(panel.name + ".building"))  # 旧路径遗留
            _cleanup(tmp)
            src = None
            try:
                from ..config import catalog_uri
                # 先以 RW 打开构建库再只读 ATTACH 源库，避免 ?mode=ro 主连接连带禁止写 ATTACH 库
                src = sqlite3.connect(str(tmp), uri=True)
                src.execute("ATTACH DATABASE ? AS cat", (catalog_uri(core),))
                src.execute(
                    "CREATE TABLE main.panel_effective AS"
                    " SELECT * FROM cat.v_score_line_effective")
                src.execute(
                    "CREATE INDEX main.idx_panel_eff_uni"
                    " ON panel_effective(university_id, year, major_code)")
                src.execute(
                    "CREATE TABLE main.meta(key TEXT PRIMARY KEY, value TEXT)")
                src.execute("INSERT INTO main.meta VALUES('core_mtime', ?)",
                            (stamp,))
                src.execute("INSERT INTO main.meta VALUES('built_at', ?)",
                            (time.strftime("%Y-%m-%dT%H:%M:%S"),))
                n = src.execute(
                    "SELECT count(*) FROM main.panel_effective").fetchone()[0]
                src.execute("INSERT INTO main.meta VALUES('n_rows', ?)",
                            (str(n),))
                src.commit()
                # Windows：持有句柄的文件不能被 rename——先关连接再原子替换
                src.close()
                src = None
                os.replace(str(tmp), str(panel))
            except (sqlite3.Error, OSError) as e:
                _log.warning("panel build failed: %r", e)
                _remember(core, None)
                return None
            finally:
                if src is not None:
                    try:
                        src.close()
                    except sqlite3.Error:
                        pass
                # 成功时 tmp 已被 replace 移走；失败时在此清理（含 -journal）。
                # 跨进程锁尚未释放，其他进程不会在此窗口重建同一 tmp。
                _cleanup(tmp)
            _remember(core, panel)
            return panel
        finally:
            _release_build_lock(lock)


def panel_ready(core: Path) -> Path | None:
    """廉价校验：伴随库存在且 meta.core_mtime 与 core 一致才返回路径。

    进程内 (path, core mtime, panel 指纹) 缓存；命中时只做两次 stat。
    """
    core = Path(core)
    panel = companion_path(core)
    key = (str(core), _stamp(core), _fp(panel))
    with _STATE_LOCK:
        if _STATE["key"] == key:
            return _STATE["path"]
    ok = (panel.is_file()
          and _meta_value(panel, "core_mtime") == _stamp(core))
    path = panel if ok else None
    with _STATE_LOCK:
        _STATE.update(key=key, path=path)
    return path


def attach(con: sqlite3.Connection, panel: Path) -> bool:
    """在只读连接上 ATTACH 伴随库为 panel；成功返回 True。"""
    try:
        existing = None
        for row in con.execute("PRAGMA database_list"):
            if row[1] == "panel":
                existing = row[2]
                break
        if existing:
            if os.path.normcase(os.path.abspath(existing)) == os.path.normcase(
                    os.path.abspath(str(panel))):
                return True
            con.execute("DETACH DATABASE panel")
        con.execute("ATTACH DATABASE ? AS panel", (str(panel),))
        return True
    except sqlite3.Error as e:
        _log.warning("panel attach failed: %r", e)
        return False
