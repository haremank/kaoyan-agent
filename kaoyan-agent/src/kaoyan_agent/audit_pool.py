# -*- coding: utf-8 -*-
"""结果审核有界池（PERF-CONC-20261124-01）。

为什么需要：`audit_node` 此前在 ask 的并发名额内同步等一次 LLM 调用
（info → audit → verifier）。10 并发 Mock LLM 实测 p95 首 token 24.5s
（红线 15s）；单变量归因 `KY_AUDIT_VERIFY=0` 即降到 7.6s——名额被「等模型」
占住，队列周转率被拖慢约 3 倍。记忆抽取早已走有界异步池（api._MEM_POOL），
本模块给审核同样的待遇：图在正文流式输出后立即结束并释放名额，审核在
本池执行。

职责边界：
- 只做「执行 + 有界 + 计数」，不含审核语义——判定仍由 `audit.audit_verify`
  这一个实现完成（不与同步路径分叉出第二份逻辑）。
- 满队丢弃并计数（`verify|dropped`），与记忆抽取 `extract|dropped` 同款；
  fail-open：审核未执行不比现状差（skip 路径本就存在）。
- 线程数与排队上限走 env，便于测试缩短覆盖；默认与记忆池对齐（2 线程）。
"""
from __future__ import annotations

import atexit
import os
import threading
from concurrent.futures import ThreadPoolExecutor

_LOCK = threading.Lock()
_STATE: dict = {"pool": None, "cfg": None, "slots": None, "inflight": 0}


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def _config() -> tuple[int, int]:
    """(线程数, 排队上限)。每次读取——测试可用 monkeypatch.setenv 覆盖。"""
    return (_env_int("KAUYAN_AUDIT_WORKERS", 2),
            _env_int("KAUYAN_AUDIT_QUEUE", 32))


def inflight() -> int:
    """在途任务数（运行中 + 排队中），观测面用。"""
    with _LOCK:
        return _STATE["inflight"]


def _reset() -> None:
    """配置变更后重建池。在途任务不等待（wait=False），避免卡住调用方；
    它们跑完自行归还到旧信号量，不再影响新池。"""
    with _LOCK:
        old = _STATE["pool"]
        _STATE.update(pool=None, cfg=None, slots=None)
    if old is not None:
        old.shutdown(wait=False)


def _ensure() -> tuple[ThreadPoolExecutor, threading.BoundedSemaphore]:
    cfg = _config()
    with _LOCK:
        if _STATE["pool"] is None or _STATE["cfg"] != cfg:
            old = _STATE["pool"]
            # ThreadPoolExecutor 自身的队列是无界的：上限必须由信号量在
            # submit 之前拿住——拿到才入队，任务结束才归还。
            # 配额 = 线程数 + 排队上限：满载时最多再排 queue 个，多了直接丢弃。
            _STATE.update(
                pool=ThreadPoolExecutor(max_workers=cfg[0],
                                        thread_name_prefix="audit"),
                cfg=cfg,
                slots=threading.BoundedSemaphore(cfg[0] + cfg[1]))
            if old is not None:
                old.shutdown(wait=False)
        return _STATE["pool"], _STATE["slots"]


def submit(fn, *args) -> str:
    """提交审核任务。返回 "submitted" | "dropped"。

    dropped：在途数已达上限，或线程创建失败等不可恢复错误——本轮审核
    不执行（调用方按 skip 处理），绝不把异常抛到答案流。
    """
    pool, slots = _ensure()
    if not slots.acquire(blocking=False):
        return "dropped"

    def _release():
        slots.release()
        with _LOCK:
            _STATE["inflight"] -= 1

    def _run():
        try:
            fn(*args)
        finally:
            _release()

    with _LOCK:
        _STATE["inflight"] += 1
    try:
        pool.submit(_run)
    except RuntimeError:           # shutdown 后提交 / 线程资源耗尽
        _release()
        return "dropped"
    return "submitted"


def drain(timeout: float | None = None) -> bool:
    """等在途任务收尾（测试与进程退出用）。返回是否在 timeout 内排空。

    shutdown 后池不可再提交——必须摘掉引用，否则 `_ensure` 认为池仍在而
    不重建，此后所有审核被永久丢弃（自测 RECYCLE 坏例）。"""
    with _LOCK:
        pool = _STATE["pool"]
        _STATE.update(pool=None, cfg=None, slots=None)
    if pool is None:
        return True
    if timeout is None:
        pool.shutdown(wait=True)
        return True
    done = threading.Event()

    def _wait():
        pool.shutdown(wait=True)
        done.set()

    threading.Thread(target=_wait, daemon=True).start()
    return done.wait(timeout)


atexit.register(lambda: drain())
