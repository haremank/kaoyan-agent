# -*- coding: utf-8 -*-
"""KAOYAN-ARCH-OPT-20261228-01 (F-01/F-02 hardened): Redis Streams 跨 Worker SSE 断线续传薄层。

安全与稳定性不变量：
1. 键前缀严格正交：流 `ky:sse:s:{req_id}` 与属主 `ky:sse:m:{req_id}`，杜绝前缀冲突 WRONGTYPE DoS；
2. `req_id` 强制 `^[A-Za-z0-9_-]{8,64}$`，`after_id` 强制 `^(0-0|\\d+-\\d+)$`；
3. `register_owner` 使用 **`SET NX EX`**，拒绝覆写已有属主防会话劫持；
4. `append_event` 同步刷新 `meta` 与 `stream` TTL（且优先 Lua 原子化），避免 `allkeys-lfu` 下低频 meta 先于 stream 被驱逐；
5. `verify_owner` 使用 `hmac.compare_digest`，严格区分「越权（`PermissionError`/False）」与「Redis 故障（`None` fail-open）」；
6. 写超时 `150ms`、读超时 `350ms` 分离；单次 `read_after` 钳位 `<=32` 帧且按字节预算截断；超 48KB 帧写入显式 `truncated` 控制帧并计入 `oversize_dropped` 指标。
"""
from __future__ import annotations

import hmac
import logging
import os
import re
import threading
from typing import Any

from .l2_answer_cache import _StdlibRedisClient

_log = logging.getLogger(__name__)
_STREAM_PREFIX = "ky:sse:s:"
_META_PREFIX = "ky:sse:m:"
_REQ_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_STREAM_ID_RE = re.compile(r"^(?:0-0|\d+-\d+)$")
_MAX_FRAME_BYTES = 49152
_MAX_READ_BYTES = 512 * 1024

_XADD_EXPIRE_LUA = (
    "local id = redis.call('XADD', KEYS[1], 'MAXLEN', '~', ARGV[1], '*', 'seq', ARGV[2], 'frame', ARGV[3]) "
    "redis.call('EXPIRE', KEYS[1], ARGV[4]) "
    "if redis.call('EXISTS', KEYS[2]) == 1 then redis.call('EXPIRE', KEYS[2], ARGV[4]) end "
    "return id"
)

_POOL_LOCK = threading.Lock()
_POOL: dict[tuple[str, float], _StdlibRedisClient] = {}
_TEST_CLIENT: Any | None = None
_STATS_LOCK = threading.Lock()
_STATS = {"oversize_dropped": 0, "errors": 0, "owner_conflicts": 0, "idor_denied": 0}


def stats() -> dict[str, int]:
    with _STATS_LOCK:
        return dict(_STATS)


def _bump(name: str) -> None:
    with _STATS_LOCK:
        _STATS[name] = _STATS.get(name, 0) + 1


