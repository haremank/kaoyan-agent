# -*- coding: utf-8 -*-
"""GUEST-20261204: signed, device-bound guest sessions for the public RC.

Legacy guests used a client-chosen ``X-Client-Id: d:<id>``. That is useful for
tests and anonymous local sessions, but it cannot prove that ALTCHA passed and
it lets a script rotate ids without touching a server-issued grant. In secure
guest mode (``KAUYAN_GUEST_SESSION=1``) guests must exchange a one-time ALTCHA
payload for a signed token bound to their device id.

The token is intentionally separate from login tokens: its principal is
``g:<device>``, it never grants write APIs, and ``_owner`` treats it as an
ephemeral identity (no thread persistence). The browser also receives an
HttpOnly cookie; API clients may send ``X-Client-Id: <token>`` or
``Authorization: Bearer <token>`` instead.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import time

COOKIE_NAME = "ky_guest"
HOST_COOKIE_NAME = "__Host-ky_guest"
_TOKEN_PREFIX = "g1."
_DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_TTL_DEFAULT = 12 * 3600
_TTL_MIN = 6 * 3600
_TTL_MAX = 12 * 3600


def enabled() -> bool:
    """Secure guest mode (token required + read-only allowlist)."""
    raw = os.environ.get("KAUYAN_GUEST_SESSION", "0")
    return raw.strip().lower() in ("1", "true", "yes", "on")


def persist_enabled() -> bool:
    """Signed guest thread persistence (`KAUYAN_GUEST_SESSION=1` + `KAUYAN_GUEST_PERSIST=1`)."""
    raw = os.environ.get("KAUYAN_GUEST_PERSIST", "0")
    return enabled() and raw.strip().lower() in ("1", "true", "yes", "on")


def ttl() -> int:
    try:
        v = int(os.environ.get("KAUYAN_GUEST_TTL", str(_TTL_DEFAULT)) or "")
    except ValueError:
        v = _TTL_DEFAULT
    return max(_TTL_MIN, min(v, _TTL_MAX))


def valid_device(device_id: str) -> str | None:
    did = (device_id or "").strip()
    return did if _DEVICE_RE.fullmatch(did) else None


def _sign(raw: str) -> str:
    from .api_tokens import _secret

    return hmac.new(_secret(), raw.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def issue(device_id: str, *, now: int | None = None, ttl_s: int | None = None) -> str:
    did = valid_device(device_id)
    if not did:
        raise ValueError("invalid device id")
    iat = int(now if now is not None else time.time())
    exp = iat + max(_TTL_MIN, min(int(ttl_s or ttl()), _TTL_MAX))
    raw = f"g|{did}|{exp}|{iat}|{secrets.token_hex(8)}"
    body = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{_TOKEN_PREFIX}{body}.{_sign(raw)}"


def verify(token: str, *, now: int | None = None) -> dict | None:
    """Return ``{device_id, exp, iat}`` for a valid signed guest token."""
    tok = (token or "").strip()
    if not tok.startswith(_TOKEN_PREFIX):
        return None
    body, _, sig = tok[len(_TOKEN_PREFIX):].partition(".")
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
    except Exception:
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", sig):
        return None
    if not hmac.compare_digest(_sign(raw), sig):
        return None
    parts = raw.split("|")
    if len(parts) != 5 or parts[0] != "g":
        return None
    did = valid_device(parts[1])
    if not did:
        return None
    try:
        exp, iat = int(parts[2]), int(parts[3])
    except ValueError:
        return None
    cur = int(now if now is not None else time.time())
    if exp < cur:
        return None
    if iat > cur + 300 or exp <= iat:
        return None
    return {"device_id": did, "exp": exp, "iat": iat}


def _cookie_from_request(request) -> str:
    for cname in (HOST_COOKIE_NAME, COOKIE_NAME):
        val = (request.cookies.get(cname) or "").strip()
        if val.startswith(_TOKEN_PREFIX):
            return val
    return ""


def token_from_request(request) -> str:
    cid = (request.headers.get("x-client-id") or "").strip()[:300]
    if cid.startswith(_TOKEN_PREFIX):
        return cid
    gtok = (request.headers.get("x-guest-token") or "").strip()[:300]
    if gtok.startswith(_TOKEN_PREFIX):
        return gtok
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer " + _TOKEN_PREFIX):
        return auth[7:].strip()[:300]
    return _cookie_from_request(request)


def verified_device_from_request(request, *, now: int | None = None) -> str | None:
    """Verify request-bound guest token (X-Guest-Token/cookie/header) and return device_id."""
    cookie = _cookie_from_request(request)
    gtok = (request.headers.get("x-guest-token") or "").strip()[:300]
    cid = (request.headers.get("x-client-id") or "").strip()[:300]
    for cand in (gtok, cookie, cid):
        if cand.startswith(_TOKEN_PREFIX):
            claims = verify(cand, now=now)
            if claims:
                return claims["device_id"]
    return None


def set_cookie(response, token: str, *, secure: bool) -> None:
    name = HOST_COOKIE_NAME if secure else COOKIE_NAME
    response.set_cookie(
        name, token, max_age=ttl(), httponly=True, samesite="lax",
        secure=bool(secure), path="/",
    )


def clear_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/", samesite="lax")
    response.delete_cookie(HOST_COOKIE_NAME, path="/", samesite="lax", secure=True)


# Guest mode is deliberately allowlist-based: a new write endpoint must be
# reviewed before it becomes reachable by an anonymous caller.
_GET_EXACT = {
    "/api/healthz", "/api/readyz", "/api/version", "/api/limits/me", "/api/auth/config",
    "/api/auth/captcha/challenge", "/api/query", "/api/schools", "/api/majors",
    "/api/search", "/api/facets", "/api/features", "/api/forecast",
    "/api/forecast/rankings",
    "/api/program-detail", "/api/eligibility", "/api/adjust-radar",
    "/api/subject-changes", "/api/substitutes", "/api/survey/status",
}
_POST_EXACT = {
    "/api/compare", "/api/forecast/batch", "/api/guest/session", "/api/auth/register",
    "/api/auth/login", "/api/login", "/api/account/email/register-code",
    "/api/account/password/reset-request", "/api/account/password/reset-confirm",
}
_ASK_RE = re.compile(r"^/api/ask(?:/continue|/[A-Za-z0-9_\-]{1,80}/(?:cancel|detach))?$")
_ASK_EVENTS_RE = re.compile(r"^/api/ask/[A-Za-z0-9_\-]{1,80}/events$")
_SUB_ITEM_RE = re.compile(r"^/api/subscriptions/\d+$")
_PERSIST_THREADS_GET_RE = re.compile(r"^/api/threads(?:/[A-Za-z0-9_\-]{1,80})?$")
_PERSIST_THREAD_ITEM_RE = re.compile(r"^/api/threads/[A-Za-z0-9_\-]{1,80}$")
_PERSIST_REWIND_RE = re.compile(r"^/api/threads/[A-Za-z0-9_\-]{1,80}/rewind$")
_PERSIST_BLOB_GET_RE = re.compile(r"^/api/(?:assets|attach)/[A-Za-z0-9:_\-]{8,80}$")


_PROTECTED_DATA_EXACT = {
    ("POST", "/api/forecast/batch"),
    ("GET", "/api/forecast"),
    ("GET", "/api/subject-changes"),
    ("GET", "/api/version"),
}


def is_protected_data_path(method: str, path: str) -> bool:
    """Anti-scraping guard: requires login (u:) or Turnstile-backed guest session (g:)
    when KAUYAN_PROTECT_DATA=1 is enabled in production."""
    return ((method or "").upper(), path) in _PROTECTED_DATA_EXACT


def is_read_allowed(method: str, path: str) -> bool:
    m = (method or "").upper()
    if m in ("GET", "HEAD") and (path in _GET_EXACT or path.startswith("/api/share/")):
        return True
    if m == "POST" and path in _POST_EXACT:
        return True
    return False


def is_signed_guest_allowed(method: str, path: str) -> bool:
    """Paths unlocked for signed g:<device> guests (subscriptions & feed)."""
    m = (method or "").upper()
    p = path or ""
    if m == "GET" and (p in ("/api/feed", "/api/feed/unread", "/api/feed/stream", "/api/subscriptions") or _ASK_EVENTS_RE.fullmatch(p)):
        return True
    if m == "POST" and p in ("/api/subscriptions", "/api/feedback/direct", "/api/survey/submit"):
        return True
    if m == "DELETE" and _SUB_ITEM_RE.fullmatch(p):
        return True
    return False


def is_persist_path(method: str, path: str) -> bool:
    """Paths unlocked ONLY for signed g:<device> guests when KAUYAN_GUEST_PERSIST=1."""
    m = (method or "").upper()
    p = path or ""
    if m == "GET":
        return bool(_PERSIST_THREADS_GET_RE.fullmatch(p) or _PERSIST_BLOB_GET_RE.fullmatch(p))
    if m in ("PATCH", "DELETE"):
        return bool(_PERSIST_THREAD_ITEM_RE.fullmatch(p))
    if m == "POST":
        return bool(_PERSIST_REWIND_RE.fullmatch(p))
    return False


def is_ask_path(path: str) -> bool:
    return bool(_ASK_RE.fullmatch(path or ""))


def is_public_auth_path(path: str) -> bool:
    return path.startswith("/api/auth/") or path.startswith("/api/account/") or path == "/api/guest/session"


def principal(device_id: str) -> str:
    return f"g:{device_id}"