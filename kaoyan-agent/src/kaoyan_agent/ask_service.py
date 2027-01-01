# -*- coding: utf-8 -*-
"""ask 编排服务层（CEP-20261122-01 A3）：背压闸门与 ask 计数出 create_app 闭包。

职责（lane B 边界）：
- AskGate：并发上限 + 有界排队 + 排队总等待超时（CEP-20261121-01/F5 语义逐字
  保留）——app 级状态从闭包提升为可独立构造/测试的模块级类；N-01 支持
  ephemeral.db 跨 worker 租约后端；
- ask 计数器 _METRICS/_metrics_bump（F8 加锁语义保留），api.py re-export 保持
  既有引用面。
依赖注入替代闭包捕获；无新对外行为，HTTP/SSE 契约不变。"""
from __future__ import annotations

from collections import deque
import os
import threading
import time
from pathlib import Path

from fastapi import HTTPException

_METRICS = {"ok": 0, "rejected": 0, "error": 0, "limited": 0, "queue_wait": 0}
_METRICS_LOCK = threading.Lock()


# CEP-20261121-02 F8：递增统一走 _metrics_bump——`+=` 是读改写复合操作，
# 并发下丢计数会让 limited/queue_wait 观测失真。
def _metrics_bump(key: str) -> None:
    with _METRICS_LOCK:
        _METRICS[key] = _METRICS.get(key, 0) + 1
    try:
        from . import ephemeral_state
        ephemeral_state.metrics_inc_batch({f"ask:{key}": 1})
    except Exception:
        pass


def get_ask_metrics(eph_path: Path | None = None) -> dict[str, int]:
    """返回 ask 计数器（跨 worker 启用时优先读取集群聚合快照，单进程回退本地内存）。"""
    with _METRICS_LOCK:
        snap = dict(_METRICS)
    try:
        from . import ephemeral_state
        if ephemeral_state.cross_worker_enabled():
            agg = ephemeral_state.metrics_snapshot("ask:", path=eph_path)
            if agg:
                # F-05：跨 worker 模式以 ephemeral_state 为单一真源，避免库轮换后混用新旧计数
                for k in snap:
                    snap[k] = int(agg.get(f"ask:{k}") or 0)
    except Exception:
        pass
    return snap


