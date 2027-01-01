# -*- coding: utf-8 -*-
"""RS256 JWKS verifier for Strangler Fig SSO between Java (/api/v2/*) and Python (/api/*).

Zero new dependencies: uses `cryptography` (already installed) + stdlib.
Opt-in via `KAUYAN_AUTH_VERIFY_JAVA_JWT=1` (default 0; legacy `t:...` HMAC tokens remain untouched).

Security invariants:
- Strictly enforces `alg == "RS256"` (rejects `none`, `HS256` confusion, etc.).
- Validates `iss` (default `kaoyan-backend-java`), `exp`, `nbf` (with small leeway), `sub`, and `uid > 0`.
- Caches JWKS public keys in memory for `KAUYAN_JWKS_CACHE_TTL_S` (default 300s) and refreshes
  at most once per `KAUYAN_JWKS_MIN_REFRESH_S` (default 15s) on unknown `kid` (DoS protection).
- Never uses HTTP proxies for loopback JWKS fetches (`ProxyHandler({})`).
"""
from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import threading
import time
import urllib.request
from typing import Any
from urllib.parse import urlparse

_log = logging.getLogger(__name__)
_SHARED_INSTANCE_WARNED = False

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
_KEYS: dict[str, rsa.RSAPublicKey] = {}
_CACHE_EXPIRES_AT: float = 0.0
_NEXT_FETCH_ALLOWED_AT: float = 0.0
_LAST_OK_AT: float = float("-inf")       # 上次成功拉取 JWKS 的单调时间戳
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# S1-b②：未认证请求用随机 kid 触发重拉的冷却窗口（PyJWT 2.14 对同类问题取 30s）
_UNKNOWN_KID_COOLDOWN_S: float = 30.0
_MIN_RSA_BITS: int = 2048


def _expected_audience() -> str:
    return (os.environ.get("KAUYAN_JAVA_JWT_AUD") or "kaoyan-api").strip()


_REVOKED_SID_PREFIX = "auth:revoked:sid:"
_MIN_VER_PREFIX = "auth:minver:u:"
_REVOKE_CLIENT_FOR_TEST: Any | None = None
_AUTH_POOL_LOCK = threading.Lock()
_AUTH_REDIS_POOL: dict[tuple[str, float], Any] = {}
_AUTH_POOL_MAX = 4


def set_revocation_client_for_test(client: Any | None) -> None:
    global _REVOKE_CLIENT_FOR_TEST
    _REVOKE_CLIENT_FOR_TEST = client


def _auth_redis_url() -> str:
    """鉴权/吊销 Redis 连接串（与 L2 缓存实例严格隔离，优先 `KAUYAN_REDIS_AUTH_URL`）。"""
    return (
        os.environ.get("KAUYAN_REDIS_AUTH_URL")
        or os.environ.get("KAUYAN_JWKS_REDIS_URL")
        or os.environ.get("REDIS_URL")
        or ""
    ).strip()


def _warn_if_shared_with_cache(auth_url: str) -> None:
    """F-10: 若鉴权与 L2 缓存仍共享同一 host:port，打印一次性告警提醒拆双实例。"""
    global _SHARED_INSTANCE_WARNED
    if _SHARED_INSTANCE_WARNED:
        return
    cache_url = (
        os.environ.get("KAUYAN_REDIS_CACHE_URL")
        or os.environ.get("KAUYAN_L2_REDIS_URL")
        or os.environ.get("REDIS_URL")
        or ""
    ).strip()
    if not cache_url:
        return
    pa, pc = urlparse(auth_url), urlparse(cache_url)
    if (pa.hostname or "127.0.0.1", pa.port or 6379) == (pc.hostname or "127.0.0.1", pc.port or 6379):
        _SHARED_INSTANCE_WARNED = True
        _log.warning(
            "Redis auth and cache share %s:%s; deploy redis-dual-instance.compose.yml for fault-domain isolation",
            pa.hostname or "127.0.0.1",
            pa.port or 6379,
        )