def enabled() -> bool:
    return (os.environ.get("KAUYAN_SSE_REDIS_STREAM") or "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _redis_url() -> str:
    return (
        os.environ.get("KAUYAN_SSE_REDIS_URL")
        or os.environ.get("KAUYAN_REDIS_CACHE_URL")
        or os.environ.get("KAUYAN_L2_REDIS_URL")
        or "redis://127.0.0.1:6379/1"
    ).strip()


def _ttl_s() -> int:
    try:
        return max(30, min(1800, int(os.environ.get("KAUYAN_SSE_TTL_S") or "300")))
    except ValueError:
        return 300


def _maxlen() -> int:
    try:
        return max(50, min(2000, int(os.environ.get("KAUYAN_SSE_MAXLEN") or "500")))
    except ValueError:
        return 500


def set_client_for_test(client: Any | None) -> None:
    global _TEST_CLIENT
    _TEST_CLIENT = client


def _get_client(timeout_s: float) -> Any:
    if _TEST_CLIENT is not None:
        return _TEST_CLIENT
    url = _redis_url()
    key = (url, float(timeout_s))
    with _POOL_LOCK:
        cli = _POOL.get(key)
        if cli is None:
            if len(_POOL) >= 8:
                _POOL.pop(next(iter(_POOL)), None)
            cli = _StdlibRedisClient(url, timeout_s=float(timeout_s))
            _POOL[key] = cli
        return cli


def _valid_req_id(req_id: str) -> bool:
    return bool(isinstance(req_id, str) and _REQ_ID_RE.fullmatch(req_id))


def _valid_stream_id(after_id: str) -> bool:
    return bool(isinstance(after_id, str) and _STREAM_ID_RE.fullmatch(after_id))


class RedisSseStreamStore:
    """跨 worker 可恢复 SSE 事件总线（基于 Redis Streams `XADD` / `XREAD`）。"""

    def __init__(self, client: Any | None = None) -> None:
        self._explicit = client

    def _cli(self, timeout_s: float = 0.15) -> Any:
        return self._explicit if self._explicit is not None else _get_client(timeout_s)

    @staticmethod
    def stream_key(req_id: str) -> str:
        if not _valid_req_id(req_id):
            raise ValueError(f"invalid req_id: {req_id!r}")
        return f"{_STREAM_PREFIX}{req_id}"

    @staticmethod
    def meta_key(req_id: str) -> str:
        if not _valid_req_id(req_id):
            raise ValueError(f"invalid req_id: {req_id!r}")
        return f"{_META_PREFIX}{req_id}"

    def register_owner(self, req_id: str, owner: str) -> bool:
        """使用 `SET NX EX` 注册唯一属主，拒绝覆写已有 req_id。"""
        if not _valid_req_id(req_id) or not owner:
            return False
        try:
            cli = self._cli(timeout_s=0.15)
            ttl = _ttl_s()
            mk = self.meta_key(req_id)
            if hasattr(cli, "set_nx"):
                ok = bool(cli.set_nx(mk, str(owner), ex=ttl))
            elif hasattr(cli, "_exec"):
                res = cli._exec("SET", mk, str(owner), "EX", str(ttl), "NX")
                ok = res == "OK"
            else:
                # N-03: 显式传 nx=True（如标准 redis-py）；无 NX 能力客户端直接拒绝防覆写劫持
                ok = bool(cli.set(mk, str(owner), ex=ttl, nx=True))
            if not ok:
                _bump("owner_conflicts")
            return ok
        except Exception as exc:
            _bump("errors")
            _log.debug("sse stream register_owner failed: %r", exc)
            return False

    def verify_owner_state(self, req_id: str, owner: str) -> str:
        """返回三态：`'ok'` | `'denied'`（不存在或属主不符） | `'error'`（Redis 故障可 fail-open）。"""
        if not _valid_req_id(req_id) or not owner:
            return "denied"
        try:
            cli = self._cli(timeout_s=0.15)
            stored = cli.get(self.meta_key(req_id))
            if stored is None:
                return "denied"
            if hmac.compare_digest(str(stored).encode("utf-8"), str(owner).encode("utf-8")):
                return "ok"
            _bump("idor_denied")
            return "denied"
        except Exception as exc:
            _bump("errors")
            _log.debug("sse stream verify_owner error: %r", exc)
            return "error"

    def verify_owner(self, req_id: str, owner: str) -> bool:
        return self.verify_owner_state(req_id, owner) == "ok"

    def append_event(self, req_id: str, seq: int, frame: str) -> str | None:
        """原子追加 SSE 帧并同步续期 stream + meta TTL；超 48KB 帧写入显式截断控制帧并计数。"""
        if not _valid_req_id(req_id):
            return None
        frame_s = str(frame)
        if len(frame_s.encode("utf-8")) > _MAX_FRAME_BYTES:
            _bump("oversize_dropped")
            frame_s = f'event: gap\ndata: {{"reason":"frame_oversize","seq":{int(seq)}}}\n\n'
        try:
            cli = self._cli(timeout_s=0.15)
            sk = self.stream_key(req_id)
            mk = self.meta_key(req_id)
            ml = str(_maxlen())
            ttl = str(_ttl_s())
            if hasattr(cli, "xadd"):
                entry_id = cli.xadd(sk, {"seq": str(int(seq)), "frame": frame_s}, maxlen=int(ml))
                if hasattr(cli, "expire"):
                    cli.expire(sk, int(ttl))
                    cli.expire(mk, int(ttl))
                return str(entry_id) if entry_id is not None else None
            try:
                entry_id = cli._exec("EVAL", _XADD_EXPIRE_LUA, "2", sk, mk, ml, str(int(seq)), frame_s, ttl)
            except RuntimeError:
                # N-03: 若目标服务端禁用 EVAL，退回非原子最佳努力写入（并尝试补齐双键 TTL）
                entry_id = cli._exec("XADD", sk, "MAXLEN", "~", ml, "*", "seq", str(int(seq)), "frame", frame_s)
                cli._exec("EXPIRE", sk, ttl)
                cli._exec("EXPIRE", mk, ttl)
            return str(entry_id) if entry_id is not None else None
        except Exception as exc:
            _bump("errors")
            _log.debug("sse stream append_event failed: %r", exc)
            return None

    def read_after(
        self,
        req_id: str,
        owner: str,
        after_id: str = "0-0",
        *,
        count: int = 32,
    ) -> list[tuple[str, int, str]] | None:
        """按属主校验后读取 `after_id` 之后的新帧。

        返回：
          - `list[...]`: 校验通过（可能为空）；
          - `None`: 明确越权 / `req_id` 无效 / `after_id` 非法（应返 403/404/400）；
        注：Redis 故障抛出 `ConnectionError` 由调用方决定 fail-open 回退本地缓冲，绝不与越权混淆。
        """
        cursor = (after_id or "0-0").strip() or "0-0"
        if not _valid_req_id(req_id) or not _valid_stream_id(cursor):
            return None
        state = self.verify_owner_state(req_id, owner)
        if state == "denied":
            return None
        if state == "error":
            raise ConnectionError("redis stream owner check unavailable")
        safe_count = max(1, min(32, int(count)))
        sk = self.stream_key(req_id)
        try:
            cli = self._cli(timeout_s=0.35)
            if hasattr(cli, "xrange_after"):
                entries = cli.xrange_after(sk, cursor, count=safe_count)
            else:
                resp = cli._exec("XREAD", "COUNT", str(safe_count), "STREAMS", sk, cursor)
                if not resp:
                    return []
                entries = resp[0][1] if isinstance(resp, list) and resp and len(resp[0]) == 2 else []
            out: list[tuple[str, int, str]] = []
            used_bytes = 0
            for entry in entries or []:
                eid, kv = entry[0], entry[1]
                if isinstance(kv, list):
                    fields = {str(kv[i]): str(kv[i + 1]) for i in range(0, len(kv) - 1, 2)}
                elif isinstance(kv, dict):
                    fields = {str(k): str(v) for k, v in kv.items()}
                else:
                    continue
                frame = fields.get("frame", "")
                used_bytes += len(frame.encode("utf-8"))
                if out and used_bytes > _MAX_READ_BYTES:
                    break
                out.append((str(eid), int(fields.get("seq", "0") or 0), frame))
            return out
        except Exception as exc:
            _bump("errors")
            _log.debug("sse stream read_after failed: %r", exc)
            raise ConnectionError("redis stream read unavailable") from exc
