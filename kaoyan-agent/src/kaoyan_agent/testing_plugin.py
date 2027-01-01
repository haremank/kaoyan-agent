"""pytest 插件 —— 临时库隔离、Worker 物理隔离、非 live 离线防呆与单态复位。

背景：protected `tests/` 依赖只读 `data/system.db`（不写入），而运行态、瞬态与
companion 库必须隔离。本插件在 **pytest_configure** 把可写库路由到按
`PYTEST_XDIST_WORKER` 隔离的临时目录；并在每个非 `@pytest.mark.live` 用例前后
默认拦截隐式外部联网等待、按需清零进程内单态缓存，消除 xdist 串扰与假慢。

开关：`KAUYAN_TEST_DB_COPY=0` 关闭 DB 隔离；`KAUYAN_TEST_LIVE_WEB=1` 允许联网。
"""
from __future__ import annotations

import importlib
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest


def _root() -> Path:
    # src/kaoyan_agent/testing_plugin.py -> src -> kaoyan-agent
    return Path(__file__).resolve().parents[2]


def _pick_source(root: Path) -> Path:
    explicit = os.environ.get("KAUYAN_TEST_DB_SOURCE")
    if explicit:
        return Path(explicit)
    current = os.environ.get("KAUYAN_DB")
    if current and Path(current).exists():
        return Path(current)
    real = root / "data" / "system.db"
    if real.exists():
        return real
    return root / "assets" / "test_seed.db"


def _sweep_stale_test_dbs(max_age_hours: float = 4.0) -> None:
    """清理历史运行崩溃/被杀遗留的 kaoyan-test-db-* 临时目录。"""
    import time as _time
    cutoff = _time.time() - max_age_hours * 3600.0
    for entry in Path(tempfile.gettempdir()).glob("kaoyan-test-db-*"):
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "live: marks tests allowed to perform live external web/LLM calls",
    )
    if os.environ.get("KAUYAN_TEST_LIVE_WEB") != "1":
        os.environ.setdefault("KAUYAN_LLM", "none")

    worker = (os.environ.get("PYTEST_XDIST_WORKER") or "").strip()
    if not worker:
        _sweep_stale_test_dbs()

    if os.environ.get("KAUYAN_TEST_DB_COPY") == "0":
        return

    root = _root()
    src = _pick_source(root)
    if not src.exists():
        raise pytest.UsageError(
            f"pytest DB isolation: no source DB at {src}; "
            f"run scripts/make_test_seed.py or restore data/system.db"
        )

    prefix = f"kaoyan-test-db-{worker}-" if worker else "kaoyan-test-db-"
    tmpdir = Path(tempfile.mkdtemp(prefix=prefix))
    mode = (os.environ.get("KAUYAN_TEST_DB_MODE") or "auto").strip().lower()
    if mode not in ("split_ro", "full_copy", "auto"):
        mode = "auto"
    if mode == "auto":
        try:
            mode = "split_ro" if src.stat().st_size > 50_000_000 else "full_copy"
        except OSError:
            mode = "full_copy"

    if mode == "split_ro":
        os.environ["KAUYAN_DB"] = str(src)
        os.environ["KAUYAN_CATALOG_DB"] = str(src)
        os.environ["KAUYAN_RUNTIME_DB"] = str(tmpdir / "runtime.db")
        os.environ["KAUYAN_EPHEMERAL_DB"] = str(tmpdir / "ephemeral.db")
        os.environ.setdefault("KAUYAN_CROSS_WORKER_DB", "0")
        if worker and os.environ.get("KAUYAN_TEST_COMPANION_SHARED") != "1":
            os.environ["KAUYAN_ASSETS_DIR"] = str(tmpdir / "assets")
            os.environ["KAUYAN_TEST_COMPANION_DIR"] = str(tmpdir / "companions")
        else:
            os.environ.setdefault("KAUYAN_ASSETS_DIR", str(tmpdir / "assets"))
            os.environ.setdefault("KAUYAN_TEST_COMPANION_DIR", str(tmpdir / "companions"))
        (tmpdir / "assets").mkdir(parents=True, exist_ok=True)
        (tmpdir / "companions").mkdir(parents=True, exist_ok=True)
        config._kaoyan_test_db_tmp = tmpdir
        return

    dst = tmpdir / "system.db"
    src_con = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
    dst_con = sqlite3.connect(str(dst))
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()
    os.environ["KAUYAN_DB"] = str(dst)
    for _split_k in ("KAUYAN_CATALOG_DB", "KAUYAN_RUNTIME_DB", "KAUYAN_EPHEMERAL_DB"):
        os.environ.pop(_split_k, None)
    for mod_name, attr in (
        ("kaoyan_agent.api", "_DB"),
        ("kaoyan_agent.tools.db", "_DB"),
        ("kaoyan_agent.tools.fts", "_DB"),
        ("kaoyan_agent.engine", "_DB"),
        ("kaoyan_agent._alias", "_DB"),
    ):
        try:
            mod = importlib.import_module(mod_name)
            if hasattr(mod, attr):
                setattr(mod, attr, dst)
        except Exception:
            pass
    config._kaoyan_test_db_tmp = tmpdir


