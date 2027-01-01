# -*- coding: utf-8 -*-
"""FEAT-20261125-01 / 02：人机验证模块（Cloudflare Turnstile 主通道 + 自托管 ALTCHA PoW 兜底）。

设计边界：
- KAUYAN_CAPTCHA_PROVIDER=auto|turnstile|altcha（默认 auto：配齐
  KAUYAN_TURNSTILE_SITE_KEY + KAUYAN_TURNSTILE_SECRET_KEY 时走 Turnstile，
  否则回退自托管 ALTCHA PoW）；
- 前端 Turnstile 脚本加载失败或超时时可自动降级 ALTCHA（设 KAUYAN_TURNSTILE_STRICT=1 可禁降级）；
- 防重放：ALTCHA 与 Turnstile 均写入 SQLite `captcha_used` 表（多 worker 共享一次有效）。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from urllib.parse import parse_qs

import httpx

log = logging.getLogger("kaoyan.captcha")

_TTL_SECONDS = 300
_DEFAULT_MAX_NUMBER = 50000
_TURNSTILE_MAX_LEN = 2048
_ACTION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class CaptchaError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def enabled() -> bool:
    raw = os.environ.get("KAUYAN_CAPTCHA")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() not in ("0", "false", "off", "no")
    return not bool(os.environ.get("PYTEST_CURRENT_TEST"))


def max_number() -> int:
    try:
        v = int(os.environ.get("KAUYAN_CAPTCHA_DIFFICULTY", str(_DEFAULT_MAX_NUMBER)))
        return max(100, min(v, 500000))
    except ValueError:
        return _DEFAULT_MAX_NUMBER


def turnstile_site_key() -> str:
    return (os.environ.get("KAUYAN_TURNSTILE_SITE_KEY") or "").strip()


def turnstile_secret_key() -> str:
    return (os.environ.get("KAUYAN_TURNSTILE_SECRET_KEY") or "").strip()


def active_provider() -> str:
    raw = (os.environ.get("KAUYAN_CAPTCHA_PROVIDER") or "auto").strip().lower()
    has_ts = bool(turnstile_site_key() and turnstile_secret_key())
    if raw == "turnstile" and has_ts:
        return "turnstile"
    if raw == "altcha":
        return "altcha"
    return "turnstile" if has_ts else "altcha"


def strict_turnstile() -> bool:
    return (os.environ.get("KAUYAN_TURNSTILE_STRICT") or "").strip().lower() in (
        "1", "true", "yes", "on"
    )


def allowed_turnstile_hostnames() -> set[str]:
    raw = (os.environ.get("KAUYAN_TURNSTILE_HOSTNAMES") or "").strip()
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def _valid_ip(remote_ip: str) -> str:
    cand = (remote_ip or "").strip()
    if not cand:
        return ""
    try:
        return str(ipaddress.ip_address(cand))
    except ValueError:
        return ""


def public_config() -> dict:
    prov = active_provider()
    return {
        "enabled": enabled(),
        "provider": prov,
        "site_key": turnstile_site_key() if prov == "turnstile" else "",
        "fallback": "altcha",
    }


def _sign(secret: bytes, challenge: str) -> str:
    return hmac.new(secret, challenge.encode("utf-8"), hashlib.sha256).hexdigest()


def create_challenge(secret: bytes, *, difficulty: int | None = None,
                     ttl: int = _TTL_SECONDS) -> dict:
    max_num = max(100, min(int(difficulty or max_number()), 500000))
    secret_num = secrets.randbelow(max_num + 1)
    expires = int(time.time()) + max(30, int(ttl))
    nonce = secrets.token_hex(12)
    salt = f"{nonce}?expires={expires}"
    challenge = hashlib.sha256(f"{salt}{secret_num}".encode("utf-8")).hexdigest()
    signature = _sign(secret, challenge)
    return {
        "algorithm": "SHA-256",
        "challenge": challenge,
        "maxnumber": max_num,
        "salt": salt,
        "signature": signature,
    }


def solve_challenge(ch: dict) -> str:
    """确定性 PoW 求解辅助（供测试与本地校验）。"""
    salt = str(ch["salt"])
    target = str(ch["challenge"])
    limit = int(ch.get("maxnumber") or _DEFAULT_MAX_NUMBER)
    for n in range(limit + 1):
        if hashlib.sha256(f"{salt}{n}".encode("utf-8")).hexdigest() == target:
            payload = {
                "algorithm": ch.get("algorithm", "SHA-256"),
                "challenge": target,
                "number": n,
                "salt": salt,
                "signature": ch["signature"],
            }
            return base64.b64encode(
                json.dumps(payload, separators=(",", ":")).encode("utf-8")
            ).decode("ascii")
    raise ValueError("Unable to solve ALTCHA challenge within maxnumber")


def _extract_expires(salt: str) -> int | None:
    if "?" not in salt:
        return None
    qs = parse_qs(salt.split("?", 1)[1])
    vals = qs.get("expires")
    if not vals:
        return None
    try:
        return int(vals[0])
    except (TypeError, ValueError):
        return None


def _verify_turnstile(con: sqlite3.Connection, token: str, *,
                      remote_ip: str = "", expected_action: str = "") -> None:
    tok = (token or "").strip()
    if not tok or len(tok) > _TURNSTILE_MAX_LEN:
        raise CaptchaError("请完成 Cloudflare Turnstile 安全验证")
    secret_key = turnstile_secret_key()
    if not secret_key:
        raise CaptchaError("Turnstile 密钥未配置", status=503)
    now = int(time.time())
    key_hash = "ts:" + hashlib.sha256(tok.encode("utf-8")).hexdigest()
    used = con.execute(
        "SELECT 1 FROM captcha_used WHERE challenge = ?", (key_hash,)
    ).fetchone()
    if used:
        raise CaptchaError("人机验证已使用，请刷新重试")
    form = {"secret": secret_key, "response": tok}
    safe_ip = _valid_ip(remote_ip)
    if safe_ip:
        form["remoteip"] = safe_ip
    proxy_url = (os.environ.get("KAUYAN_TURNSTILE_PROXY") or "").strip()
    try:
        # 保持 trust_env=False 防止被全局 socks5h 环境变量污染抛 ImportError；
        # 配了专用 KAUYAN_TURNSTILE_PROXY（如 http://127.0.0.1:7890）时优先走代理，失败自动回退直连。
        url = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
        resp = None
        if proxy_url:
            try:
                resp = httpx.post(
                    url,
                    data=form,
                    timeout=httpx.Timeout(3.0, connect=2.0),
                    proxy=proxy_url,
                    trust_env=False,
                )
            except Exception as pe:
                log.warning("turnstile proxy=%s failed err=%s, falling back to direct",
                            proxy_url, type(pe).__name__)
        if resp is None:
            resp = httpx.post(
                url,
                data=form,
                timeout=10.0,
                trust_env=False,
            )
        if resp.status_code != 200:
            log.warning("turnstile siteverify non-200 status=%s", resp.status_code)
            raise CaptchaError("安全验证服务暂时不可用，请重试或切换备用验证", status=503)
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("siteverify json is not an object")
    except CaptchaError:
        raise
    except Exception as e:
        log.warning("turnstile siteverify 失败 err=%s: %s", type(e).__name__, e)
        raise CaptchaError("安全验证服务暂时不可用，请重试或切换备用验证", status=503)
    if not body.get("success"):
        log.warning("turnstile 校验未通过 codes=%s", body.get("error-codes"))
        raise CaptchaError("Cloudflare 安全验证未通过，请重试")
    # Hostname 白名单校验（配置 KAUYAN_TURNSTILE_HOSTNAMES 时强制生效）
    hosts = allowed_turnstile_hostnames()
    if hosts:
        got_host = str(body.get("hostname") or "").strip().lower()
        if not got_host or got_host not in hosts:
            log.warning("turnstile hostname 不匹配 got=%s", got_host or "<empty>")
            raise CaptchaError("Cloudflare 安全验证域名不匹配")
    # Action 校验（严格模式或响应含 action 时防跨端点重放）
    if expected_action and _ACTION_RE.match(expected_action):
        got_action = str(body.get("action") or "").strip()
        if (got_action and got_action != expected_action) or (strict_turnstile() and got_action != expected_action):
            log.warning("turnstile action 不匹配 expected=%s got=%s", expected_action, got_action or "<empty>")
            raise CaptchaError("Cloudflare 安全验证场景不匹配，请刷新重试")
    try:
        with con:
            con.execute("DELETE FROM captcha_used WHERE expires_at < ?", (now,))
            con.execute(
                "INSERT INTO captcha_used(challenge, expires_at) VALUES(?, ?)",
                (key_hash, now + _TTL_SECONDS),
            )
    except sqlite3.IntegrityError:
        raise CaptchaError("人机验证已使用，请刷新重试")


def _looks_like_altcha(raw: str) -> bool:
    try:
        obj = json.loads(base64.b64decode(raw, validate=True).decode("utf-8"))
        return isinstance(obj, dict) and obj.get("algorithm") == "SHA-256"
    except Exception:
        return False


def verify_payload(con: sqlite3.Connection, payload_b64: str,
                   secret: bytes, *, remote_ip: str = "",
                   expected_action: str = "") -> None:
    """校验人机验证 payload（Turnstile / ALTCHA PoW 兼容 + 跨 worker 防重放）。"""
    raw = (payload_b64 or "").strip()
    if not raw:
        raise CaptchaError("请先完成人机安全验证")
    if len(raw) > 4096:
        raise CaptchaError("人机验证载荷无效")

    strict_ts = strict_turnstile()
    if raw.startswith("turnstile:"):
        _verify_turnstile(con, raw[len("turnstile:"):], remote_ip=remote_ip, expected_action=expected_action)
        return
    if raw.startswith("altcha:"):
        if strict_ts and active_provider() == "turnstile":
            raise CaptchaError("当前策略强制要求 Cloudflare Turnstile 验证")
        raw = raw[len("altcha:"):].strip()
    elif active_provider() == "turnstile" and (strict_ts or not _looks_like_altcha(raw)):
        _verify_turnstile(con, raw, remote_ip=remote_ip, expected_action=expected_action)
        return
    elif strict_ts and active_provider() == "turnstile":
        raise CaptchaError("当前策略强制要求 Cloudflare Turnstile 验证")

    try:
        decoded = base64.b64decode(raw, validate=True).decode("utf-8")
        obj = json.loads(decoded)
    except Exception:
        raise CaptchaError("人机验证格式无效")
    if not isinstance(obj, dict):
        raise CaptchaError("人机验证格式无效")

    algo = str(obj.get("algorithm") or "")
    challenge = str(obj.get("challenge") or "")
    salt = str(obj.get("salt") or "")
    signature = str(obj.get("signature") or "")
    try:
        number = int(obj.get("number"))
    except (TypeError, ValueError):
        raise CaptchaError("人机验证参数无效")

    if algo != "SHA-256" or not challenge or not salt or not signature or number < 0:
        raise CaptchaError("人机验证参数无效")

    expected_sig = _sign(secret, challenge)
    if not hmac.compare_digest(expected_sig, signature):
        raise CaptchaError("人机验证签名无效")

    expires = _extract_expires(salt)
    now = int(time.time())
    if expires is None or now > expires:
        raise CaptchaError("人机验证已过期，请重新验证")

    computed = hashlib.sha256(f"{salt}{number}".encode("utf-8")).hexdigest()
    if not hmac.compare_digest(computed, challenge):
        raise CaptchaError("人机验证未通过，请重试")

    try:
        with con:
            con.execute("DELETE FROM captcha_used WHERE expires_at < ?", (now,))
            con.execute(
                "INSERT INTO captcha_used(challenge, expires_at) VALUES(?, ?)",
                (challenge, expires),
            )
    except sqlite3.IntegrityError:
        raise CaptchaError("人机验证已使用，请刷新重试")
