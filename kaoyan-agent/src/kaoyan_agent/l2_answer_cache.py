# -*- coding: utf-8 -*-
"""Phase 4：Redis L2 无状态确定性精确槽位答案缓存（零新依赖，纯标准库 RESP2）。

安全红线（响应 Google Web 红队审计）：
1. 仅限严格无状态单轮 `info` 查分请求：
   `intent == "info"`、无 `memory`、无 `episodic_tail`、无 `history`、
   无 `images`、未触发联网检索、`citations` 非空、`verifier` 未阻断。
2. 版本化精确槽位键：
   `ky:ans:v1:{data_rev}:{prompt_rev}:{sha256(canonical_slots_and_dims)}`
   绝不使用向量模糊匹配，且包含规范化问句与全部查询过滤维度，杜绝跨校/跨口径污染。
3. 与限流脚本 `rl:*` 键空间严格隔离；单值上限 `32KB`；TTL 默认 `6h ±10%` 抖动。
4. 默认关闭（`KAUYAN_L2_ANSWER_CACHE=0`），读写强制 `<=50ms` 超时与 fail-open 降级。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import socket
import ssl
import threading
import time
import weakref
from contextlib import contextmanager
from typing import Any
from urllib.parse import unquote, urlparse

_log = logging.getLogger(__name__)

_KEY_PREFIX = "ky:ans:v1:"
_CLIENT_LOCK = threading.Lock()
_INJECTED_CLIENT: Any | None = None
_STATS_LOCK = threading.Lock()
_STATS = {"hits": 0, "misses": 0, "puts": 0, "skips": 0, "errors": 0, "coalesced": 0}
_REV_CACHE: tuple[float, str] | None = None
_SF_LOCK = threading.Lock()
_SF_EVENTS: dict[str, threading.Event] = {}


def enabled() -> bool:
    return (os.environ.get("KAUYAN_L2_ANSWER_CACHE") or "0").strip().lower() in (
        "1", "true", "yes", "on"
    )


def _ttl_seconds() -> int:
    try:
        raw = int(os.environ.get("KAUYAN_L2_TTL_S") or "21600")
    except ValueError:
        raw = 21600
    base = max(60, min(86400, raw))
    jitter = int(base * 0.1)
    return max(60, random.randint(base - jitter, base + jitter)) if jitter > 0 else base


def _timeout_s() -> float:
    try:
        ms = float(os.environ.get("KAUYAN_L2_TIMEOUT_MS") or "50")
    except ValueError:
        ms = 50.0
    return max(0.01, min(0.5, ms / 1000.0))


def _max_bytes() -> int:
    try:
        v = int(os.environ.get("KAUYAN_L2_MAX_BYTES") or "32768")
    except ValueError:
        v = 32768
    return max(256, min(131072, v))


def _redis_url() -> str:
    """可丢弃答案缓存 Redis 连接串（优先 `KAUYAN_REDIS_CACHE_URL`，兼容 `KAUYAN_L2_REDIS_URL` / `REDIS_URL`）。"""
    return (
        os.environ.get("KAUYAN_REDIS_CACHE_URL")
        or os.environ.get("KAUYAN_L2_REDIS_URL")
        or os.environ.get("REDIS_URL")
        or "redis://127.0.0.1:6379/1"
    ).strip()


def _bump(field: str) -> None:
    with _STATS_LOCK:
        _STATS[field] = _STATS.get(field, 0) + 1


def stats() -> dict[str, int]:
    with _STATS_LOCK:
        return dict(_STATS)


def reset_stats() -> None:
    with _STATS_LOCK:
        for k in list(_STATS):
            _STATS[k] = 0


def set_client_for_test(client: Any | None) -> None:
    """单测注入假 Redis 客户端（需支持 `get(key)` 与 `set(key, val, ex=ttl)`）。"""
    global _INJECTED_CLIENT
    with _CLIENT_LOCK:
        _INJECTED_CLIENT = client


def _encode_resp(*parts: str | bytes) -> bytes:
    buf = [f"*{len(parts)}\r\n".encode("ascii")]
    for p in parts:
        raw = p if isinstance(p, bytes) else str(p).encode("utf-8")
        buf.append(f"${len(raw)}\r\n".encode("ascii"))
        buf.append(raw)
        buf.append(b"\r\n")
    return b"".join(buf)


def _read_line(rfile) -> bytes:
    line = rfile.readline(65536)
    if not line or not line.endswith(b"\r\n"):
        raise ConnectionError("truncated RESP line")
    return line[:-2]


def _read_resp(rfile, max_bulk_bytes: int = 131072) -> Any:
    line = _read_line(rfile)
    prefix = line[:1]
    body = line[1:]
    if prefix == b"+":
        return body.decode("utf-8", errors="replace")
    if prefix == b"-":
        raise RuntimeError(body.decode("utf-8", errors="replace"))
    if prefix == b":":
        return int(body)
    if prefix == b"$":
        n = int(body)
        if n < 0:
            return None
        if n > max_bulk_bytes:
            raise ValueError(f"RESP bulk string exceeds limit: {n} > {max_bulk_bytes}")
        data = rfile.read(n + 2)
        if len(data) < n + 2 or data[n:n + 2] != b"\r\n":
            raise ConnectionError("truncated or malformed RESP bulk string")
        return data[:n].decode("utf-8")
    if prefix == b"*":
        count = int(body)
        if count < 0:
            return None
        if count > 256:
            raise ValueError(f"RESP array exceeds limit: {count}")
        return [_read_resp(rfile, max_bulk_bytes=max_bulk_bytes) for _ in range(count)]
    raise ValueError(f"unsupported RESP prefix: {prefix!r}")


class _StdlibRedisClient:
    """极简无依赖 RESP2 客户端（强制 <=50ms 总超时）。

    连接策略（KAOYAN-AUDIT-OPT-20261227-01 S1-b）：每线程一条**复用**连接，借出前做
    健康检查（连接上有未读数据或已过空闲窗口则丢弃重建），任何异常即丢弃不归还。
    此前每条命令都 `create_connection` + `close`：被 `jwks_auth` 复用后每个带 JWT
    的请求都建一次短连接，高并发下逼近 ephemeral port / TIME_WAIT 上限。
    单调总 deadline 由 `_exec` 用 `settimeout(remaining)` 逐步收紧保证。
    """

    _MAX_IDLE_S = 30.0

    def __init__(self, url: str, timeout_s: float) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in ("redis", "rediss"):
            raise ValueError(f"unsupported redis scheme: {parsed.scheme}")
        self.host = parsed.hostname or "127.0.0.1"
        self.port = int(parsed.port or 6379)
        self.password = unquote(parsed.password) if parsed.password else None
        self.username = unquote(parsed.username) if parsed.username else None
        # db 解析 fail-closed：此前 `lstrip("/")` 后非数字静默落回 db 0——URL 写成
        # `redis://h:6379/1/` 会把 L2 缓存混进鉴权库。现在只接受空路径或纯整数，
        # 其它形态直接报错。
        db_s = (parsed.path or "").strip("/")
        if db_s == "":
            self.db = 0
        elif db_s.isdigit():
            self.db = int(db_s)
        else:
            raise ValueError(f"unsupported redis db path: {parsed.path!r}")
        self.use_tls = parsed.scheme == "rediss"
        self.timeout_s = timeout_s
        self._local = threading.local()
        self._socks_lock = threading.Lock()
        # WeakSet：短命线程退出后 threading.local 释放引用，socket 随即被 GC 关闭，避免 FD 泄漏（RES-1）。
        self._tracked_socks: weakref.WeakSet[socket.socket] = weakref.WeakSet()

    @staticmethod
    def _remaining(deadline: float) -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("redis command deadline exceeded")
        return rem

    def _track_sock(self, sock: socket.socket) -> None:
        with self._socks_lock:
            self._tracked_socks.add(sock)

    def _untrack_and_close(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        with self._socks_lock:
            self._tracked_socks.discard(sock)
        try:
            sock.close()
        except OSError:
            pass

    def close_all(self) -> None:
        """尽力关闭本客户端跨线程已建立的复用连接（供池驱逐/退出调用）。"""
        with self._socks_lock:
            socks = list(self._tracked_socks)
            self._tracked_socks.clear()
        for s in socks:
            try:
                s.close()
            except OSError:
                pass
        self._local = threading.local()

    def _new_sock(self, deadline: float) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=self._remaining(deadline))
        try:
            sock.settimeout(self._remaining(deadline))
            if self.use_tls:
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(sock, server_hostname=self.host)
                sock.settimeout(self._remaining(deadline))
            self._handshake(sock, deadline)
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise
        self._track_sock(sock)
        return sock

    def _handshake(self, sock: socket.socket, deadline: float) -> None:
        with sock.makefile("rb") as rfile:
            _max_bulk = _max_bytes() * 2
            if self.password:
                sock.settimeout(self._remaining(deadline))
                if self.username:
                    sock.sendall(_encode_resp("AUTH", self.username, self.password))
                else:
                    sock.sendall(_encode_resp("AUTH", self.password))
                _read_resp(rfile, max_bulk_bytes=_max_bulk)
            if self.db > 0:
                sock.settimeout(self._remaining(deadline))
                sock.sendall(_encode_resp("SELECT", str(self.db)))
                _read_resp(rfile, max_bulk_bytes=_max_bulk)

    def _acquire(self, deadline: float) -> tuple[socket.socket, bool]:
        """取一条可用连接。返回 (sock, fresh)。

        不再在借出前发同步 `PING` 或 `MSG_PEEK`（后者在 Python `ssl.SSLSocket`
        上会直接抛 ValueError，前者给每条命令平添 1 RTT）：改为直接复用未超时连接，
        若对端已断开则在 `_exec` 捕获连接类异常后单次重连重试。"""
        slot = getattr(self._local, "sock", None)
        now = time.monotonic()
        if slot is not None:
            sock, last_ok = slot
            try:
                if sock.fileno() >= 0 and (now - last_ok) <= self._MAX_IDLE_S:
                    sock.settimeout(self._remaining(deadline))
                    return sock, False
            except TimeoutError:
                raise
            except (OSError, ValueError):
                pass
            self._untrack_and_close(sock)
            self._local.sock = None
        return self._new_sock(deadline), True

    def _release(self, sock: socket.socket) -> None:
        self._local.sock = (sock, time.monotonic())

    def _discard(self, sock: socket.socket | None) -> None:
        self._untrack_and_close(sock)
        self._local.sock = None

    def _exec(self, *cmd: str | bytes) -> Any:
        deadline = time.monotonic() + self.timeout_s
        sock, fresh = self._acquire(deadline)
        c0 = cmd[0] if cmd else ""
        cmd_name = (
            c0.decode("ascii", "ignore").upper()
            if isinstance(c0, bytes)
            else (c0.upper() if isinstance(c0, str) else "")
        )
        can_retry = (not fresh) and cmd_name in ("GET", "MGET", "SET")
        try:
            rem = self._remaining(deadline)
            # 复用连接若被对端静默半关（NAT/代理/单请求服务未关 rf），首跳仅占一半预算，
            # 留出另一半预算给单次重连重试；全程零额外 PING、零 MSG_PEEK（TLS 安全）。
            first_tmo = rem * 0.5 if (can_retry and rem > 0.005) else rem
            sock.settimeout(first_tmo)
            sock.sendall(_encode_resp(*cmd))
            with sock.makefile("rb") as rfile:
                res = _read_resp(rfile, max_bulk_bytes=_max_bytes() * 2)
            self._release(sock)
            return res
        except (OSError, ConnectionError, EOFError):
            # 绝不重试 ValueError（协议解析/超长响应），也不在 fresh 连接或超时后重试。
            self._discard(sock)
            if not can_retry or time.monotonic() >= deadline:
                raise
            sock2, _ = self._acquire(deadline)
            try:
                sock2.settimeout(self._remaining(deadline))
                sock2.sendall(_encode_resp(*cmd))
                with sock2.makefile("rb") as rfile:
                    res = _read_resp(rfile, max_bulk_bytes=_max_bytes() * 2)
                self._release(sock2)
                return res
            except BaseException:
                self._discard(sock2)
                raise
        except BaseException:
            self._discard(sock)
            raise

    def get(self, key: str) -> str | None:
        val = self._exec("GET", key)
        return val if isinstance(val, str) else None

    def mget(self, *keys: str) -> list[str | None]:
        if not keys:
            return []
        res = self._exec("MGET", *keys)
        if not isinstance(res, list) or len(res) != len(keys):
            raise ConnectionError("malformed MGET response")
        return [v if isinstance(v, str) else None for v in res]

    def set(self, key: str, value: str, *, ex: int) -> bool:
        res = self._exec("SET", key, value, "EX", str(int(ex)))
        return res == "OK"


_CLIENT_CACHE: tuple[str, float, Any] | None = None
_CLIENT_POOL: dict[tuple[str, float], _StdlibRedisClient] = {}
_CLIENT_POOL_MAX = 8


def get_redis_client(url: str, timeout_s: float = 0.05) -> _StdlibRedisClient:
    """按 `(url, timeout_s)` 复用的线程安全 Redis 客户端池（供 L2 缓存与 JWKS 吊销共用）。"""
    key = (url.strip(), float(timeout_s))
    with _CLIENT_LOCK:
        global _CLIENT_CACHE
        cli = _CLIENT_POOL.get(key)
        if cli is not None:
            _CLIENT_CACHE = (key[0], key[1], cli)
            return cli
        if len(_CLIENT_POOL) >= _CLIENT_POOL_MAX:
            # 驱逐时仅移出池，不跨线程强关在途 socket；线程退出后由 WeakSet + GC 回收（RES-2）。
            old_key = next(iter(_CLIENT_POOL))
            _CLIENT_POOL.pop(old_key, None)
        cli = _StdlibRedisClient(key[0], key[1])
        _CLIENT_POOL[key] = cli
        _CLIENT_CACHE = (key[0], key[1], cli)
        return cli


def _get_client() -> Any:
    with _CLIENT_LOCK:
        if _INJECTED_CLIENT is not None:
            return _INJECTED_CLIENT
    return get_redis_client(_redis_url(), _timeout_s())


def current_data_rev() -> str | None:
    """读取 catalog.db 版本指纹（1s 内存节流），数据库更新后自动原子失效旧键。

    取不到可靠指纹时返回 **None**（S1-b）：此前异常分支返回 `'unknown'` 并缓存 1s，
    不同数据版本会碰撞到同一 `ky:ans:v1:unknown:*` 命名空间。调用方见 None 跳过 L2。
    回退路径同时 stat 主文件与 `-wal`（WAL 模式下内容变更可能只落在 -wal）。"""
    global _REV_CACHE
    env_rev = (os.environ.get("KAUYAN_DATA_REV") or "").strip()
    if env_rev:
        return env_rev[:32]
    now = time.monotonic()
    if _REV_CACHE is not None and (now - _REV_CACHE[0]) < 1.0:
        return _REV_CACHE[1]
    rev: str | None = None
    try:
        from . import semcache
        stamp = semcache.db_stamp()
        if stamp is None:
            from . import ro_cache
            from .config import resolve_catalog_db
            from .tools.db import _DB
            cat = resolve_catalog_db(_DB)
            if not cat.exists():
                return None
            stamp = ro_cache.file_fp(cat)
            wal = cat.with_name(cat.name + "-wal")
            if wal.exists():
                st = wal.stat()
                stamp = (stamp, (int(st.st_mtime_ns), int(st.st_size)))
        rev = hashlib.sha256(f"cat:{stamp}".encode("utf-8")).hexdigest()[:12]
    except Exception:
        rev = None
    if rev is None:
        # 不缓存失败：下次调用重试，绝不把 'unknown' 当有效前缀
        return None
    _REV_CACHE = (now, rev)
    return rev


def current_prompt_rev() -> str:
    """静态提示词与序列化口径版本号，改 prompt 或表格格式自动原子失效旧键。"""
    env_rev = (os.environ.get("KAUYAN_L2_PROMPT_REV") or "").strip()
    if env_rev:
        return env_rev[:16]
    compact = (os.environ.get("KAUYAN_COMPACT_DATA_TABLE", "1").strip().lower()
               not in ("0", "false", "off", "no"))
    unified = (os.environ.get("KAUYAN_UNIFIED_SYS_PREFIX", "1").strip().lower()
               not in ("0", "false", "off", "no"))
    try:
        from . import graph as _g
        from .llm import DEFAULT_SYSTEM
        raw = f"{_g.CORE_SYSTEM_PREFIX}|{DEFAULT_SYSTEM}|{_g._COMPOSE_RAIL_A2}|c={int(compact)}|u={int(unified)}"
    except Exception:
        raw = f"fallback|c={int(compact)}|u={int(unified)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]


def is_eligible_state(
    state: dict[str, Any],
    *,
    web_used: bool = False,
    citations: list[dict[str, Any]] | None = None,
) -> bool:
    """严格无状态白名单：任一用户个性化/多轮/联网/多模态信号存在即拒绝缓存。"""
    if not state or state.get("intent", "info") != "info":
        return False
    if state.get("memory"):
        return False
    if state.get("episodic_tail"):
        return False
    if state.get("history"):
        return False
    if state.get("images"):
        return False
    if web_used or state.get("web") == "on":
        return False
    if not citations:
        return False
    q = " ".join(str(state.get("question") or "").split())
    if not q or len(q) > 200:
        return False
    return True


def _sorted_strs(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, (list, tuple, set, frozenset)):
        return sorted(str(x).strip() for x in val if str(x).strip())
    s = str(val).strip()
    return [s] if s else []


def build_key(
    *,
    state: dict[str, Any],
    school: str | None = None,
    multi: list[str] | None = None,
    major_code: str | None = None,
    codes: Any = None,
    year: int | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    dims: Any = None,
    rows: list[dict[str, Any]] | None = None,
    extra_digest: str = "",
    data_rev: str | None = None,
    prompt_rev: str | None = None,
) -> str | None:
    """构造版本化精确槽位键 `ky:ans:v1:{data_rev}:{prompt_rev}:{sha256}`。

    取不到可靠的数据版本指纹时返回 None——调用方必须跳过 L2 读写（S1-b）：
    没有版本前缀的键无法在库更新后失效，会把旧数据的答案当新的返回。"""
    drev_src = data_rev or current_data_rev()
    if not drev_src:
        return None
    drev = drev_src.replace(":", "_")[:32]
    prev = (prompt_rev or current_prompt_rev()).replace(":", "_")[:16]
    norm_q = " ".join(str(state.get("question") or "").strip().split())
    row_sigs = sorted({
        f"{r.get('school') or ''}|{r.get('dept') or ''}|{r.get('major_code') or ''}|"
        f"{r.get('year') or ''}|{r.get('study_mode') or ''}|{r.get('degree_type') or ''}|"
        f"{r.get('exam_type') or ''}|{r.get('subject_combo') or ''}|{r.get('plan_count') if r.get('plan_count') is not None else ''}|"
        f"{r.get('yuanxian') if r.get('yuanxian') is not None else ''}"
        for r in (rows or [])
        if isinstance(r, dict)
    })
    payload = {
        "intent": str(state.get("intent") or "info"),
        "q": norm_q,
        "school": str(school or state.get("school") or "").strip(),
        "schools": _sorted_strs(multi),
        "major_code": str(major_code or state.get("major_code") or "").strip(),
        "codes": _sorted_strs(codes),
        "year": year,
        "year_from": year_from,
        "year_to": year_to,
        "dims": _sorted_strs(dims),
        "cross": bool(state.get("compare_cross_subject")),
        "cmp": bool(state.get("compare_mode")),
        "study_mode": str(state.get("study_mode") or "").strip(),
        "degree_type": str(state.get("degree_type") or "").strip(),
        "exam_type": str(state.get("exam_type") or "").strip(),
        "area": str(state.get("area") or "").strip(),
        "row_count": len(rows or []),
        "row_sigs": row_sigs,
        "extra_digest": extra_digest,
    }
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:32]
    return f"{_KEY_PREFIX}{drev}:{prev}:{digest}"


def get_answer(key: str) -> str | None:
    if not enabled() or not key.startswith(_KEY_PREFIX):
        return None
    try:
        raw = _get_client().get(key)
        if not raw:
            _bump("misses")
            return None
        obj = json.loads(raw)
        if not isinstance(obj, dict) or obj.get("v") != 1:
            _bump("misses")
            return None
        ans = obj.get("answer")
        if not isinstance(ans, str) or not ans.strip():
            _bump("misses")
            return None
        _bump("hits")
        return ans
    except Exception as exc:
        _log.debug("l2_answer_cache get failed (fail-open): %r", exc)
        _bump("errors")
        return None


def put_answer(key: str, answer: str) -> bool:
    if not enabled() or not key.startswith(_KEY_PREFIX):
        return False
    ans = str(answer or "").strip()
    if not ans:
        _bump("skips")
        return False
    blob = json.dumps({"v": 1, "answer": ans}, ensure_ascii=False, separators=(",", ":"))
    if len(blob.encode("utf-8")) > _max_bytes():
        _bump("skips")
        return False
    try:
        ok = bool(_get_client().set(key, blob, ex=_ttl_seconds()))
        if ok:
            _bump("puts")
        else:
            _bump("skips")
        return ok
    except Exception as exc:
        _log.debug("l2_answer_cache put failed (fail-open): %r", exc)
        _bump("errors")
        return False


@contextmanager
def singleflight(key: str, wait_s: float = 10.0):
    """进程内 Singleflight：并发 miss 同 key 时合并为 1 次上游 LLM 调用，防热点雪崩。"""
    is_leader = False
    ev: threading.Event | None = None
    with _SF_LOCK:
        existing = _SF_EVENTS.get(key)
        if existing is None:
            ev = threading.Event()
            _SF_EVENTS[key] = ev
            is_leader = True
        else:
            ev = existing
    if not is_leader:
        _bump("coalesced")
        ev.wait(timeout=max(0.1, float(wait_s)))
    try:
        yield is_leader
    finally:
        if is_leader and ev is not None:
            with _SF_LOCK:
                if _SF_EVENTS.get(key) is ev:
                    _SF_EVENTS.pop(key, None)
            ev.set()
