"""R49: 主站 HMAC token 签发/校验（原 api.py 鉴权簇，行为不变）。

独立动机：token 逻辑是纯函数 + 进程内随机密钥，与 HTTP/DB 解耦；
admin.py 的 `_issue_token/_verify_token` 是**另一套**管理台 token，勿混用。
"""
from __future__ import annotations

import base64 as _b64
import hashlib as _h
import hmac as _hmac
import os as _os
import re as _re
import secrets as _secrets
import time as _t

_RUNTIME_SECRET: bytes | None = None


def _secret() -> bytes:
    """R23：签名密钥必须独立（此前回退到登录口令，泄露一个 token 即可离线爆破）；
    未配置时用**进程内随机**（重启即失效，但不可被公开常量伪造）。"""
    global _RUNTIME_SECRET
    env = (_os.environ.get("KAUYAN_SECRET") or "").strip()
    if env:
        return env.encode()
    if _RUNTIME_SECRET is None:
        _RUNTIME_SECRET = _secrets.token_bytes(32)
    return _RUNTIME_SECRET


def _issue_token(owner: str, ttl: int = 30 * 24 * 3600,
                 ver: int | None = None) -> str:
    """R22：登录签发 HMAC 签名 token（owner|exp），前端随 X-Client-Id 回传。
    裸声明的 u:<name> 一律不再被信任（此前可冒名读他人会话）。

    R43：账号 token 追加 `|v<token_version>`（可选，旧格式仍有效）；改密/禁用时
    bump version 让旧 token 立即失效。"""
    raw = f"{owner}|{int(_t.time()) + ttl}"
    if ver is not None:
        raw += f"|v{int(ver)}"
    sig = _hmac.new(_secret(), raw.encode(), _h.sha256).hexdigest()[:32]
    return "t:" + _b64.urlsafe_b64encode(raw.encode()).decode().rstrip("=") + "." + sig


def _verify_token_claims(tok: str) -> tuple[str, int] | None:
    """返回 (owner, token_version)；旧两段 token 的 ver 记为 0。
    当开启 KAUYAN_AUTH_VERIFY_JAVA_JWT=1 时，同步兼容 Java 控制面签发的 RS256 JWKS JWT。
    """
    if not tok.startswith("t:"):
        try:
            from . import jwks_auth
            if jwks_auth.enabled():
                return jwks_auth.verify_java_jwt_claims(tok)
        except Exception:
            return None
        return None
    body, _, sig = tok[2:].partition(".")
    try:
        raw = _b64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
    except Exception:
        return None
    if not _re.fullmatch(r"[0-9a-f]{32}", sig):   # R23：非 ASCII/畸形 sig → 直接拒
        return None
    want = _hmac.new(_secret(), raw.encode(), _h.sha256).hexdigest()[:32]
    if not _hmac.compare_digest(want, sig):
        return None
    parts = raw.split("|")
    if len(parts) == 2:
        owner, exp, ver = parts[0], parts[1], 0
    elif len(parts) == 3 and parts[2].startswith("v"):
        owner, exp = parts[0], parts[1]
        try:
            ver = int(parts[2][1:])
        except ValueError:
            return None
    else:
        return None
    try:
        if int(exp) < _t.time():
            return None
    except ValueError:
        return None
    return (owner, ver) if owner else None


def _verify_token(tok: str) -> str | None:
    claims = _verify_token_claims(tok)
    return claims[0] if claims else None