def _reset_loaded_singletons() -> None:
    """释放已加载模块的内存可变单态，防止 module 级共享 client 跨用例串扰。"""
    lim = sys.modules.get("kaoyan_agent.limits")
    if lim is not None and hasattr(lim, "reset_state"):
        try:
            lim.reset_state()
        except Exception:
            pass

    api = sys.modules.get("kaoyan_agent.api")
    if api is not None:
        tlock = getattr(api, "_THREAD_LOCK", None)
        threads = getattr(api, "_THREADS", None)
        turns = getattr(api, "_ENTITY_TURNS", None)
        if isinstance(threads, dict) and isinstance(turns, dict):
            if tlock is not None:
                with tlock:
                    threads.clear()
                    turns.clear()
            else:
                threads.clear()
                turns.clear()
        for lock_name, col_names in (
            ("_LOGIN_LOCK", ("_LOGIN_HITS",)),
            ("_IDEMP_LOCK", ("_IDEMP", "_IDEMP_BUSY")),
        ):
            lock = getattr(api, lock_name, None)
            if lock is not None:
                with lock:
                    for cname in col_names:
                        col = getattr(api, cname, None)
                        if hasattr(col, "clear"):
                            col.clear()
            else:
                for cname in col_names:
                    col = getattr(api, cname, None)
                    if hasattr(col, "clear"):
                        col.clear()

    web = sys.modules.get("kaoyan_agent.tools.web")
    if web is not None:
        cache = getattr(web, "_CACHE", None)
        if hasattr(cache, "clear"):
            cache.clear()


def _offline_http_get(*_args, **_kwargs):
    raise OSError("offline test stub: real HTTP blocked (use @pytest.mark.live)")


@pytest.fixture(autouse=True)
def _kaoyan_offline_and_singleton_guard(request, monkeypatch):
    """非 live 测试默认切断真实外网搜索等待，并在 teardown 清零进程单态。"""
    is_live = bool(request.node.get_closest_marker("live")) or (
        os.environ.get("KAUYAN_TEST_LIVE_WEB") == "1"
    )
    if not is_live:
        monkeypatch.setattr("kaoyan_agent.tools.web._relay_search_text", lambda *a, **k: [])
        monkeypatch.setattr("kaoyan_agent.tools.web._zhihu_text", lambda *a, **k: [])
        monkeypatch.setattr("kaoyan_agent.tools.web._tavily_text", lambda *a, **k: [])
        monkeypatch.setattr("kaoyan_agent.tools.web._http_get", _offline_http_get)
        try:
            monkeypatch.setattr("ddgs.DDGS.text", lambda *a, **k: [])
            monkeypatch.setattr("ddgs.DDGS.images", lambda *a, **k: [])
        except Exception:
            pass
    try:
        yield
    finally:
        _reset_loaded_singletons()


def pytest_unconfigure(config):
    tmpdir = getattr(config, "_kaoyan_test_db_tmp", None)
    if tmpdir:
        shutil.rmtree(tmpdir, ignore_errors=True)