def _env_int(name, default):
    try:
        return max(0, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


class AskGate:
    """ask 背压闸门：并发上限 + 有界排队 + 总等待超时。

    - KAUYAN_ASK_MAX_CONC=0 禁用（直通旧行为）；默认 4/worker；
    - 队列上限 KAUYAN_ASK_MAX_QUEUE（默认 16），超限直接 429（Retry-After）；
    - KAUYAN_ASK_QUEUE_WAIT_MAX（默认 120s，0=不限）：排队总等待超时 429；
    - acquire(job, rid)：job=None（JSON 路径）不发排队帧、不查断开，但同样
      受队上限与等待超时约束。
    调用方负责 taken()/leave() 配对，以及 429/408 时 limits.refund 回滚记账。"""

    def __init__(self, eph_path_fn=None):
        self.max = _env_int("KAUYAN_ASK_MAX_CONC", 4)
        self.queue_cap = _env_int("KAUYAN_ASK_MAX_QUEUE", 16)
        self.wait_max = _env_int("KAUYAN_ASK_QUEUE_WAIT_MAX", 120)
        self._sem = (threading.BoundedSemaphore(self.max)
                     if self.max > 0 else None)
        # W5b（P1-2 队头阻塞治理）：deep 请求先占 KAUYAN_DEEP_MAX_CONC 深槽
        # 再占总闸门——慢轨最多占用 2 个主槽，剩余主槽恒留给快轨（P50≤3s）。
        # 0=关闭；≥max 时无约束意义按关闭处理；lane 未显式传 "deep" 时
        # 完全走旧语义（默认参数向后兼容既有调用/测试）。
        self.deep_max = _env_int("KAUYAN_DEEP_MAX_CONC", 2)
        self._deep_sem = (threading.BoundedSemaphore(self.deep_max)
                          if 0 < self.deep_max < self.max else None)
        self._wait_lock = threading.Lock()
        self._waiting = [0]
        self._active = [0]
        self._eph_path_fn = eph_path_fn
        self._held_main: deque[str] = deque()
        self._held_deep: deque[str] = deque()
        self._held_main_by_rid: dict[str, str] = {}
        self._held_deep_by_rid: dict[str, str] = {}
        # GUEST-20261204 / GEMINI-F10: track guest leases per (owner, rid) so
        # guest_max > 1 never overwrites, and renew all DB leases (main/deep/guest)
        # via a single shared daemon thread.
        self.guest_max = _env_int("KAUYAN_GUEST_MAX_CONC", 1)
        self._held_guest: dict[tuple[str, str], str] = {}
        self._held_guest_by_owner: dict[str, deque[tuple[str, str]]] = {}
        self._guest_local: dict[str, int] = {}
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._hb_interval = 0.0

    def _ensure_heartbeat(self, db) -> None:
        ttl = float(getattr(db, "lease_ttl", 300.0))
        interval = max(0.05, min(60.0, ttl / 5.0))
        with self._wait_lock:
            self._hb_interval = interval
            if self._hb_thread is not None and self._hb_thread.is_alive():
                return
            self._hb_stop.clear()

            def beat() -> None:
                while True:
                    with self._wait_lock:
                        wait_s = self._hb_interval or 1.0
                    if self._hb_stop.wait(wait_s):
                        return
                    with self._wait_lock:
                        sids = (
                            list(self._held_main)
                            + list(self._held_deep)
                            + list(self._held_guest.values())
                        )
                    if not sids:
                        continue
                    cur_db = self._db_backend()
                    if cur_db is None:
                        continue
                    try:
                        cur_db.renew_many(sids)
                    except Exception:
                        continue

            t = threading.Thread(target=beat, name="askgate-lease-hb", daemon=True)
            t.start()
            self._hb_thread = t

    def _db_backend(self):
        if self._eph_path_fn is None:
            return None
        from . import ephemeral_state
        if not ephemeral_state.cross_worker_enabled():
            return None
        try:
            ttl = float(os.environ.get("KAUYAN_GATE_LEASE_TTL", "300") or "300")
        except ValueError:
            ttl = 300.0
        return ephemeral_state.DbGateBackend(
            Path(self._eph_path_fn()), lease_ttl=max(0.2, ttl))

    def active(self) -> int:
        db = self._db_backend()
        if db is not None:
            return db.active_count("main")
        return self._active[0]

    def waiting(self) -> int:
        db = self._db_backend()
        if db is not None:
            return db.wait_count()
        return self._waiting[0]

    def taken(self) -> None:
        with self._wait_lock:
            self._active[0] += 1

    def acquire(self, job, rid, lane=None, owner: str = "") -> None:
        """统一闸门：满载先排队（SSE 在 job 上发 queue 帧），拿到名额才返回。

        lane="deep" 且深槽启用时先占深槽再占主槽（W5b 分轨）；429/408 异常时
        已占的深槽在内部释放，调用方照旧只对成功路径做 leave() 配对。
        超队上限/总等待超时 → HTTPException(429)；客户端断开（job.should_stop）
        → 408。job=None（JSON 路径）不发排队帧、不查断开。"""
        if self._sem is None:
            # Guest one-in-flight is independent of the main concurrency cap;
            # KAUYAN_ASK_MAX_CONC=0 must not silently disable it.
            db = self._db_backend()
            if db is not None:
                self._acquire_guest_db(db, owner, rid)
            else:
                self._acquire_guest_local(owner, rid)
            return
        db = self._db_backend()
        if db is not None:
            deep_sid: str | None = None
            if lane == "deep" and self._deep_sem is not None:
                deep_sid = self._acquire_db_one(db, "deep", self.deep_max, job, rid)
            try:
                main_sid = self._acquire_db_one(db, "main", self.max, job, rid)
            except BaseException:
                if deep_sid:
                    db.release(deep_sid)
                raise
            try:
                self._acquire_guest_db(db, owner, rid)
            except BaseException:
                db.release(main_sid)
                if deep_sid:
                    db.release(deep_sid)
                raise
            with self._wait_lock:
                self._held_main.append(main_sid)
                if rid:
                    self._held_main_by_rid[str(rid)] = main_sid
                if deep_sid:
                    self._held_deep.append(deep_sid)
                    if rid:
                        self._held_deep_by_rid[str(rid)] = deep_sid
            self._ensure_heartbeat(db)
            return
        deep_taken = False
        if lane == "deep" and self._deep_sem is not None:
            self._acquire_one(self._deep_sem, job, rid)
            deep_taken = True
        main_taken = False
        try:
            self._acquire_one(self._sem, job, rid)
            main_taken = True
            self._acquire_guest_local(owner, rid)
        except BaseException:
            if main_taken and self._sem is not None:
                self._sem.release()
            if deep_taken:               # 主槽排队 429/408 时深槽不泄漏
                self._deep_sem.release()
            raise

    def _guest_owner(self, owner: str) -> bool:
        # One-in-flight applies to the signed guest session only. Legacy d:/ip:
        # calls keep their historical concurrency (campus NAT / load tests share
        # one IP and must not be serialized by the guest cap).
        return bool(owner) and owner.startswith("g:")

    def _acquire_guest_db(self, db, owner: str, rid: str) -> None:
        if not self._guest_owner(owner) or self.guest_max <= 0:
            return
        sid = db.try_acquire(f"guest:{owner}", self.guest_max)
        if sid:
            key = (owner, str(rid or sid))
            with self._wait_lock:
                self._held_guest[key] = sid
                self._held_guest_by_owner.setdefault(owner, deque()).append(key)
            self._ensure_heartbeat(db)
            return
        _metrics_bump("limited")
        raise HTTPException(
            status_code=429, detail="游客同时只能进行一个问答，请等待当前回答结束",
            headers={"Retry-After": "2", "X-Request-ID": rid,
                     "X-Upgrade-Required": "1"})

    def _acquire_guest_local(self, owner: str, rid: str) -> None:
        if not self._guest_owner(owner) or self.guest_max <= 0:
            return
        with self._wait_lock:
            cur = self._guest_local.get(owner, 0)
            if cur >= self.guest_max:
                _metrics_bump("limited")
                raise HTTPException(
                    status_code=429,
                    detail="游客同时只能进行一个问答，请等待当前回答结束",
                    headers={"Retry-After": "2", "X-Request-ID": rid,
                             "X-Upgrade-Required": "1"})
            self._guest_local[owner] = cur + 1

    def _release_guest(self, db, owner: str, rid: str | None = None) -> None:
        if not self._guest_owner(owner):
            return
        if db is not None:
            sid: str | None = None
            with self._wait_lock:
                if rid:
                    key = (owner, str(rid))
                    sid = self._held_guest.pop(key, None)
                    q = self._held_guest_by_owner.get(owner)
                    if q is not None:
                        try:
                            q.remove(key)
                        except ValueError:
                            pass
                        if not q:
                            self._held_guest_by_owner.pop(owner, None)
                if sid is None:
                    q = self._held_guest_by_owner.get(owner)
                    if q:
                        key = q.popleft()
                        sid = self._held_guest.pop(key, None)
                        if not q:
                            self._held_guest_by_owner.pop(owner, None)
            if sid:
                db.release(sid)
            return
        with self._wait_lock:
            cur = self._guest_local.get(owner, 0)
            if cur <= 1:
                self._guest_local.pop(owner, None)
            else:
                self._guest_local[owner] = cur - 1

    def _acquire_db_one(self, db, kind: str, cap: int, job, rid: str) -> str:
        sid = db.try_acquire(kind, cap)
        if sid:
            return sid
        wid = db.enter_wait()
        _metrics_bump("queue_wait")
        try:
            pos = db.wait_count()
            if self.queue_cap and pos > self.queue_cap:
                _metrics_bump("limited")
                raise HTTPException(
                    status_code=429, detail="当前提问人数较多，请稍后再试",
                    headers={"Retry-After": "2", "X-Request-ID": rid})
            deadline = (time.monotonic() + self.wait_max
                        if self.wait_max > 0 else None)
            last_emit = time.monotonic()
            if job is not None:
                job.emit("queue", {"position": pos, "retry_after": 2})
            attempt = 0
            while True:
                sid = db.try_acquire(kind, cap)
                if sid:
                    return sid
                if job is not None and job.should_stop():
                    raise HTTPException(status_code=408, detail="连接已取消",
                                        headers={"X-Request-ID": rid})
                now = time.monotonic()
                if deadline is not None and now > deadline:
                    _metrics_bump("limited")
                    raise HTTPException(
                        status_code=429, detail="排队超时，请稍后再试",
                        headers={"Retry-After": "5", "X-Request-ID": rid})
                if job is not None and now - last_emit >= 1.0:
                    job.emit("queue", {"position": db.wait_count(),
                                       "retry_after": 1})
                    last_emit = now
                # 抖动退避（50ms → 100ms → 200ms），降低 ephemeral.db 排队写锁争用
                delay = min(0.20, 0.05 * (2 ** min(attempt, 2))) + (hash(rid) % 17) * 0.002
                attempt += 1
                time.sleep(delay)
        finally:
            db.release(wid)

    def _acquire_one(self, sem, job, rid) -> None:
        """单信号量排队体（原 acquire 逻辑按信号量参数化，语义逐字保留）。"""
        if sem.acquire(blocking=False):
            return
        pos = self._wait_enter()
        _metrics_bump("queue_wait")
        try:
            if self.queue_cap and pos > self.queue_cap:
                _metrics_bump("limited")
                raise HTTPException(
                    status_code=429, detail="当前提问人数较多，请稍后再试",
                    headers={"Retry-After": "2", "X-Request-ID": rid})
            deadline = (time.monotonic() + self.wait_max
                        if self.wait_max > 0 else None)
            if job is not None:
                job.emit("queue", {"position": pos, "retry_after": 2})
            while not sem.acquire(timeout=1.0):
                if job is not None and job.should_stop():
                    raise HTTPException(status_code=408, detail="连接已取消",
                                        headers={"X-Request-ID": rid})
                if deadline is not None and time.monotonic() > deadline:
                    _metrics_bump("limited")
                    raise HTTPException(
                        status_code=429, detail="排队超时，请稍后再试",
                        headers={"Retry-After": "5", "X-Request-ID": rid})
                if job is not None:
                    job.emit("queue", {"position": self._wait_position(),
                                       "retry_after": 1})
        finally:
            self._wait_exit()

    def leave(self, lane=None, owner: str = "", rid: str | None = None) -> None:
        """与 acquire 配对释放；lane="deep" 时额外释放深槽（W5b 分轨）。"""
        db = self._db_backend()
        if db is not None:
            main_sid: str | None = None
            deep_sid: str | None = None
            with self._wait_lock:
                self._active[0] = max(0, self._active[0] - 1)
                if rid is not None:
                    rid_s = str(rid)
                    if rid_s in self._held_main_by_rid:
                        main_sid = self._held_main_by_rid.pop(rid_s)
                        try:
                            self._held_main.remove(main_sid)
                        except ValueError:
                            pass
                elif self._held_main:
                    main_sid = self._held_main.popleft()
                if lane == "deep":
                    if rid is not None:
                        rid_s = str(rid)
                        if rid_s in self._held_deep_by_rid:
                            deep_sid = self._held_deep_by_rid.pop(rid_s)
                            try:
                                self._held_deep.remove(deep_sid)
                            except ValueError:
                                pass
                    elif self._held_deep:
                        deep_sid = self._held_deep.popleft()
            db.release(main_sid)
            if deep_sid:
                db.release(deep_sid)
            self._release_guest(db, owner, rid=rid)
            return
        with self._wait_lock:
            self._active[0] = max(0, self._active[0] - 1)
        if self._sem is not None:
            self._sem.release()
        if lane == "deep" and self._deep_sem is not None:
            self._deep_sem.release()
        self._release_guest(None, owner, rid=rid)

    def _wait_enter(self) -> int:
        with self._wait_lock:
            self._waiting[0] += 1
            return self._waiting[0]

    def _wait_position(self) -> int:
        with self._wait_lock:
            return self._waiting[0]

    def _wait_exit(self) -> None:
        with self._wait_lock:
            self._waiting[0] = max(0, self._waiting[0] - 1)