def _get_auth_redis_client(url: str, timeout_s: float = 0.05) -> Any:
    """独立于 L2 缓存的鉴权 Redis 连接池，避免 cache 实例满池/驱逐影响 fail-closed 鉴权。"""
    _warn_if_shared_with_cache(url)
    key = (url.strip(), float(timeout_s))
    with _AUTH_POOL_LOCK:
        cli = _AUTH_REDIS_POOL.get(key)
        if cli is not None:
            return cli
        if len(_AUTH_REDIS_POOL) >= _AUTH_POOL_MAX:
            _AUTH_REDIS_POOL.pop(next(iter(_AUTH_REDIS_POOL)), None)
        from .l2_answer_cache import _StdlibRedisClient
        cli = _StdlibRedisClient(key[0], key[1])
        _AUTH_REDIS_POOL[key] = cli
        return cli


def _env_truthy(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _is_revoked_in_redis(uid: int, sid: str, sub: str, ver: int, role: str = "") -> bool:
    """对齐 Java SessionService Redis 吊销契约（auth:revoked:sid / auth:minver:u）。
    特权角色（OPS/SUPER_ADMIN，兼容可选 ROLE_ 前缀）强制校验 Redis 吊销并 fail-closed。"""
    norm_role = str(role or "").strip().upper().removeprefix("ROLE_")
    is_privileged = norm_role in ("OPS", "SUPER_ADMIN")
    if _REVOKE_CLIENT_FOR_TEST is None and not is_privileged and not _env_truthy("KAUYAN_JWKS_CHECK_REDIS_REVOKE"):
        return False
    cli = _REVOKE_CLIENT_FOR_TEST
    if cli is None:
        url = _auth_redis_url()
        if not url:
            return is_privileged or _env_truthy("KAUYAN_JWKS_REVOKE_FAIL_CLOSED")
        cli = _get_auth_redis_client(url, timeout_s=0.05)
    try:
        keys: list[str] = []
        sid_idx = -1
        ver_idx = -1
        if sid:
            sid_idx = len(keys)
            keys.append(f"{_REVOKED_SID_PREFIX}{uid}:{sid}")
        if sub.startswith("u:"):
            ver_idx = len(keys)
            keys.append(f"{_MIN_VER_PREFIX}{sub[2:].lower()}")
        if not keys:
            return False
        # R4-OBS-03：单次 MGET 合并查询，回环 TCP 短连接减半
        if hasattr(cli, "mget"):
            vals = cli.mget(*keys)
        else:
            vals = [cli.get(k) for k in keys]
        if sid_idx >= 0 and vals[sid_idx] is not None:
            return True
        if ver_idx >= 0 and vals[ver_idx] is not None and ver < int(vals[ver_idx]):
            return True
        return False
    except Exception:
        return is_privileged or _env_truthy("KAUYAN_JWKS_REVOKE_FAIL_CLOSED")


def enabled() -> bool:
    return (os.environ.get("KAUYAN_AUTH_VERIFY_JAVA_JWT") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _jwks_url() -> str:
    return (os.environ.get("KAUYAN_JAVA_JWKS_URL") or "http://127.0.0.1:8090/.well-known/jwks.json").strip()


def _expected_issuer() -> str:
    return (os.environ.get("KAUYAN_JAVA_JWT_ISSUER") or "kaoyan-backend-java").strip()


def _cache_ttl_s() -> float:
    try:
        return max(30.0, float(os.environ.get("KAUYAN_JWKS_CACHE_TTL_S") or "300"))
    except ValueError:
        return 300.0


def _min_refresh_s() -> float:
    try:
        return max(5.0, float(os.environ.get("KAUYAN_JWKS_MIN_REFRESH_S") or "15"))
    except ValueError:
        return 15.0


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def _strict_num(val: Any) -> float:
    """JWT 数值声明的严格解析（12-27 deep-B F04）。

    拒绝 bool（`int(True)==1` 可绕过 `uid<=0` / `ver<1`）、拒绝 NaN/Inf
    （`float("nan")+30 < now` 恒 False，可绕过 exp 过期检查）、拒绝非 int/float/数字串。
    """
    if isinstance(val, bool):
        raise ValueError("boolean is not a valid numeric claim")
    if isinstance(val, int):
        return float(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError("non-finite numeric claim")
        return val
    if isinstance(val, str):
        f = float(val)
        if not math.isfinite(f):
            raise ValueError("non-finite numeric claim")
        return f
    raise ValueError("non-numeric claim")


def _strict_int(val: Any) -> int:
    """JWT 整型声明（uid/ver）的严格解析：拒 bool、NaN/Inf、小数与浮点字符串。
    兼容 RFC 8259 精确整数值浮点（如 1.0，限 2^53 内）。"""
    if isinstance(val, bool):
        raise ValueError("boolean is not a valid integer claim")
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not math.isfinite(val) or not val.is_integer() or abs(val) > (1 << 53):
            raise ValueError("non-integer float claim")
        return int(val)
    if isinstance(val, str):
        s = val.strip()
        if not re.fullmatch(r"-?[0-9]+", s):
            raise ValueError("non-integer string claim")
        return int(s)
    raise ValueError("non-integer claim")


def _jwk_to_public_key(jwk: dict[str, Any]) -> rsa.RSAPublicKey | None:
    if jwk.get("kty") != "RSA" or not jwk.get("n") or not jwk.get("e"):
        return None
    try:
        n = int.from_bytes(_b64url_decode(str(jwk["n"])), "big")
        e = int.from_bytes(_b64url_decode(str(jwk["e"])), "big")
        pub = rsa.RSAPublicNumbers(e, n).public_key()
    except (ValueError, TypeError):
        return None
    # OWASP JWT Cheat Sheet：RSA 模长至少 2048 bit（KAOYAN-AUDIT-OPT-20261227-01 S1-b②）
    if pub.key_size < _MIN_RSA_BITS:
        return None
    return pub


def _load_jwks_from_url(url: str, max_bytes: int = 262144) -> dict[str, rsa.RSAPublicKey]:
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    with _LOOPBACK_OPENER.open(req, timeout=2.0) as resp:
        raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("JWKS response exceeds max size limit")
    data = json.loads(raw.decode("utf-8"))
    out: dict[str, rsa.RSAPublicKey] = {}
    for item in data.get("keys") or []:
        if not isinstance(item, dict):
            continue
        if item.get("use") not in (None, "sig"):
            continue
        if item.get("alg") not in (None, "RS256"):
            continue
        kid = str(item.get("kid") or "").strip()
        if not kid:
            continue
        pub = _jwk_to_public_key(item)
        if pub is not None:
            out[kid] = pub
    return out


def _get_public_key(kid: str, force_refresh: bool = False) -> rsa.RSAPublicKey | None:
    """返回 `kid` 对应的公钥。

    刷新护栏（KAOYAN-AUDIT-OPT-20261227-01 S1-b②，移植 PyJWT CVE-2026-101917 的修复模式；
    本项目自研 RS256 验签，不受该 CVE 直接影响，但攻击面相同——未验证 token 头携带随机
    `kid` 即可触发 JWKS 重拉）：
    1. 未知 `kid` 触发的刷新必须距**上次成功拉取** >= 30s 冷却（`force_refresh` 亦受限）；
    2. 拉取结果为空或无任何可用签名键时**视为失败**，沿用旧 key set，不清缓存
       （原实现 `_KEYS = fresh` 会在上游瞬态返回 `keys:[]` 时瞬间清空所有旧公钥并锁 15s）；
    3. 失败后 3s 内不再重试。
    """
    global _CACHE_EXPIRES_AT, _NEXT_FETCH_ALLOWED_AT, _KEYS, _LAST_OK_AT
    now = time.monotonic()
    with _LOCK:
        cached = _KEYS.get(kid)
        if not force_refresh and cached is not None and now < _CACHE_EXPIRES_AT:
            return cached
        if now < _NEXT_FETCH_ALLOWED_AT:
            return cached
        # 未知 kid：冷却期内直接拒绝，不被未认证请求牵着重拉
        if cached is None and (now - _LAST_OK_AT) < _UNKNOWN_KID_COOLDOWN_S:
            return None
    # R2-BUG-03：singleflight 刷新锁 + 显式单调时间戳 _NEXT_FETCH_ALLOWED_AT（绝不做 monotonic() 减法）
    with _FETCH_LOCK:
        now = time.monotonic()
        with _LOCK:
            cached = _KEYS.get(kid)
            if not force_refresh and cached is not None and now < _CACHE_EXPIRES_AT:
                return cached
            if now < _NEXT_FETCH_ALLOWED_AT:
                return cached
            if cached is None and (now - _LAST_OK_AT) < _UNKNOWN_KID_COOLDOWN_S:
                return None
        try:
            fresh = _load_jwks_from_url(_jwks_url())
            if not fresh:
                raise ValueError("JWKS contained no usable signing keys")
        except Exception:
            with _LOCK:
                _NEXT_FETCH_ALLOWED_AT = time.monotonic() + 3.0
                return _KEYS.get(kid)       # 失败不清缓存：沿用旧 key set
        with _LOCK:
            _KEYS = fresh
            _done = time.monotonic()
            _LAST_OK_AT = _done
            _NEXT_FETCH_ALLOWED_AT = _done + _min_refresh_s()
            _CACHE_EXPIRES_AT = _done + _cache_ttl_s()
            return _KEYS.get(kid)


def set_static_jwks_for_test(keys: dict[str, rsa.RSAPublicKey], ttl_s: float = 300.0) -> None:
    """Inject static keys in unit tests without hitting HTTP."""
    global _KEYS, _CACHE_EXPIRES_AT, _NEXT_FETCH_ALLOWED_AT, _LAST_OK_AT
    with _LOCK:
        _KEYS = dict(keys)
        _now = time.monotonic()
        _CACHE_EXPIRES_AT = _now + ttl_s
        _NEXT_FETCH_ALLOWED_AT = _now + ttl_s
        _LAST_OK_AT = _now


def reset_cache_for_test() -> None:
    global _KEYS, _CACHE_EXPIRES_AT, _NEXT_FETCH_ALLOWED_AT, _LAST_OK_AT
    with _LOCK:
        _KEYS = {}
        _CACHE_EXPIRES_AT = 0.0
        _NEXT_FETCH_ALLOWED_AT = 0.0
        _LAST_OK_AT = float("-inf")


def verify_java_jwt_claims(token: str, leeway_s: int = 30) -> tuple[str, int] | None:
    """Verify a Java-issued RS256 JWT; returns `(owner, token_version)` or `None`."""
    if not token or token.count(".") != 2 or token.startswith("t:"):
        return None
    h_b64, p_b64, s_b64 = token.split(".")
    try:
        header = json.loads(_b64url_decode(h_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
        sig = _b64url_decode(s_b64)
    except Exception:
        return None
    if not isinstance(header, dict) or not isinstance(payload, dict):
        return None
    if header.get("alg") != "RS256":
        return None
    kid = str(header.get("kid") or "").strip()
    if not kid:
        return None
    pub = _get_public_key(kid, force_refresh=False)
    if pub is None:
        pub = _get_public_key(kid, force_refresh=True)
    if pub is None:
        return None
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    try:
        pub.verify(sig, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        return None
    except Exception:
        return None

    now = time.time()
    if str(payload.get("iss") or "") != _expected_issuer():
        return None
    expected_aud = _expected_audience()
    if expected_aud:
        aud_val = payload.get("aud")
        aud_ok = (aud_val == expected_aud) or (isinstance(aud_val, list) and expected_aud in aud_val)
        if not aud_ok:
            return None
    hdr_typ = str(header.get("typ") or "").strip().lower()
    if hdr_typ and hdr_typ not in ("jwt", "at+jwt"):
        return None
    tok_use = str(payload.get("token_use") or payload.get("typ") or "").strip().lower()
    if tok_use != "access":
        return None
    try:
        exp = _strict_num(payload["exp"])
    except (KeyError, TypeError, ValueError):
        return None
    if exp + leeway_s < now:
        return None
    if "nbf" in payload:
        try:
            if _strict_num(payload["nbf"]) - leeway_s > now:
                return None
        except (TypeError, ValueError):
            return None
    sub = str(payload.get("sub") or "").strip()
    if not re.fullmatch(r"u:[A-Za-z0-9_.\-]{1,64}", sub):
        return None
    try:
        uid = _strict_int(payload.get("uid") if payload.get("uid") is not None else 0)
        ver_raw = payload.get("ver")
        ver = _strict_int(ver_raw) if ver_raw is not None else 0
    except (TypeError, ValueError):
        return None
    if uid <= 0 or ver < 1:
        return None
    sid = str(payload.get("sid") or "").strip()
    if not sid:
        return None
    role = str(payload.get("role") or "").strip()
    if _is_revoked_in_redis(uid, sid, sub, ver, role=role):
        return None
    return (sub, ver)
