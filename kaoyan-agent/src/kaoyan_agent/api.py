"""T010: FastAPI 入口（R11 真流式 + 会话持久化；R15 入口护栏）。

- GET /api/healthz：存活 + DB/FTS/LLM 通道状态；
- GET /api/query：结构化直查 REST（绕 Router，全 LLM 故障时仍可用）；
- POST /api/ask：SSE 流式（step/thinking/token/chart/citations/done 事件，
  LangGraph stream_mode=["custom","updates"]）；Accept: application/json →
  一次性 JSON（A4 判据通道，graph.invoke 确定性路径）；
- GET/DELETE /api/threads：会话列表/删除（SQLite threads 表持久化）。
thread_id 服务端签发，前端回传续用；多轮历史按 thread 持久化。
护栏（外部标准 input rails：vercel/ai-chatbot = auth+rate-limit，slowapi 为
FastAPI 限流事实标准）：/api/ask 按 IP 限流（X-Forwarded-For 优先，tailscale
serve 注入）+ 输入长度上限；防滥用在入口做，输出端不做数字警察（R15）。
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import os
import re as _re
import secrets
import sqlite3
import threading
import time
import uuid
import atexit
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import (FastAPI, File, Form, Header, HTTPException, Query, Request,
                     UploadFile)
from fastapi.responses import JSONResponse, Response, StreamingResponse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from starlette.concurrency import run_in_threadpool

from . import attachments
from . import auth
from . import ephemeral_state
from . import guest_session
from . import limits
from . import ops_events
from . import ops_metrics
from . import schema
from .graph import build_graph, compose_continue_stream, _take_answer, decide_lane, _fast_lane_enabled
from .graph import audit_deferred as _audit_deferred
from .graph import router_node as _router_node   # R26：槽位重算用（api.py 里的
from .graph import sanitize_answer_links          # R40：引用白名单后处理（F4）
from .completion import classify_completion       # PLAN-SSINSPIRE-K：completion 契约单点装配
                                                 # `graph` 是编译图，没有节点函数
from .graph_text import (extract_school as _extract_school,
                         extract_school_multi as _extract_school_multi,
                         _mentions_unknown_inst)
from .memory_terms import CROSS_SESSION_RE as _CROSS_SESSION_RE
from .llm import get_llm, set_stream_cancel, StreamCancelled  # served_channel 撤（CEP-20261121-02 F6：指标失真）
from .routers.auth import register_auth_routes
from .routers.read import register_read_routes
from .routers.threads import register_threads_routes
from .runtime_ctx import AppRuntime
from .routers.ask import register_ask_routes
from .routers.social import register_social_routes
# R65d：以下 4 个看似未用——read.py 处理器在调用时经模块属性取
# （kaoyan_agent.api.query_school_db 等），供测试 monkeypatch 打桩，勿删。
from .tools.db import (  # noqa: F401
    compare_programs_db, list_facets, query_faceted_db, query_school_db,
    search_majors, search_schools,
)
from .tools.fts import fts_search  # noqa: F401

# R49: HMAC token 簇已拆到 api_tokens.py；保留同名 re-export
from .api_tokens import (  # noqa: F401
    _issue_token, _secret, _verify_token, _verify_token_claims,
)

from .config import (  # A1 + PLAN-KAOYAN-OPT-20261126-01 三库路由单源
    DEFAULT_DB as _DB,
    is_split_mode,
    resolve_catalog_db,
    resolve_ephemeral_db,
    resolve_runtime_db,
)
_log = logging.getLogger("kaoyan")

# CEP-20261121-01：进程内只读计数（/api/metrics 文本端点；无 PII 无凭据）。
# 计数器不落盘：重启归零是既定语义（soak/usage_daily 另有持久面）。
# A3（CEP-20261122-01）：_METRICS/_metrics_bump 单源移入 ask_service，
# 此处 re-export 保持既有引用面。
from .ask_service import (  # noqa: F401
    AskGate, _METRICS, _metrics_bump,
)
_METRICS_TS = time.time()
_MAX_Q = 500          # 输入长度上限（字符）：LLM prompt 预算 + 滥用面收敛
_MAX_PARTIAL = 20000  # 续写前缀上限：防止 /continue 绕过 q 长度门
_DEFAULT_IMAGE_Q = "请先描述这张图片的内容，再按图回答用户可能想问的问题。"


def _auth_user(owner: str) -> dict | None:
    """按 owner 查账号（只对存在 users 表的 u: 生效；历史/测试 token 放行）。"""
    if not owner.startswith("u:"):
        return None
    con = None
    try:
        con = _db()
        return auth.get_user(con, owner[2:])
    except sqlite3.OperationalError as exc:
        _log.error("auth lookup failed; rejecting signed token: %r", exc)
        raise HTTPException(status_code=503, detail="账号服务暂不可用，请稍后重试") from exc
    # R65d：连接线程级复用（_db 缓存），不再 finally close——close 会把
    # 线程缓存连接关掉，下个请求靠心跳异常自愈重连（复用收益归零）。



class _GuestExpiredError(HTTPException):
    """Expired/invalid guest session cookie/header marker for consistent 401 code."""


# 本站自签发的 token 前缀。它们都不是 Java RS256 JWT，必须在 JWT 探测前排除：
# 游客 token `g1.<b64>.<sig>` 同样含两个 `.` 且长度 >= 40，若不排除会被当成 JWT
# 去验签并返回 401「登录已失效」，导致 _owner 的游客分支不可达（2423245 引入）。
_OWN_TOKEN_PREFIXES = ("t:", "g1.", "d:")


def _looks_like_java_jwt(val: str) -> bool:
    """粗筛候选 Java RS256 JWT（`header.payload.signature`）。仅用于选择验签路径，
    真正的信任判定由 jwks_auth.verify_java_jwt_claims 完成。"""
    return (bool(val)
            and not val.startswith(_OWN_TOKEN_PREFIXES)
            and val.count(".") == 2
            and len(val) >= 40)


def _owner(request: Request) -> str:
    """会话归属键（R20）：登录用户 u:<name>，否则设备匿名 d:<client-id>，
    再退化为 ip:<ip>。参考 open-webui（账号）与 ChatGPT（匿名会话按浏览器）：
    未登录也各有专属会话，互不可见。"""
    cid = (request.headers.get("x-client-id") or "").strip()[:4096]
    _auth_hdr = (request.headers.get("authorization") or "").strip()[:4096]
    bearer_tok = _auth_hdr[7:].strip() if _auth_hdr.lower().startswith("bearer ") else ""
    if not cid.startswith("t:") and bearer_tok.startswith("t:"):
        cid = bearer_tok
    if not cid.startswith("t:") and _looks_like_java_jwt(bearer_tok):
        cid = bearer_tok
    if cid.startswith("t:") or _looks_like_java_jwt(cid):
        is_java_jwt = _looks_like_java_jwt(cid)
        claims = _verify_token_claims(cid)
        if claims:                       # 仅接受验签通过且未过期的登录身份
            signed, ver = claims
            user = _auth_user(signed)
            if user is not None:
                # KY-SEP-P0: Java RS256 JWT 以 Java MySQL + Redis 吊销为真相源，不用过期 SQLite token_version 误拒。
                if user["status"] != "active" and not is_java_jwt:
                    raise HTTPException(status_code=401, detail="账号已停用")
                if not is_java_jwt and int(ver) != int(user["token_version"]):
                    raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
            elif ver and not is_java_jwt:
                # 审核 F04：带 token_version 的 HMAC 账号 token 找不到 users 行（已删除/未知账号）
                # 必须拒绝；Java 签发的短期 RS256 JWT（仅在显式开启 JWKS 验签时放行）由 Java 侧管控账号状态。
                raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
            return signed
        # R58E（agy R2）：客户端显式声明了登录身份（t: 或 JWT）但验签失败 → 明确 401，禁止降级 d:/ip:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    guest_tok = guest_session.token_from_request(request)
    if guest_tok:
        gclaims = guest_session.verify(guest_tok)
        if gclaims:
            request.state.guest_iat = gclaims["iat"]
            return guest_session.principal(gclaims["device_id"])
        # F-02：guest_session 开启时，过期/伪造的 ky_guest cookie 不得静默回落 d:
        if cid.startswith(guest_session._TOKEN_PREFIX) or guest_session.enabled():
            raise _GuestExpiredError(
                status_code=401,
                detail="游客会话已失效，请重新完成人机验证",
            )
    if cid.startswith("d:"):
        # R27/R29：匿名身份下限 8 字符（前端已改 crypto 128 位）。过短的自报 id 既
        # 易被枚举，也不该被「补前缀」成另一个身份（此前 'd:abc' → 'd:d:abc'，非幂等）
        return cid if 8 <= len(cid) <= 80 else "ip:" + _client_ip(request)
    if cid and not cid.startswith(("u:", "t:")):
        # R58E（agy R2）：自报裸 id 同样受 8..80 长度约束——否则 'X-Client-Id: 1'
        # 会变成合法 'd:1' 绕过下限与限流身份粒度
        short = "d:" + cid[:64]
        return short if 8 <= len(short) <= 80 else "ip:" + _client_ip(request)
    return "ip:" + _client_ip(request)


def _authed(request: Request) -> str | None:
    """已验签的登录身份（t: HMAC 或 opt-in Java RS256 JWT）→ 返回 owner，否则 None。"""
    cid = (request.headers.get("x-client-id") or "").strip()[:4096]
    _auth_hdr = (request.headers.get("authorization") or "").strip()[:4096]
    bearer_tok = _auth_hdr[7:].strip() if _auth_hdr.lower().startswith("bearer ") else ""
    if not cid.startswith("t:") and bearer_tok.startswith("t:"):
        cid = bearer_tok
    if not cid.startswith("t:") and _looks_like_java_jwt(bearer_tok):
        cid = bearer_tok
    if cid.startswith("t:") or _looks_like_java_jwt(cid):
        return _verify_user_token(cid)
    return None


def _verify_user_token(token: str) -> str | None:
    """GEMINI-F03: verify a login token AND its live account state/version.

    `_verify_token` only checks HMAC+expiry, so a disabled account or a token
    minted before a password reset stayed usable on asset/attachment routes.
    """
    tok = (token or "").strip()
    is_java_jwt = _looks_like_java_jwt(tok)
    claims = _verify_token_claims(tok)
    if not claims:
        return None
    signed, ver = claims
    try:
        user = _auth_user(signed)
    except Exception:
        return None
    if user is not None:
        if not is_java_jwt and (user["status"] != "active" or int(ver) != int(user["token_version"])):
            return None
    elif ver and not is_java_jwt:
        # F04 闭环：带 token_version 的新签发 HMAC token 若账号已删除/不存在，一律拒绝
        return None
    return signed


def _not_placeholder_sql(alias: str = "threads") -> str:
    """R49：测试空占位会话的排除谓词。

    tests/test_r25.py 的夹具会往共享库插 owner='' 的 legacy-* 空「历史会话」
    （固定 updated_at、无消息）；登录列表的批量认领把它们整批吸进账号，
    侧栏出现成排重复占位。带消息的无主 legacy 仍按 R25 认领/列出，
    直读认领（_require_owner）不受影响。"""
    return (f"NOT ({alias}.thread_id LIKE 'legacy-%'"
            f" AND {alias}.title='历史会话'"
            f" AND {alias}.updated_at='2026-01-01T00:00:00+00:00'"
            f" AND NOT EXISTS (SELECT 1 FROM thread_messages _ph"
            f"                 WHERE _ph.thread_id={alias}.thread_id))")


def _claim_legacy(thread_id: str, owner: str):
    """把无主历史会话认领给（已验签的）当前登录身份。"""
    with _db() as con:
        con.execute("UPDATE threads SET owner=? WHERE thread_id=?"
                    " AND COALESCE(owner,'')=''", (owner, thread_id))


def _require_owner(thread_id: str, owner: str, authed: str | None = None):
    """越权保护：非本人会话一律 404（不泄漏存在性）。

    R25：无主历史会话（R20 之前没有 owner 列）此前对**所有人**放行——线上
    实测 238 条历史会话（含用户本人）对任何新访客可见，违背「每个用户的对
    话专属」。现改为只对已验签的登录身份放行，并在访问时认领归属；匿名设备
    一律 404。"""
    with _db() as con:
        row = con.execute("SELECT owner FROM threads WHERE thread_id=?",
                          (thread_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="会话不存在")
    cur = row[0] or ""
    if cur and cur == owner:
        return
    if not cur and authed:                 # 仅登录身份可认领无主会话
        _claim_legacy(thread_id, authed)
        return
    raise HTTPException(status_code=404, detail="会话不存在")


def _no_device(owner: str) -> bool:
    """R58E（审核 T2-1 medium）：无 x-client-id 的客户端退化为 ip:<出口IP>——
    同一 NAT/校园网出口后的多名访客互为同一身份，会话互相可见、可改名、可删。
    ip: 兜底身份永远为临时模式；签名游客 `g:` 仅当 KAUYAN_GUEST_SESSION=1 且
    KAUYAN_GUEST_PERSIST=1 时允许持久化会话。"""
    if not owner or owner.startswith("ip:"):
        return True
    if owner.startswith("g:"):
        return not guest_session.persist_enabled()
    return False


_COMPARE_ITEM_KEYS = (
    "school", "major_code", "major_name", "year", "yuanxian", "score_w",
    "natline", "study_mode", "subject_scheme", "risk_tier",
    "w_q10", "w_q50", "w_q90", "abstain_reason",
)
_COMPARE_CITE_KEYS = (
    "url", "evidence_ref", "grade", "line_grain", "caliber",
    "value_status", "year", "major_code", "quote",
)


def _clamp_share_messages(msgs: list[dict]) -> list[dict]:
    """R2-E.1 守住 shares 200KB 配额：父块全文截断 <=1200 字并按 parent_id 去重。"""
    import copy

    out = copy.deepcopy(msgs)
    seen_pid: set[str] = set()
    for m in out:
        if not isinstance(m, dict):
            continue
        for c in (m.get("citations") or []):
            if not isinstance(c, dict) or not c.get("parent_text"):
                continue
            pid = str(c.get("parent_id") or c.get("url") or "")
            if pid and pid in seen_pid:
                c.pop("parent_text", None)
            else:
                if pid:
                    seen_pid.add(pid)
                c["parent_text"] = str(c["parent_text"])[:1200]
    return out


def _build_brief_card(final: dict) -> dict | None:
    """R2-F.3：单校速览抬头卡（受 KY_UI_CHIPS 门控，fail-soft 不阻塞主问答）。"""
    if os.environ.get("KY_UI_CHIPS", "0").strip().lower() not in ("1", "true", "on"):
        return None
    if final.get("rejected") or final.get("multi_schools"):
        return None
    school = str(final.get("school") or "").strip()
    if not school:
        return None
    rows = final.get("rows") or []
    top = rows[0] if rows and isinstance(rows[0], dict) else {}
    card: dict = {
        "school": school,
        "major_code": final.get("major_code") or top.get("major_code"),
        "major_name": top.get("major_name"),
        "year": final.get("year") or top.get("year"),
        "yuanxian": top.get("yuanxian") if top.get("yuanxian") is not None else top.get("total"),
        "natline": top.get("natline") if top.get("natline") is not None else top.get("national_total_ref"),
        "w": top.get("w"),
        "study_mode": top.get("study_mode"),
    }
    mc = str(card.get("major_code") or "")
    if mc and os.environ.get("KY_FORECAST_API", "0").strip().lower() in ("1", "true", "on"):
        try:
            from .forecast import query as _fq
            fc = _fq.query_forecast_snapshots(school=school, major_code=mc)
            snaps = fc.get("items") or fc.get("snapshots") or []
            if snaps:
                s0 = snaps[0]
                card["forecast"] = {
                    "target_year": s0.get("target_year"),
                    "w_q10": s0.get("w_q10"),
                    "w_q50": s0.get("w_q50"),
                    "w_q90": s0.get("w_q90"),
                    "raw_q10_ref": s0.get("raw_q10_ref"),
                    "raw_q50_ref": s0.get("raw_q50_ref"),
                    "raw_q90_ref": s0.get("raw_q90_ref"),
                    "risk_tier": s0.get("risk_tier"),
                    "abstain_reason": s0.get("abstain_reason"),
                    "qualitative_signal": s0.get("qualitative_signal"),
                    "shock_drivers": s0.get("shock_drivers") or [],
                    "full_score_scale": s0.get("full_score_scale") or 500,
                    "p_boom": s0.get("p_boom"),
                    "p_bust": s0.get("p_bust"),
                    "boom_bust_note": s0.get("boom_bust_note"),
                }
        except Exception:
            pass
    return card


def _sanitize_compare_share(body: dict) -> dict:
    """N-03：仅保留脱敏公开对比字段，严格剥离个人预估分/偏好/owner 等隐私项。"""
    raw_items = body.get("items")
    if not isinstance(raw_items, list) or not (1 <= len(raw_items) <= 12):
        raise ValueError("compare items range")
    items: list[dict] = []
    for it in raw_items:
        if not isinstance(it, dict):
            raise ValueError("compare item dict")
        clean_it = {k: it[k] for k in _COMPARE_ITEM_KEYS if k in it and it[k] is not None}
        if not clean_it.get("school") and not clean_it.get("major_code"):
            raise ValueError("compare item missing key")
        items.append(clean_it)
    cits: list[dict] = []
    for c in (body.get("citations") or [])[:24]:
        if isinstance(c, dict):
            cc = {k: c[k] for k in _COMPARE_CITE_KEYS if k in c and c[k] is not None}
            if "quote" in cc:
                cc["quote"] = str(cc["quote"])[:120]
            cits.append(cc)
    out: dict = {"type": "compare_v1", "items": items}
    if body.get("title"):
        out["title"] = str(body["title"]).strip()[:80]
    if body.get("notes"):
        out["notes"] = str(body["notes"]).strip()[:300]
    if cits:
        out["citations"] = cits
    return out


# C0b（PLAN-W5-REMAINING-20261130-01）：每 owner 订阅数上限——runtime.db
# <5MB litestream 红线；asset 有流控、feed 有 token，订阅不能无限膨胀。
_SUB_MAX_PER_OWNER_DEFAULT = 50


def _sub_max_per_owner() -> int:
    """每 owner 订阅上限：默认 50，env KAUYAN_SUB_MAX_PER_OWNER 可覆写；
    非法/非正值回落默认（请求时读 env，便于测试与运维不改代码调额）。"""
    try:
        v = int(os.environ.get("KAUYAN_SUB_MAX_PER_OWNER") or "")
    except ValueError:
        return _SUB_MAX_PER_OWNER_DEFAULT
    return v if v > 0 else _SUB_MAX_PER_OWNER_DEFAULT


_TRUSTED_PROXY_CACHE: tuple[str, tuple] = ("", ())


def _trusted_proxy_nets() -> tuple:
    global _TRUSTED_PROXY_CACHE
    raw = (os.environ.get("KAUYAN_TRUSTED_PROXIES") or "").strip()
    if raw == _TRUSTED_PROXY_CACHE[0]:
        return _TRUSTED_PROXY_CACHE[1]
    nets = []
    for item in raw.split(","):
        tok = item.strip()
        if not tok:
            continue
        try:
            nets.append(ipaddress.ip_network(tok, strict=False))
        except ValueError:
            _log.warning("invalid KAUYAN_TRUSTED_PROXIES entry ignored: %r", tok)
    res = tuple(nets)
    _TRUSTED_PROXY_CACHE = (raw, res)
    return res


def _is_trusted_proxy(addr: str, nets: tuple) -> bool:
    if not addr or not nets:
        return False
    try:
        ip_obj = ipaddress.ip_address(addr.strip())
    except ValueError:
        return False
    return any(ip_obj in net for net in nets)


def _client_ip(request: Request) -> str:
    """限流键：若配置 KAUYAN_TRUSTED_PROXIES，则仅信任白名单反代，从右向左
    剥离可信跳提取客户端真实 IP；仅当请求确实经过非回环可信边缘跳（如 edge-node
    Caddy mTLS 校验并覆写 X-Verified-Client-IP）时采信受控头；未配置时维持既往末跳口径。
    审核 F03：生产由 deploy/kaoyan-api.service 固定配置 KAUYAN_TRUSTED_PROXIES。"""
    peer = request.client.host if request.client else "unknown"
    xff = request.headers.get("x-forwarded-for", "")
    nets = _trusted_proxy_nets()
    if nets:
        if not _is_trusted_proxy(peer, nets):
            return peer or "unknown"
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        # 仅当 XFF 中存在非回环可信反代（如 edge-node Tailnet IP）且末跳可信时，
        # 才采信边缘覆写的 X-Verified-Client-IP（防本机/Tailnet 直连伪造）。
        if hops and _is_trusted_proxy(hops[-1], nets):
            try:
                is_non_loopback_relay = not ipaddress.ip_address(hops[-1]).is_loopback
            except ValueError:
                is_non_loopback_relay = False
            if is_non_loopback_relay:
                v_ip = (request.headers.get("x-verified-client-ip") or "").strip()
                if v_ip:
                    try:
                        return str(ipaddress.ip_address(v_ip))
                    except ValueError:
                        _log.warning("invalid x-verified-client-ip ignored: %r", v_ip[:64])
        for hop in reversed(hops):
            if not _is_trusted_proxy(hop, nets):
                return hop
        return hops[0] if hops else (peer or "unknown")
    if xff:
        # R23：未配可信代理表时暂沿用末跳（由反代追加）；首跳可自填，勿直接采信
        return xff.split(",")[-1].strip() or "unknown"
    return peer or "unknown"

_LOGIN_HITS: dict[str, list[float]] = {}
_LOGIN_LOCK = threading.Lock()


def _login_bucket_ok(username: str, limit: int = 5, window: float = 60.0) -> bool:
    """R27：登录第二桶（按用户名，60s 内 5 次）。IP 桶挡横向、用户名桶挡纵向。"""
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.login_bucket_ok(
            _ephemeral_target(), username, limit=limit, window=window)
    import time as _t
    now = _t.monotonic()
    key = (username or "")[:64].lower()
    with _LOGIN_LOCK:
        hits = [x for x in _LOGIN_HITS.get(key, []) if now - x < window]
        if len(hits) >= limit:
            _LOGIN_HITS[key] = hits
            return False
        hits.append(now)
        _LOGIN_HITS[key] = hits
        if len(_LOGIN_HITS) > 500:                 # 简易上限，防字典膨胀
            for k in list(_LOGIN_HITS)[:100]:
                _LOGIN_HITS.pop(k, None)
    return True


_THREADS: dict[str, dict] = {}          # 内存热缓存（镜像 DB）
_ENTITY_TURNS: dict[str, list[int]] = {}  # FOCUS-RECOVERY：每 owner 的实体轮次计数
_THREAD_LOCK = threading.RLock()        # FastAPI 同步路由跑线程池，字典读写加锁
_THREAD_CAP = 200
_ACTIVE_BG_LOCK = threading.Lock()
_ACTIVE_BG_THREADS: set[threading.Thread] = set()


def _track_bg_thread(th: threading.Thread) -> threading.Thread:
    """登记 ask/cont 后台线程，供 lifespan shutdown 优雅等待收尾。"""
    with _ACTIVE_BG_LOCK:
        _ACTIVE_BG_THREADS.add(th)
    return th


def _untrack_bg_thread(th: threading.Thread) -> None:
    with _ACTIVE_BG_LOCK:
        _ACTIVE_BG_THREADS.discard(th)


def _join_bg_threads(timeout_s: float = 15.0) -> int:
    """在 lifespan shutdown 时有界等待在途 ask/cont 线程退出，返回仍未结束的数量。"""
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    with _ACTIVE_BG_LOCK:
        pending = list(_ACTIVE_BG_THREADS)
    for th in pending:
        remain = deadline - time.monotonic()
        if remain <= 0:
            break
        if th is not threading.current_thread() and th.is_alive():
            th.join(timeout=remain)
    with _ACTIVE_BG_LOCK:
        alive = [th for th in _ACTIVE_BG_THREADS if th.is_alive()]
        _ACTIVE_BG_THREADS.clear()
        _ACTIVE_BG_THREADS.update(alive)
        return len(alive)


def _thread_slots(tid: str | None) -> dict:
    """跨实例一致读取会话 slots（以 runtime.db updated_at 校验热缓存，防 @1/@2 脑裂）。"""
    if not tid:
        return {}
    with _THREAD_LOCK:
        mem = _THREADS.get(tid)
        mem_slots = dict(mem.get("slots") or {}) if mem is not None else None
        mem_ts = str(mem.get("updated_at") or "") if mem is not None else ""
    try:
        with _db() as con:
            row = con.execute(
                "SELECT slots_json, updated_at FROM threads WHERE thread_id=?", (tid,)
            ).fetchone()
    except sqlite3.Error:
        return mem_slots or {}
    if row is None:
        with _THREAD_LOCK:
            _THREADS.pop(tid, None)
        return {}
    db_ts = str(row[1] or "")
    if mem_slots is not None and mem_ts == db_ts:
        return mem_slots
    try:
        parsed = json.loads(row[0]) if row[0] else {}
        slots_out = parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return mem_slots or {}
    with _THREAD_LOCK:
        cur = _THREADS.get(tid)
        if cur is not None:
            cur["slots"] = dict(slots_out)
            cur["updated_at"] = db_ts
    return slots_out
# MEMORY-20261116-01：8→12（最近 4 轮→6 轮）——跨会话恢复依赖更长的线程内窗口；
# 配合注入预算（_MEM_BUDGET）控制上下文总量。
# CONTEXT-WINDOW-20261118-01：12→16（6 轮→8 轮）——外部多轮研究建议近期窗口
# 适度加长，但配合 threads.summary + 800 字注入预算，不无限增长。
_HISTORY_CAP = 16                       # 保留最近 8 轮（user+assistant 各一）
# R40：进模型上下文的历史里，assistant 长答案截断（只影响上下文，DB 全文不动）。
# 依据：模板降级时一条答案可达 4000+ 字，4 轮就把上下文吃掉 8k+ 字；
# 业界做法是"最近若干轮 + 摘要"而不是全文回灌（R39b 外部资料，见 findings §11）。
# MEMORY-20261116-01：300→600——长表格答案截太狠会丢关键行，预算由注入侧兜底。
_HISTORY_MSG_CHARS = 600
from .memory_service import (  # noqa: F401
    _SLOT_KEYS, _MEM_CAP, _MEM_FACT_CAP, _MEM_LEN, _MEM_INJECT, _MEM_SCAN, _MEM_BUDGET, _MEM_SLOT_TTL_DAYS, _MEM_SESSION_TTL_DAYS, _mem_enabled, _mem_ts_fresh, _memory_relevant, _memory_scope_ok, _rows_digest, _thread_summary_text, _slots_line, _memory_pick, _memory_pick_single, _memory_evict, _MEM_POOL, _PENDING, _PENDING_MAX, _PENDING_LOCK, _PII_RE_MEM, _mem_llm_enabled, _mem_llm, _MEM_NEG_RE, _MEM_PREF_RE, _fact_upsert, _memory_extract_job, _bump_mem, _memory_extract_async, _memory_autowrite, _inherit_notice, _topic_switch, _resolve_ordinal, _topic_focus_from_history, _inherit_cross_session_v3, _inherit_cross_session,
)
# MEMORY-20261117-05：仅复数校名回指跨会话合并多个 thread；单数回指保持最近一条。
_MULTI_SCHOOL_REF_RE = _re.compile(
    r"两个(?:学校|院校|大学)|两所|这两个(?:学校|院校)|那两所|几所学校|这些学校")
# 线程内历史的总字数预算（防 12 条 assistant 长答把 prompt 撑爆；先截单条再去最旧）。
_HISTORY_BUDGET = 6000


_WR_LOCAL = threading.local()


def _runtime_target() -> Path:
    return resolve_runtime_db(_DB)


def _ephemeral_target() -> Path:
    return resolve_ephemeral_db(_DB)


def _catalog_target() -> Path:
    return resolve_catalog_db(_DB)


_EPH_INIT_LOCK = threading.Lock()
_EPH_INIT_DONE: set[str] = set()


def _open_rw_con(target: Path, *, is_ephemeral: bool = False) -> sqlite3.Connection:
    conns = getattr(_WR_LOCAL, "conns", None)
    if conns is None:
        conns = {}
        _WR_LOCAL.conns = conns
    s = str(target)
    _tmp_db = ".pytest_tmp" in s or "pytest-of-" in s
    con = conns.get(s) if not _tmp_db else None
    if con is not None:
        try:
            con.execute("SELECT 1")
            return con
        except sqlite3.Error:
            try:
                con.close()
            except sqlite3.Error:
                pass
            conns.pop(s, None)
    target.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(target, timeout=10)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        con.execute("PRAGMA cache_size=-1000")
        con.execute("PRAGMA mmap_size=0")
        con.execute("PRAGMA temp_store=MEMORY")
        # 不硬设 0，防止 Litestream 退出时 WAL 无界膨胀；Litestream 在线期间其只读事务天然挡住截断
        con.execute("PRAGMA wal_autocheckpoint=2000")
    except sqlite3.Error:
        pass
    jm = con.execute("PRAGMA journal_mode").fetchone()[0]
    con.execute("PRAGMA synchronous=NORMAL" if str(jm).lower() == "wal"
                else "PRAGMA synchronous=FULL")
    if is_ephemeral:
        if _tmp_db:
            schema.init_ephemeral_schema(con)
        else:
            need_init = False
            with _EPH_INIT_LOCK:
                if s not in _EPH_INIT_DONE:
                    need_init = True
            if need_init:
                schema.init_ephemeral_schema(con)
                with _EPH_INIT_LOCK:
                    _EPH_INIT_DONE.add(s)
    if not _tmp_db:
        conns[s] = con
    return con


def _db() -> sqlite3.Connection:
    return _open_rw_con(_runtime_target(), is_ephemeral=False)


def _rows_as_dicts(cur: sqlite3.Cursor, rows) -> list[dict]:
    """把 tuple 行按 cursor.description 列名转 dict（不改共享连接 row_factory）。"""
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in rows]


def _ephemeral_db() -> sqlite3.Connection:
    rt = _runtime_target()
    ep = _ephemeral_target()
    if ep == rt:
        return _db()
    return _open_rw_con(ep, is_ephemeral=True)


def _init_db():
    rt = _runtime_target()
    ep = _ephemeral_target()
    with _db() as con:
        try:
            con.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        schema.migrate_runtime_db(con, rt, init_auth_fn=auth.init_db)
        try:
            limits.prune_usage(con)
        except sqlite3.Error:
            pass
    if ep != rt:
        with _ephemeral_db() as econ:
            try:
                econ.execute("PRAGMA journal_mode=WAL")
            except sqlite3.Error:
                pass
            schema.init_ephemeral_schema(econ)


_RID_RE = _re.compile(r"[A-Za-z0-9._-]{8,64}")


def _request_id(request: Request) -> str:
    """请求级 trace id：合法 X-Request-ID 透传，否则生成 16 hex。

    CAPABILITY-P1：入口到日志到 SSE done 用同一个 id，排障可串起来。"""
    v = (request.headers.get("x-request-id") or "").strip()
    return v if _RID_RE.fullmatch(v) else uuid.uuid4().hex[:16]


def _sse(event: str, data, eid: str | None = None) -> str:
    head = f"id: {eid}\n" if eid else ""
    # OPT-20261120 B5：meta 帧带 retry: 3000（sse-starlette 模式）——提示
    # EventSource 重连间隔 3s，与服务端 _JOB_TTL=120s 缓冲窗口对齐。
    retry = "retry: 3000\n" if event == "meta" else ""
    return (head + retry + f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}"
            "\n\n")


# ============================================================
# CAPABILITY-P1：请求级幂等 + SSE 续传
# - JSON 完成结果按 (owner, Idempotency-Key) TTL 缓存，重复请求直接重放；
# - SSE 生成放进后台线程，帧按 <rid>:<seq> 编号保留 120s；断线后带
#   Last-Event-ID 可续放，未知/过期返回 410；
# - 无消费者超过 20s 停止上游生成，防断线后继续烧 token。
# ============================================================
_IDEMP_TTL = 600.0
_IDEMP_MAX = 128
_IDEMP_LOCK = threading.Lock()
_IDEMP: dict[tuple[str, str], dict] = {}
_IDEMP_BUSY: set[tuple[str, str]] = set()

_JOB_TTL = 120.0
_JOB_MAX = 32
_JOB_ORPHAN_S = 20.0
_JOBS: dict[str, "_StreamJob"] = {}
_KEY_RID: dict[tuple[str, str], str] = {}
_JOBS_LOCK = threading.Lock()


def _parse_last_event_id(v: str | None) -> tuple[str | None, int]:
    m = _re.fullmatch(r"([A-Za-z0-9._-]{1,64}):(\d{1,9})", (v or "").strip())
    return (m.group(1), int(m.group(2))) if m else (None, 0)


def _idem_fp(q: str, thread_id: str | None, extra: dict | None) -> str:
    """幂等键必须绑定请求内容：同 key 换问题不得重放旧答案。"""
    raw = json.dumps({"q": q, "thread_id": thread_id, "extra": extra or {}},
                     ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _idem_begin(owner: str, key: str) -> bool:
    if not key:
        return True
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.idem_begin(_ephemeral_target(), owner, key)
    with _IDEMP_LOCK:
        k = (owner, key)
        if k in _IDEMP_BUSY:
            return False
        _IDEMP_BUSY.add(k)
        return True


def _idem_end(owner: str, key: str, payload: dict | None,
              fp: str = "") -> None:
    if not key:
        return
    if ephemeral_state.cross_worker_enabled():
        ephemeral_state.idem_end(_ephemeral_target(), owner, key, payload, fp)
        return
    with _IDEMP_LOCK:
        k = (owner, key)
        _IDEMP_BUSY.discard(k)
        if payload is not None:
            now = time.monotonic()
            for old in [x for x, v in _IDEMP.items()
                        if now - v["ts"] > _IDEMP_TTL]:
                _IDEMP.pop(old, None)
            if len(_IDEMP) >= _IDEMP_MAX:
                oldest = min(_IDEMP.items(), key=lambda kv: kv[1]["ts"])[0]
                _IDEMP.pop(oldest, None)
            _IDEMP[k] = {"ts": now, "payload": payload, "fp": fp}


def _idem_get(owner: str, key: str, fp: str) -> tuple[dict | None, bool]:
    """返回 (缓存 payload, 是否同一请求)。key 已用于别的请求时 match=False。"""
    if not key:
        return None, True
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.idem_get(_ephemeral_target(), owner, key, fp)
    with _IDEMP_LOCK:
        v = _IDEMP.get((owner, key))
        if not v or time.monotonic() - v["ts"] > _IDEMP_TTL:
            _IDEMP.pop((owner, key), None)
            return None, True
        return v["payload"], v.get("fp") == fp


class _StreamJob:
    """一次 SSE 生成的帧缓冲：生产者只写，任意多消费者按 seq 读。"""

    def __init__(self, rid: str, owner: str):
        self.rid = rid
        self.owner = owner
        self.created = time.monotonic()
        self.finished_at: float | None = None
        self.frames: list[str] = []
        self.done = False
        self.outcome: str | None = None
        self.cancelled = False
        self.user_cancelled = False
        self.thread_id = ""
        self.allow_bg = False
        self.cancel_event = threading.Event()
        self.cond = threading.Condition()
        self.attached = 0
        self.orphan_at: float | None = None

    def cancel(self, *, by_user: bool = True) -> None:
        with self.cond:
            if by_user:
                self.user_cancelled = True
            self.cancelled = True
            self.cancel_event.set()
            self.cond.notify_all()

    def emit(self, event: str, data) -> None:
        with self.cond:
            if self.cancelled and not self.user_cancelled:
                return
            if self.done:
                return
            seq = len(self.frames) + 1
            self.frames.append(_sse(event, data, eid=f"{self.rid}:{seq}"))
            self.cond.notify_all()

    def finish(self, outcome: str = "completed") -> None:
        with self.cond:
            self.done = True
            self.outcome = outcome
            self.finished_at = time.monotonic()
            self.cond.notify_all()

    def attach(self) -> None:
        with self.cond:
            self.attached += 1
            self.orphan_at = None

    def detach(self) -> None:
        with self.cond:
            self.attached = max(0, self.attached - 1)
            if self.attached == 0 and not self.done:
                self.orphan_at = time.monotonic()

    def mark_bg(self) -> None:
        with self.cond:
            self.allow_bg = True
            self.orphan_at = None

    def should_stop(self) -> bool:
        with self.cond:
            if self.cancelled:
                return True
            if self.allow_bg:
                return False
            if (self.orphan_at is not None and not self.done
                    and time.monotonic() - self.orphan_at > _JOB_ORPHAN_S):
                self.cancelled = True
                self.cancel_event.set()
            return self.cancelled

    # OPT-20261120 B5：ping 周期（类属性，测试可缩短覆盖保活路径）
    PING_INTERVAL = 15.0

    def iter_frames(self, after_seq: int = 0):
        """从 after_seq+1 帧开始读；生产者结束且读完即返回。

        OPT-20261120 B5（sse-starlette 裁定：借餴模式不引依赖）：空闲 >15s 时
        yield SSE 注释帧 `: ping` 保活——不 append 进 frames、不占 seq，
        续传语义与帧重放完全不变；防中间代理按空闲超时切连接。
        """
        self.attach()
        last_out = time.monotonic()
        try:
            i = max(0, int(after_seq))
            deadline = self.created + 300.0
            while True:
                with self.cond:
                    waited_from = time.monotonic()
                    while (len(self.frames) <= i and not self.done
                           and not (self.cancelled and not self.user_cancelled)):
                        remain = deadline - time.monotonic()
                        if remain <= 0:
                            break
                        # B5：wait 上限同时受 ping 周期约束；睡满一个 ping
                        # 周期就退出内层——否则醒后即睡，ping 分支永远到不了。
                        self.cond.wait(timeout=min(5.0, self.PING_INTERVAL,
                                                   max(0.05, remain)))
                        if time.monotonic() - waited_from >= self.PING_INTERVAL:
                            break
                    batch = self.frames[i:]
                    done = self.done or (self.cancelled and not self.user_cancelled)
                now = time.monotonic()
                if batch:
                    for frame in batch:
                        yield frame
                    i += len(batch)
                    last_out = now
                    continue
                if done or now >= deadline:
                    return
                if now - last_out >= self.PING_INTERVAL:
                    # SSE 注释行：EventSource 与自研 sse.js 解析器都忽略
                    # 非 id/event/data 行，不影响前端与续传。
                    yield ": ping\n\n"
                    last_out = now
        finally:
            self.detach()


def _finalize_memory_claim(job) -> None:
    state = "completed" if job.done and getattr(job, "outcome", None) == "completed" else "failed"
    with _PAUSED_LOCK:
        for claim in _PAUSED_CLAIMS.values():
            if claim.get("cont_rid") == job.rid and claim.get("state") == "running":
                claim["state"] = state
                claim["lease_until"] = 0.0
                claim["updated_at"] = time.monotonic()


def _job_purge(now: float) -> None:
    dead = []
    for rid, job in _JOBS.items():
        if (job.done and job.finished_at is not None
                and now - job.finished_at > _JOB_TTL):
            dead.append(rid)
        elif not job.done and now - job.created > 300.0:
            dead.append(rid)
    for rid in dead:
        job = _JOBS.get(rid)
        if job is not None:
            _finalize_memory_claim(job)
        _JOBS.pop(rid, None)
        for k, v in list(_KEY_RID.items()):
            if v[0] == rid:
                _KEY_RID.pop(k, None)


def _new_stream_job(rid: str, owner: str):
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.DbStreamJob(
            rid, owner, _ephemeral_target(), _sse, orphan_s=_JOB_ORPHAN_S)
    return _StreamJob(rid, owner)


def _job_register(job, owner: str, idem_key: str = "",
                  fp: str = "", thread_id: str = "") -> None:
    if thread_id:
        job.thread_id = str(thread_id)
    if ephemeral_state.cross_worker_enabled():
        try:
            ephemeral_state.job_register(
                _ephemeral_target(), job, owner, idem_key, fp,
                job_max=_JOB_MAX, thread_id=str(thread_id or getattr(job, "thread_id", "") or ""))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="request_id 冲突，请重试") from exc
        return
    now = time.monotonic()
    with _JOBS_LOCK:
        _job_purge(now)
        if job.rid in _JOBS:
            raise HTTPException(status_code=409, detail="request_id 冲突，请重试")
        _JOBS[job.rid] = job
        if idem_key:
            _KEY_RID[(owner, idem_key)] = (job.rid, fp)
        if len(_JOBS) > _JOB_MAX:
            done = [rid for rid, j in _JOBS.items() if j.done]
            pool = done or list(_JOBS)
            victim = min(pool, key=lambda rid: _JOBS[rid].created)
            victim_job = _JOBS.get(victim)
            if victim_job is not None:
                _finalize_memory_claim(victim_job)
            _JOBS.pop(victim, None)
            for k, v in list(_KEY_RID.items()):
                if v[0] == victim:
                    _KEY_RID.pop(k, None)


def _job_get(rid: str):
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.job_get(_ephemeral_target(), rid, _sse)
    with _JOBS_LOCK:
        _job_purge(time.monotonic())
        return _JOBS.get(rid)


def _job_set_thread(job, thread_id: str) -> None:
    if not job or not thread_id:
        return
    job.thread_id = str(thread_id)
    if ephemeral_state.cross_worker_enabled():
        try:
            ephemeral_state.job_set_thread(_ephemeral_target(), job.rid, str(thread_id))
        except sqlite3.Error:
            _log.warning("job_set_thread failed rid=%s", job.rid)


def _job_list_active(owner: str) -> dict[str, str]:
    if not owner:
        return {}
    if ephemeral_state.cross_worker_enabled():
        try:
            return ephemeral_state.job_list_active(_ephemeral_target(), owner)
        except sqlite3.Error:
            return {}
    out: dict[str, str] = {}
    with _JOBS_LOCK:
        for rid, j in _JOBS.items():
            if j.owner == owner and not j.done and not j.cancelled and getattr(j, "thread_id", ""):
                out[j.thread_id] = rid
    return out


_PAUSED_TTL = 1800.0
_PAUSED_MAX = 64
_CLAIM_RENEW_S = 30.0
_PAUSED_JOBS: dict[tuple[str, str], dict] = {}
_PAUSED_CLAIMS: dict[tuple[str, str], dict] = {}
_PAUSED_LOCK = threading.Lock()


def _paused_save(owner: str, rid: str, data: dict) -> None:
    if ephemeral_state.cross_worker_enabled():
        ephemeral_state.paused_save(
            _ephemeral_target(), owner, rid, data,
            ttl=_PAUSED_TTL, max_rows=_PAUSED_MAX)
        return
    now = time.monotonic()
    with _PAUSED_LOCK:
        for k in [k for k, v in _PAUSED_JOBS.items() if now - v.get("ts", 0.0) > _PAUSED_TTL]:
            _PAUSED_JOBS.pop(k, None)
        if len(_PAUSED_JOBS) >= _PAUSED_MAX:
            victim = min(_PAUSED_JOBS, key=lambda k: _PAUSED_JOBS[k].get("ts", 0.0))
            _PAUSED_JOBS.pop(victim, None)
        _PAUSED_JOBS[(owner, rid)] = {**data, "ts": now}
        _PAUSED_CLAIMS[(owner, rid)] = {
            "state": "pending", "lease_until": 0.0, "cont_rid": "", "updated_at": now,
        }


def _paused_get(owner: str, rid: str) -> dict | None:
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.paused_get(
            _ephemeral_target(), owner, rid, ttl=_PAUSED_TTL)
    now = time.monotonic()
    with _PAUSED_LOCK:
        v = _PAUSED_JOBS.get((owner, rid))
        if v and now - v.get("ts", 0.0) <= _PAUSED_TTL:
            return dict(v)
    return None


def _paused_state(owner: str, rid: str) -> str | None:
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.paused_state(_ephemeral_target(), owner, rid)
    with _PAUSED_LOCK:
        claim = _PAUSED_CLAIMS.get((owner, rid))
        return str(claim.get("state", "pending")) if claim else None


def _paused_claim(owner: str, rid: str, cont_rid: str = "") -> dict | None:
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.paused_claim(
            _ephemeral_target(), owner, rid, ttl=_PAUSED_TTL, cont_rid=cont_rid)
    now = time.monotonic()
    with _PAUSED_LOCK:
        data = _PAUSED_JOBS.get((owner, rid))
        claim = _PAUSED_CLAIMS.get((owner, rid))
        if not data or not claim or now - data.get("ts", 0.0) > _PAUSED_TTL:
            return None
        state = claim.get("state", "pending")
        lease_until = float(claim.get("lease_until") or 0.0)
        old_cont = claim.get("cont_rid") or ""
    if state == "completed" or (state == "running" and now < lease_until):
        return None
    if state == "running" and old_cont:
        old_job = _job_get(old_cont)
        if old_job is not None:
            if not old_job.done:
                return None
            if old_job.done and getattr(old_job, "outcome", None) == "completed":
                with _PAUSED_LOCK:
                    cur = _PAUSED_CLAIMS.get((owner, rid))
                    if cur and cur.get("cont_rid") == old_cont:
                        cur["state"] = "completed"
                        cur["lease_until"] = 0.0
                return None
    with _PAUSED_LOCK:
        data = _PAUSED_JOBS.get((owner, rid))
        claim = _PAUSED_CLAIMS.get((owner, rid))
        if not data or not claim or claim.get("state") == "completed":
            return None
        if claim.get("state") == "running" and now < float(claim.get("lease_until") or 0.0):
            return None
        claim.update({"state": "running", "lease_until": now + 60.0,
                      "cont_rid": cont_rid, "updated_at": now})
        return dict(data)


def _paused_renew(owner: str, rid: str, cont_rid: str) -> bool:
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.paused_renew(_ephemeral_target(), owner, rid, cont_rid)
    now = time.monotonic()
    with _PAUSED_LOCK:
        claim = _PAUSED_CLAIMS.get((owner, rid))
        if not claim or claim.get("state") != "running" or claim.get("cont_rid") != cont_rid:
            return False
        claim["lease_until"] = now + 60.0
        claim["updated_at"] = now
        return True


def _paused_finish(owner: str, rid: str, cont_rid: str, state: str) -> None:
    if ephemeral_state.cross_worker_enabled():
        ephemeral_state.paused_finish(_ephemeral_target(), owner, rid, cont_rid, state)
        return
    with _PAUSED_LOCK:
        claim = _PAUSED_CLAIMS.get((owner, rid))
        if claim and claim.get("state") == "running" and claim.get("cont_rid") == cont_rid:
            claim["state"] = state
            claim["lease_until"] = 0.0
            claim["updated_at"] = time.monotonic()


def _job_by_key(owner: str, key: str, fp: str):
    if not key:
        return None, True
    if ephemeral_state.cross_worker_enabled():
        return ephemeral_state.job_by_key(_ephemeral_target(), owner, key, fp, _sse)
    with _JOBS_LOCK:
        v = _KEY_RID.get((owner, key))
    if not v:
        return None, True
    job = _job_get(v[0])
    return job, (job is not None and v[1] == fp)


def _thread_state(thread_id: str | None, owner: str = "",
                  question: str = "", ephemeral: bool = False) -> tuple[str, dict]:
    """取（或建）thread 会话；合法 uuid 一律复用（重启/淘汰后从 DB 复活）。

    R58E（agy R1）：ephemeral（ip: 兜底身份）**完全不进 _THREADS**——不承诺
    多轮（此前注释声称「进程内仍可多轮」但实现上 thread_id 被重置+跳过
    _thread_save，多轮本就失效），且不再向 _THREADS 塞无主 UUID。"""
    tid = None
    if thread_id:
        try:
            uuid.UUID(str(thread_id))
            tid = str(thread_id)
        except ValueError:
            tid = None
    if ephemeral:
        # 临时模式：新 uuid、空上下文、零内存占用；客户端回传 thread_id 也无效
        return (tid or str(uuid.uuid4())), {"history": [], "prev_slots": {},
                                            "memory": {}}
    mem = None
    if tid:
        with _THREAD_LOCK:
            _raw_mem = _THREADS.get(tid)
            if _raw_mem is not None:
                mem = {
                    "history": list(_raw_mem.get("history") or []),
                    "total_msgs": int(_raw_mem.get("total_msgs") or 0),
                    "slots": dict(_raw_mem.get("slots") or {}),
                    "summary": str(_raw_mem.get("summary") or ""),
                    "updated_at": str(_raw_mem.get("updated_at") or ""),
                }
    if mem is not None and tid:
        # F-001 (--workers 4): 进程内热缓存命中时必须以 threads.updated_at 校验，
        # 防止其他 worker 已写入新轮次、回退或删除该会话导致的上下文撕裂。
        with _db() as con:
            row_ts = con.execute(
                "SELECT updated_at FROM threads WHERE thread_id=?", (tid,)
            ).fetchone()
        if row_ts is None:
            with _THREAD_LOCK:
                _THREADS.pop(tid, None)
            mem = None
        elif str(row_ts[0] or "") != str(mem.get("updated_at") or ""):
            mem = None
    if mem is None:
        hist, slots, summary, db_updated_at = [], {}, "", ""
        if tid:
            with _db() as con:
                rows = con.execute(
                    "SELECT role, content FROM thread_messages WHERE thread_id=?"
                    " ORDER BY id DESC LIMIT ?", (tid, _HISTORY_CAP)).fetchall()
                cnt_row = con.execute(
                    "SELECT COUNT(*) FROM thread_messages WHERE thread_id=?",
                    (tid,)).fetchone()
                total_msgs = int(cnt_row[0] or 0) if cnt_row else len(rows)
                slot_row = con.execute(
                    "SELECT slots_json, summary, updated_at FROM threads WHERE thread_id=?",
                    (tid,)).fetchone()
            hist = [{"role": r, "content": c} for r, c in reversed(rows)]
            if slot_row and slot_row[0]:
                try:
                    slots = json.loads(slot_row[0])
                except (ValueError, TypeError):
                    slots = {}
                if not isinstance(slots, dict):
                    slots = {}
            if slot_row and slot_row[1]:
                summary = str(slot_row[1])
            if slot_row and slot_row[2]:
                db_updated_at = str(slot_row[2])
        else:
            tid = str(uuid.uuid4())
            total_msgs = 0
        with _THREAD_LOCK:
            mem = {
                "history": hist,
                "total_msgs": total_msgs,
                "slots": slots,
                "summary": summary,
                "updated_at": db_updated_at,
            }
            _THREADS[tid] = mem
            # R58E（agy R1）：淘汰逻辑挪到唯一插入点
            if len(_THREADS) > _THREAD_CAP:
                for old in list(_THREADS)[:len(_THREADS) - _THREAD_CAP]:
                    _THREADS.pop(old, None)
    # MEMORY-20261116-01：跨会话槽位继承——当前线程无槽位且问题含跨会话指代时，
    # 读 owner 最近其它 thread 的 slots_json 作 prev_slots（只读不写回）；
    # 调用方须在 graph.invoke 前把 ctx["inherited"] pop 掉（不是 AgentState 通道）。
    prev = dict(mem["slots"])
    inherited = None
    inherited_summary = ""
    multi_ref = bool(_MULTI_SCHOOL_REF_RE.search(question or ""))
    # FOCUS-RECOVERY-20261118-01：话题切换时即使 prev 非空，也要按显式话题词
    # 去 owner 的其它 thread 里找回匹配焦点（修 R36「金融那两个」串北邮数据）。
    _topic = None
    if _mem_enabled(owner):
        from .query_parse import is_short_year_followup, parse_topic
        _topic = parse_topic(question or "")
        _short_year = is_short_year_followup(question or "")
    else:
        _short_year = False
    _topic_sw = bool(_topic and _topic_switch(question, prev))
    if ((not prev and (_CROSS_SESSION_RE.search(question or "") or _short_year))
            or _topic_sw):
        got = _inherit_cross_session_v3(owner, tid, multi=multi_ref,
                                        topic=_topic if _topic_sw else None,
                                        near_year=_short_year)
        if (not got or not any(got[0].get(k) for k in
                               ("school", "focus_schools", "major_code",
                                "major_codes"))) and _topic_sw and _topic:
            old = _topic_focus_from_history(tid, _topic, owner=owner)
            if old:
                got = old, {"reason": f"topic={_topic}"}, ""
        if got:
            inherited_slots, notice, inherited_summary = got
            if _topic_sw:               # 话题切换：整体替换 prev（不是并入旧焦点）
                prev = inherited_slots
            else:
                prev = inherited_slots
            inherited = notice
    qschools: set[str] = set(_extract_school_multi(question or ""))
    if not qschools:
        one = _extract_school(question or "")
        if one:
            qschools = {one}
    focus = set(qschools)
    if not focus:
        focus = {str(x) for x in (prev.get("focus_schools") or []) if x}
        if not focus and prev.get("school"):
            focus = {str(prev["school"])}
    slots_line = ""
    line = _slots_line(prev)
    if line and _memory_scope_ok(line, focus):
        slots_line = line
    summary_text = inherited_summary or str(mem.get("summary") or "")
    if not ((inherited_summary or not mem["history"])
            and _memory_scope_ok(summary_text, focus)):
        summary_text = ""
    # MEMORY-20261117-05：点名库外机构时不注入旧焦点；显式 note/fact 仍注入。
    if _mentions_unknown_inst(question or ""):
        slots_line = ""
        summary_text = ""
    memory = _memory_pick_single(
        owner, question, extras=[slots_line] if slots_line else [],
        summary=summary_text or None, focus=focus)
    # Phase 3.2（KY_MEM_EPISODIC_RECALL=0/1）：仅命中回忆线索时按需召回 Top-4，
    # 作为尾部块传给末尾 user 消息（绝不污染 system 静态前缀与历史前缀）。
    episodic_tail = ""
    if _mem_enabled(owner):
        from . import memory_recall as _mrec
        if _mrec.episodic_recall_enabled() and _mrec.needs_episodic_recall(question):
            try:
                _emb_fn = _mrec.make_sidecar_embed_fn()
                _q_s = str(question or "")
                _incl_rev = any(k in _q_s for k in ("之前", "改口", "放弃", "不再看", "排除", "撤回"))
                with _db() as con:
                    _ep_hits = _mrec.recall_memories(
                        con, owner, question, limit=4,
                        include_revoked=_incl_rev,
                        include_sessions=True, embed_fn=_emb_fn,
                        record_hits=True,
                    )
                episodic_tail = _mrec.format_episodic_tail(_ep_hits, exclude_texts=set(memory))
            except Exception as _ep_e:
                _log.warning("episodic recall skipped: %s", type(_ep_e).__name__)
                _mrec._bump_mem_err("episodic_recall", "error")
                episodic_tail = ""
    # FOCUS-RECOVERY：把当前实体轮次放进 ctx，router 据此执行 ≤2 轮作用域；
    # recent_entities 本身只存快照，不依赖 graph 访问进程内计数器。
    _ents_now = prev.get("recent_entities")
    if isinstance(_ents_now, dict):
        prev = dict(prev)
        _cur_t = (ephemeral_state.entity_turns_get(_ephemeral_target(), owner or "")
                  if ephemeral_state.cross_worker_enabled()
                  else _ENTITY_TURNS.setdefault(owner or "", [0])[0])
        prev["recent_entities"] = {
            **_ents_now,
            "current_turn": _cur_t,
        }
    # KV Cache 4 桶归因上下文（arXiv 2612.11419）：normal / epoch_roll / episodic_cue / channel_switch
    try:
        from . import llm as _llm_ctx
        from .history_window import epoch_start_offset, epoch_trim_enabled
        _n_tot = int(mem.get("total_msgs") or len(mem["history"]))
        _is_ep_roll = (
            epoch_trim_enabled()
            and _n_tot > _HISTORY_CAP
            and epoch_start_offset(_n_tot, trigger=_HISTORY_CAP, keep=8)
                != epoch_start_offset(max(0, _n_tot - 2), trigger=_HISTORY_CAP, keep=8)
        )
        _bucket = "episodic_cue" if episodic_tail else ("epoch_roll" if _is_ep_roll else "normal")
        _dyn_chars = len(str(question or "")) + len(episodic_tail or "") + sum(len(str(x)) for x in (memory or []))
        _dyn_tok_est = max(1, int(_dyn_chars * 0.65))
        _llm_ctx.set_request_cache_context(thread_id=tid, bucket=_bucket, dynamic_tokens_est=_dyn_tok_est)
    except Exception:
        pass
    return tid, {"history": _trim_history(mem["history"], total_msgs=mem.get("total_msgs")),
                 "history_total_msgs": int(mem.get("total_msgs") or len(mem["history"])),
                 "prev_slots": prev,
                 "memory": memory,
                 **({"episodic_tail": episodic_tail} if episodic_tail else {}),
                 **({"inherited": inherited} if inherited else {})}


def _trim_history(hist: list[dict], *, total_msgs: int | None = None) -> list[dict]:
    """R40 + Phase 2 Epoch：进 LLM 上下文的历史截断（DB/内存里的全文不动）。

    - 只截 assistant，user 原话保留；
    - KAUYAN_EPOCH_TRIM=1 且提供 total_msgs 时按分块冻结窗口切片，避免超上限后每轮滑窗位移击穿 KV Cache；
    - 总字数预算超过 _HISTORY_BUDGET 时仍按整轮保底淘汰。"""
    out = []
    for m in hist or []:
        c = str(m.get("content") or "")
        if m.get("role") == "assistant" and len(c) > _HISTORY_MSG_CHARS:
            c = c[:_HISTORY_MSG_CHARS - 1] + "…"      # B-02：含省略号恰 600 字
        out.append({"role": m.get("role"), "content": c})
    from .history_window import epoch_slice_history, epoch_trim_enabled
    if epoch_trim_enabled() and total_msgs is not None:
        out = epoch_slice_history(out, total_msgs=total_msgs, trigger=_HISTORY_CAP, keep=8)
    _ep_step = max(2, ((_HISTORY_CAP - 8) // 2) * 2)
    while len(out) > 4 and sum(len(m["content"]) for m in out) > _HISTORY_BUDGET:
        # 强制偶数整块 Epoch 步长淘汰（keep>=4 兜底防爆窗），避免破坏 user/assistant 交替
        if epoch_trim_enabled() and _ep_step >= 4 and len(out) > _ep_step + 4:
            out = out[_ep_step:]
        elif epoch_trim_enabled() and len(out) > 6:
            out = out[4:]
        else:
            out = out[2:]
    while len(out) > 2 and sum(len(m["content"]) for m in out) > _HISTORY_BUDGET:
        out = out[2:]
    while len(out) > _HISTORY_CAP:
        out = out[2:]          # B-01：条数帽——头部整轮淘汰，不尾切丢最新轮
    return out


def _slot_school(slots_json: str | None) -> str | None:
    """从 threads.slots_json 取校名（R35 侧栏分组用）；坏数据一律当没有。"""
    try:
        slots = json.loads(slots_json) if slots_json else None
    except (ValueError, TypeError):
        return None
    return (slots.get("school") if isinstance(slots, dict) else None)


def _thread_title(question: str, slots: dict) -> str:
    """R35：会话标题的**规则式**生成（零 LLM 调用）。

    有院校槽位时用「院校 + 专业码 + 年份」，否则退回问题前 16 字。只在首轮写入
    （`INSERT ... ON CONFLICT` 不动 title），所以标题稳定在「第一次问的那件事」上。
    对齐 ChatGPT 的自动标题，但不为它多调一次模型。"""
    s = slots or {}
    school = str(s.get("school") or "").strip()
    # R47：多校焦点没有单一 school，用焦点名单生成标题，避免回退成问题首句
    if not school:
        focus = [str(x) for x in (s.get("focus_schools") or []) if str(x).strip()]
        if focus:
            school = "、".join(focus[:2]) + (f" 等{len(focus)}所"
                                             if len(focus) > 2 else "")
    if school:
        bits = [school]
        if s.get("major_code"):
            bits.append(str(s["major_code"]))
        if s.get("year"):
            bits.append(str(s["year"]))
        return " ".join(bits)[:32]
    return (question or "").strip()[:16]


def _merge_slots(final: dict, prev: dict) -> dict:
    """本轮槽位合并（从 `_finish_state` 抽出，便于 staging 直接喂坏例）。

    MEMORY-20261117-01：换校/换焦点时，若本轮没有显式专业码或专业关键词命中的
    `major_codes`，**清空旧码**——否则「江财金融 → 换华科院线」会把 020204/025100
    当成华科的专业继续查，跨会话还会固化进 `slot:majors`。
    """
    _prev = dict(prev or {})
    _new = {k: final.get(k) for k in _SLOT_KEYS}
    rejected = bool(final.get("rejected"))
    planned = bool(final.get("planned"))
    intent = final.get("intent")

    def _changed(new_school, old_school) -> bool:
        return bool(new_school and old_school and new_school != old_school)

    if rejected or (planned and intent in ("chat", "clarify")):
        return dict(_prev)
    if planned:
        schools = [str(x) for x in (final.get("multi_schools") or []) if x]
        school = final.get("school")
        if school and school not in schools:
            schools = [school] + [s for s in schools if s != school]
        new_codes = _new.get("major_codes") or None
        prev_focus = set(_prev.get("focus_schools") or
                         ([_prev["school"]] if _prev.get("school") else []))
        focus_changed = bool(prev_focus and schools and prev_focus != set(schools))
        changed = _changed(school, _prev.get("school")) or focus_changed
        if changed and not _new.get("major_code") \
                and not _new.get("major_codes"):
            new_codes = None
        slots = {
            "school": school,
            "focus_schools": schools,
            "major_code": final.get("major_code"),
            "major_codes": (None if final.get("major_code")
                            else (new_codes or (None if changed
                                                else _prev.get("major_codes")))),
            "year": final.get("year"),
            "year_from": final.get("year_from"),
            "year_to": final.get("year_to"),
        }
    elif final.get("multi_schools"):
        multi = [str(x) for x in (final.get("multi_schools") or []) if x]
        prev_focus = set(_prev.get("focus_schools") or
                         ([_prev["school"]] if _prev.get("school") else []))
        focus_changed = bool(prev_focus and set(multi) and prev_focus != set(multi))
        new_codes = _new.get("major_codes") or None
        if focus_changed and not _new.get("major_code") \
                and not _new.get("major_codes"):
            new_codes = None
        slots = {
            "school": None,
            "focus_schools": multi,
            "major_code": (_new.get("major_code") if _new.get("major_code")
                           is not None else _prev.get("major_code")),
            "major_codes": (None if _new.get("major_code")
                            else (new_codes or (None if focus_changed
                                                else _prev.get("major_codes")))),
            "year": (_new.get("year") if _new.get("year") is not None
                     else _prev.get("year")),
            "year_from": final.get("year_from"),
            "year_to": final.get("year_to"),
        }
    else:
        changed = _changed(_new.get("school"), _prev.get("school"))
        slots = {
            "school": _new.get("school") if _new.get("school") is not None else _prev.get("school"),
            "major_code": (_new.get("major_code")
                           if (_new.get("major_code") is not None or changed)
                           else _prev.get("major_code")),
            "year": (_new.get("year")
                     if (_new.get("year") is not None or changed)
                     else _prev.get("year")),
        }
        new_codes = _new.get("major_codes") or None
        slots["major_codes"] = (None if slots.get("major_code")
                                else (new_codes or (None if changed
                                                    else _prev.get("major_codes"))))
        if slots.get("school"):
            slots["focus_schools"] = [slots["school"]]
        else:
            slots["focus_schools"] = (
                _prev.get("focus_schools")
                or ([_prev["school"]] if _prev.get("school") else []))
        slots["year_from"] = (_new.get("year_from")
                              if (_new.get("year_from") is not None or changed)
                              else _prev.get("year_from"))
        slots["year_to"] = (_new.get("year_to")
                            if (_new.get("year_to") is not None or changed)
                            else _prev.get("year_to"))
    # R47：单年与区间互斥，避免「那2027呢」之后仍带着旧区间
    if slots.get("year") is not None:
        slots["year_from"] = slots["year_to"] = None
    # SUBJECT-SEARCH-20261122-01：科目反查上下文跨轮继承（term/过滤/页号）。
    # 本轮 graph 未产出（其他话题）时沿用上一轮；续问「只看江苏/下一批」
    # 由 graph 检测器结合该上下文判定。rejected/chat/clarify 早已提前 return。
    # （不经 _SLOT_KEYS/_new：科目上下文只在同线程内继承，不进跨线程 picked。）
    slots["subject_search"] = (final.get("subject_search")
                               if final.get("subject_search") is not None
                               else _prev.get("subject_search"))
    if final.get("faceted_ctx"):
        slots["faceted_ctx"] = dict(final["faceted_ctx"])
    elif (final.get("school") or final.get("multi_schools")) and not final.get("faceted_ctx"):
        slots.pop("faceted_ctx", None)
    elif _prev.get("faceted_ctx"):
        slots["faceted_ctx"] = dict(_prev["faceted_ctx"])
    return slots


_GUEST_THREAD_CAP = 30
_GUEST_GLOBAL_CAP = 1000
_GUEST_TTL_DAYS = 30
_GUEST_META_MAX_BYTES = 32768
_GUEST_PRUNE_INTERVAL_S = 120.0
_GUEST_PRUNE_LOCK = threading.Lock()
_GUEST_PRUNE_LAST = [0.0]


def _clamp_guest_meta(meta: dict | None) -> dict | None:
    """F-07：限制游客消息 meta_json <= 32KB，防大图/重引用撑爆 5MB Litestream 红线。"""
    if not meta:
        return meta
    try:
        raw = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return None
    if len(raw) <= _GUEST_META_MAX_BYTES:
        return meta
    m = dict(meta)
    cits = m.get("citations")
    if isinstance(cits, list):
        slim = []
        for c in cits[:12]:
            if isinstance(c, dict):
                sc = dict(c)
                sc.pop("quote", None)
                slim.append(sc)
        m["citations"] = slim
        if len(json.dumps(m, ensure_ascii=False).encode("utf-8")) <= _GUEST_META_MAX_BYTES:
            return m
        m["citations"] = slim[:4]
    m.pop("web_images", None)
    if len(json.dumps(m, ensure_ascii=False).encode("utf-8")) <= _GUEST_META_MAX_BYTES:
        return m
    m.pop("charts", None)
    m["citations"] = []
    m["meta_clamped"] = True
    return m


def _cascade_delete_threads(con: sqlite3.Connection, tids: list[str]) -> int:
    if not tids:
        return 0
    ph = ",".join("?" for _ in tids)
    from . import assets_store
    assets_store.delete_by_threads(con, tids)
    con.execute(f"DELETE FROM thread_images WHERE thread_id IN ({ph})", tids)
    con.execute(f"DELETE FROM thread_messages WHERE thread_id IN ({ph})", tids)
    try:
        con.execute(f"DELETE FROM user_memory WHERE src_thread IN ({ph})", tids)
    except sqlite3.Error:
        pass
    cur = con.execute(f"DELETE FROM threads WHERE thread_id IN ({ph})", tids)
    for t in tids:
        _THREADS.pop(t, None)
    return int(cur.rowcount or 0)


def _prune_guest_global_sync() -> None:
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=_GUEST_TTL_DAYS)
                  ).isoformat(timespec="seconds")
        with _db() as con:
            expired = [r[0] for r in con.execute(
                "SELECT thread_id FROM threads WHERE owner LIKE 'g:%'"
                " AND updated_at < ? ORDER BY updated_at ASC LIMIT 20",
                (cutoff,)).fetchall()]
            if expired:
                _cascade_delete_threads(con, expired)
            overflow = [r[0] for r in con.execute(
                "SELECT thread_id FROM threads WHERE owner LIKE 'g:%'"
                " ORDER BY updated_at DESC LIMIT 20 OFFSET ?",
                (_GUEST_GLOBAL_CAP,)).fetchall()]
            if overflow:
                _cascade_delete_threads(con, overflow)
    except Exception as e:
        _log.debug("guest global prune skipped: %r", e)


def _schedule_guest_global_prune() -> None:
    import time as _t
    now_m = _t.monotonic()
    with _GUEST_PRUNE_LOCK:
        if now_m - _GUEST_PRUNE_LAST[0] < _GUEST_PRUNE_INTERVAL_S:
            return
        _GUEST_PRUNE_LAST[0] = now_m
    threading.Thread(target=_prune_guest_global_sync, daemon=True, name="guest-prune").start()


def _thread_ensure_user(tid: str, question: str, owner: str = "",
                        images: list | None = None) -> tuple[int | None, list[str]]:
    """B11：开问即落库 threads + user 消息，避免切换会话/中断导致整个对话蒸发。"""
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    is_guest = str(owner or "").startswith("g:")
    safe_images = [] if is_guest else (images or [])
    title = _thread_title(question, {})
    try:
        with _db() as con:
            con.execute(
                "INSERT INTO threads(thread_id,title,updated_at,slots_json,owner)"
                " VALUES(?,?,?,?,?)"
                " ON CONFLICT(thread_id) DO UPDATE SET"
                " updated_at=excluded.updated_at",
                (tid, title, now, "{}", owner))
            cur = con.execute(
                "INSERT INTO thread_messages(thread_id,role,content)"
                " VALUES(?,?,?)",
                (tid, "user", question))
            uid = int(cur.lastrowid)
            image_ids = _save_images(con, tid, uid, safe_images, now) if safe_images else []
            return uid, image_ids
    except sqlite3.Error as e:
        _log.warning("thread_ensure_user 失败降级 tid=%s: %s", tid, e)
        return None, []


def _thread_save_stopped(tid: str, question: str, owner: str = "",
                         meta: dict | None = None,
                         user_msg_id: int | None = None) -> int | None:
    """B11：用户主动停止时将 paused 占位/草稿落库（不抽取记忆），保证切回可见且可续写。

    返回插入的 assistant msg_id（供 /api/ask/continue 原地更新，避免重复落库）。"""
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    is_guest = str(owner or "").startswith("g:")
    safe_meta = _clamp_guest_meta(meta) if is_guest else meta
    title = _thread_title(question, {})
    try:
        with _db() as con:
            con.execute(
                "INSERT INTO threads(thread_id,title,updated_at,slots_json,owner)"
                " VALUES(?,?,?,?,?)"
                " ON CONFLICT(thread_id) DO UPDATE SET"
                " updated_at=excluded.updated_at",
                (tid, title, now, "{}", owner))
            if user_msg_id is None:
                con.execute(
                    "INSERT INTO thread_messages(thread_id,role,content) VALUES(?,?,?)",
                    (tid, "user", question))
            cur = con.execute(
                "INSERT INTO thread_messages(thread_id,role,content,meta_json) VALUES(?,?,?,?)",
                (tid, "assistant", "",
                 json.dumps(safe_meta, ensure_ascii=False) if safe_meta else None))
            aid = int(cur.lastrowid) if cur.lastrowid is not None else None
        with _THREAD_LOCK:
            _THREADS.pop(tid, None)
        return aid
    except sqlite3.Error as e:
        _log.warning("thread_save_stopped 失败降级 tid=%s: %s", tid, e)
        return None


def _thread_save(tid: str, question: str, answer: str, slots: dict, owner: str = "",
                 images: list | None = None, summarize: bool = False,
                 meta: dict | None = None, rows: list[dict] | None = None,
                 slots_fresh: bool | None = None,
                 user_msg_id: int | None = None,
                 existing_image_ids: list[str] | None = None) -> list[str]:
    """落库一轮问答，返回本轮图片 id 列表。R33：`images` 为 data URL 列表，挂在
    **本轮 user 消息**上（新表 thread_images，`_init_db` 自动建表，无需手工迁移生产库）。
    R34：同一事务里顺带做规则记忆提取（`summarize` 由调用方按轮次类型决定）。
    R43：assistant 消息的 charts/citations/web_images 写入 `meta_json`——此前只存在
    前端内存，切会话后图表与引用卡会消失。"""
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    image_ids: list[str] = []
    with _THREAD_LOCK:
        _raw_prev = _THREADS.get(tid)
        _was_warm = _raw_prev is not None and bool(_raw_prev.get("updated_at"))
        _prev_ts = str(_raw_prev.get("updated_at") or "") if _raw_prev else ""
        _prev_mem = _raw_prev or {"history": [], "slots": {}, "total_msgs": 0}
        new_hist = (list(_prev_mem.get("history") or []) + [
            {"role": "user", "content": question},
            {"role": "assistant", "content": answer},
        ])[-_HISTORY_CAP:]
        new_total = int(_prev_mem.get("total_msgs") or len(_prev_mem.get("history") or [])) + 2
        if slots:
            new_slots = {k: v for k, v in slots.items()
                         if k in _SLOT_KEYS or k in ("subject_search", "faceted_ctx")}
        else:
            new_slots = dict(_prev_mem.get("slots") or {})
        slots_json = json.dumps(new_slots, ensure_ascii=False)
    is_guest = str(owner or "").startswith("g:")
    safe_images = [] if is_guest else (images or [])
    safe_meta = _clamp_guest_meta(meta) if is_guest else meta
    title = _thread_title(question, slots)
    summary = None
    committed = False
    for _attempt in (0, 1):
        try:
            with _db() as con:
                # MEMORY-20261117-01：槽位新鲜度只由数据轮刷新；闲聊轮保留旧时间戳，
                # 避免「很久以前问过 A，之后一直闲聊」让 A 永远是 freshest。
                fresh = (now if (slots_fresh if slots_fresh is not None
                                 else summarize) else None)
                # MEMORY-20261117-03：thread 级摘要单源；数据轮更新，闲聊轮保留旧值。
                row = con.execute("SELECT summary FROM threads WHERE thread_id=?",
                                  (tid,)).fetchone()
                prev_summary = (row[0] or "") if row else ""
                data_turn = bool(slots_fresh if slots_fresh is not None
                                 else summarize)
                summary = (_thread_summary_text(title, slots, answer, summarize,
                                                rows, prev_summary)
                           if data_turn else prev_summary)
                con.execute(
                    "INSERT INTO threads(thread_id,title,updated_at,slots_json,owner,"
                    "slots_updated_at,summary) VALUES(?,?,?,?,?,?,?)"
                    " ON CONFLICT(thread_id) DO UPDATE SET"
                    " updated_at=excluded.updated_at,"
                    " slots_json=CASE WHEN ? THEN excluded.slots_json ELSE threads.slots_json END,"
                    " slots_updated_at=COALESCE(excluded.slots_updated_at,"
                    " threads.slots_updated_at), summary=excluded.summary",
                    (tid, title, now, slots_json, owner, fresh, summary, 1 if slots else 0))
                if user_msg_id is not None:
                    image_ids = list(existing_image_ids or [])
                else:
                    cur = con.execute(
                        "INSERT INTO thread_messages(thread_id,role,content)"
                        " VALUES(?,?,?)",
                        (tid, "user", question))
                    image_ids = _save_images(con, tid, int(cur.lastrowid),
                                             safe_images, now)
                con.execute(
                    "INSERT INTO thread_messages(thread_id,role,content,meta_json)"
                    " VALUES(?,?,?,?)",
                    (tid, "assistant", answer,
                     json.dumps(safe_meta, ensure_ascii=False) if safe_meta else None))
                if is_guest:
                    excess = [r[0] for r in con.execute(
                        "SELECT thread_id FROM threads WHERE owner=?"
                        " ORDER BY updated_at DESC LIMIT 20 OFFSET ?",
                        (owner, _GUEST_THREAD_CAP)).fetchall()]
                    if excess:
                        _cascade_delete_threads(con, excess)
            if is_guest:
                _schedule_guest_global_prune()
            committed = True
            break
        except sqlite3.Error as e:
            image_ids = []
            if _attempt == 0 and "locked" in str(e).lower():
                time.sleep(0.25)
                continue
            summary = None
            _log.warning("thread_save 落库失败降级（答案已发出，仅丢本轮历史）：%s",
                         e)
            break
    if committed:
        with _THREAD_LOCK:
            _cur = _THREADS.get(tid)
            if _was_warm and _cur is not None and str(_cur.get("updated_at") or "") == _prev_ts:
                _THREADS[tid] = {
                    "history": new_hist,
                    "total_msgs": new_total,
                    "slots": new_slots,
                    "summary": summary if summary is not None else str(_cur.get("summary") or ""),
                    "updated_at": now,
                }
                if len(_THREADS) > _THREAD_CAP:  # 内存热缓存 FIFO 淘汰（DB 为准）
                    for old in list(_THREADS)[:len(_THREADS) - _THREAD_CAP]:
                        _THREADS.pop(old, None)
            else:
                # R2-BUG-01：冷缓存或并发写已推进 updated_at → 失效热缓存强制下次从 DB 重载一致窗口
                _THREADS.pop(tid, None)
    return image_ids


def _save_images(con: sqlite3.Connection, tid: str, msg_id: int,
                 images: list, now: str) -> list[str]:
    """把 data URL 落进 thread_images，返回图片 id 列表（供前端回图）。"""
    ids: list[str] = []
    for url in list(images)[:attachments.MAX_PER_MSG]:
        try:
            mime, b64 = attachments.split_data_url(url)
        except attachments.AttachmentError:
            continue
        aid = uuid.uuid4().hex
        con.execute("INSERT INTO thread_images(id,thread_id,msg_id,mime,b64,created_at)"
                    " VALUES(?,?,?,?,?,?)", (aid, tid, msg_id, mime, b64, now))
        ids.append(aid)
    return ids


def create_app() -> FastAPI:
    _init_db()
    # P0 Ops Inbox：writer 自带 schema（fail-open），不依赖 admin 进程先启动。
    ops_events.init_ops_db()
    limits.reset_state()          # 每个 app 实例独立计数（测试多实例不串扰）

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        try:
            yield
        finally:
            try:
                join_s = float(os.environ.get("KAUYAN_SHUTDOWN_JOIN_S", "15.0") or "15.0")
            except ValueError:
                join_s = 15.0
            try:
                still_alive = await run_in_threadpool(_join_bg_threads, join_s)
                if still_alive:
                    _log.warning("shutdown: %d bg ask/cont threads still alive after %.1fs", still_alive, join_s)
            except Exception:
                _log.warning("shutdown: bg thread join failed", exc_info=True)
            try:
                from . import audit_pool as _ap
                await run_in_threadpool(_ap.drain, 10.0)
            except Exception:
                _log.warning("shutdown: audit_pool drain failed", exc_info=True)
            try:
                await run_in_threadpool(ephemeral_state.flush_metrics_buffer, _ephemeral_target())
            except Exception:
                _log.warning("shutdown: metrics flush failed", exc_info=True)
            try:
                await run_in_threadpool(ephemeral_state.close_thread_conns)
            except Exception:
                pass

    app = FastAPI(title="kaoyan-agent", version="1.0.0",
                  docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=_lifespan)
    graph = build_graph()

    # A3（CEP-20261122-01）：背压闸门簇出闭包 → ask_service.AskGate（语义逐字
    # 保留：并发上限/有界排队/排队总超时/断开 408）；app 级状态可独立构造测试。
    gate = AskGate(_ephemeral_target)

    # OPT-20261120 D4/P2-7：冷启动预热（异常吞掉不影响装配）——
    # jieba 词典首载 0.73s + FTS 伴随库构建/校验 ~0.3-14s，不挡在首请求里。
    def _warmup():
        try:
            from .tools.fts import keywords_from_query, ensure_fts_companion
            cat = _catalog_target()
            keywords_from_query("预热", "", None)
            ensure_fts_companion(cat)
            if not os.environ.get("PYTEST_CURRENT_TEST"):
                from .tools.db import _plan_subject_lookup, _school_stats
                from .tools.db_conn import _connect_ro, _close_ro
                _c_ro = _connect_ro(cat)
                try:
                    _has_mvp = bool(_c_ro.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mv_score_panel'"
                    ).fetchone())
                finally:
                    _close_ro(_c_ro, cat)
                if not _has_mvp:
                    from .tools.panel_index import ensure_panel_companion
                    ensure_panel_companion(cat)
                _plan_subject_lookup(cat)
                _school_stats(cat)
        except Exception as e:   # R2 P2-1：启动期预热失败留日志（磁盘满/权限可查）
            logging.getLogger("kaoyan.warmup").warning("warmup failed: %r", e)

    # P1 修复：换 core 库后伴随库会整库重建（实测 12–14s），后台预热会让首个
    # fts 请求在 _BUILD_LOCK 上阻塞同等时长。KAUYAN_WARMUP_SYNC=1 把这段成本
    # 压到启动期（systemd 启动超时 90s）；仓库 deploy/ 未落该变量，生产需在
    # /opt/kaoyan/kaoyan.env 显式设置（未验证）；测试默认仍走后台线程。
    if os.environ.get("KAUYAN_WARMUP_SYNC") == "1":
        _warmup()
    else:
        threading.Thread(target=_warmup, name="fts-warmup", daemon=True).start()

    # 入口护栏：按 IP 限流（slowapi，内存存储；多 worker 不共享——单 worker 部署）。
    # R45：分级限流接管 /api/ask 的账号维度，这里放宽为粗粒度安全网。
    limiter = Limiter(key_func=_client_ip,
                      default_limits=[os.environ.get("KAUYAN_RATE_LIMIT",
                                                     "300/minute")])
    if ephemeral_state.cross_worker_enabled():
        from limits.strategies import STRATEGIES as _LIM_STRAT
        _eph_store = ephemeral_state.SqliteLimiterStorage(_ephemeral_target)
        limiter._storage = _eph_store
        limiter._limiter = _LIM_STRAT[
            limiter._strategy or "fixed-window"](_eph_store)
    app.state.limiter = limiter

    @app.exception_handler(RateLimitExceeded)
    async def _rate_limited(request: Request, exc: RateLimitExceeded):
        if request.url.path == "/api/ask":
            try:  # Phase B 审核修订 C1：limited 列接线（fail-open）
                ops_metrics.bump_ask_daily(_runtime_target(), "ok", 0.0,
                                           limited=True)
            except Exception:
                _log.warning("bump_ask_daily(limited) failed", exc_info=True)
        return JSONResponse(status_code=429, content={
            "detail": "请求太频繁，请稍后再试"},
            headers={"Retry-After": "60"})

    class _OpsErrorMiddleware:
        """纯 ASGI 中间件（替换 BaseHTTPMiddleware）：捕获 5xx/未处理异常到独立 ops.db。

        消除每请求 AnyIO task group 与流式包装开销；语义与原 _ops_error_mw 完全一致。"""

        def __init__(self, asgi_app):
            self.app = asgi_app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return
            status = None
            error_class = None

            async def _send_wrap(message):
                nonlocal status
                if message["type"] == "http.response.start":
                    status = int(message["status"])
                await send(message)

            try:
                await self.app(scope, receive, _send_wrap)
            except Exception as exc:                  # 交给既有异常处理器，不吞码
                status = 500
                error_class = type(exc).__name__
                raise
            finally:
                if status is not None and status >= 500:
                    try:
                        req = Request(scope, receive)
                        await run_in_threadpool(
                            ops_events.record_event,
                            ops_events.ops_db_path(), "api_error", "http_5xx",
                            request_id=_request_id(req),
                            route=scope.get("path", ""), status_code=status,
                            error_class=error_class or "http_5xx",
                            payload={"method": scope.get("method", "")})
                    except Exception:
                        _log.warning("ops error event skipped", exc_info=True)

    app.add_middleware(_OpsErrorMiddleware)

    def _check_q(q: str):
        if not q or not q.strip().strip("\u200b\u200c\u200d\ufeff"):
            raise HTTPException(status_code=400, detail="问题不能为空")
        if len(q) > _MAX_Q:
            raise HTTPException(status_code=400,
                                detail=f"问题过长（上限 {_MAX_Q} 字）")

    # OPT-20261123-01D：认证/邮箱 13 路由拆到 routers/auth.py（补丁面经 _api()）
    register_auth_routes(app, limiter)


    # R51：只读查询路由拆到 routers/read.py（healthz/query/schools/search）
    # 读写限流面分离（opt-in KAUYAN_READ_LIMITER_MEM=1）：高并发公开只读路由改走
    # 进程内 MemoryStorage，消除 cache hit 仍触发 ephemeral.db 写事务的争用；
    # 鉴权/问答/写路径继续复用全局 SqliteLimiterStorage（精确跨 worker 限额）。
    read_limiter = limiter
    if (
        ephemeral_state.cross_worker_enabled()
        and os.environ.get("KAUYAN_READ_LIMITER_MEM", "0").strip().lower() in ("1", "true", "yes", "on")
    ):
        read_limiter = Limiter(
            key_func=_client_ip,
            default_limits=[os.environ.get("KAUYAN_READ_GLOBAL_LIMIT", "1200/minute")],
        )
    app.state.read_limiter = read_limiter
    register_read_routes(app, read_limiter)
    register_threads_routes(app, limiter)  # A4：threads 按域路由

    class _GuestGateMiddleware:
        """纯 ASGI 游客/鉴权门禁中间件（替换 BaseHTTPMiddleware，零额外 task group 开销）。"""

        def __init__(self, asgi_app):
            self.app = asgi_app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                await self.app(scope, receive, send)
                return
            path = scope.get("path", "")
            if not path.startswith("/api/"):
                await self.app(scope, receive, send)
                return

            method = scope.get("method", "")
            # Allow direct loopback scrapers (no forwarding headers!) to read /api/metrics.
            if path == "/api/metrics" and method == "GET":
                hdrs = {k.lower(): v for k, v in (scope.get("headers") or [])}
                peer = (scope.get("client") or ("", 0))[0]
                if (
                    peer in ("127.0.0.1", "::1", "testclient")
                    and b"x-forwarded-for" not in hdrs
                    and b"cf-connecting-ip" not in hdrs
                ):
                    await self.app(scope, receive, send)
                    return
            if not auth.allow_guest():
                if (
                    not path.startswith("/api/auth/")
                    and not path.startswith("/api/account/")
                    and path not in ("/api/healthz", "/api/readyz", "/api/version", "/api/login",
                                     "/api/limits/me")
                    and not (method == "GET" and path.startswith("/api/share/"))
                ):
                    request = Request(scope, receive)
                    try:
                        owner = await run_in_threadpool(_owner, request)
                    except HTTPException as exc:
                        resp = JSONResponse({"detail": exc.detail},
                                            status_code=exc.status_code)
                        await resp(scope, receive, send)
                        return
                    if not owner.startswith("u:"):
                        resp = JSONResponse(
                            {"detail": "当前已关闭游客访问，请使用邮箱登录或注册后继续"},
                            status_code=401,
                        )
                        await resp(scope, receive, send)
                        return
                await self.app(scope, receive, send)
                return

            if guest_session.enabled() and not guest_session.is_public_auth_path(path) and not (
                    method == "POST" and path == "/api/feed"):
                request = Request(scope, receive)
                try:
                    owner = await run_in_threadpool(_owner, request)
                except _GuestExpiredError as exc:
                    resp = JSONResponse({"detail": exc.detail,
                                         "code": "guest_session_required"},
                                        status_code=exc.status_code)
                    await resp(scope, receive, send)
                    return
                except HTTPException as exc:
                    resp = JSONResponse({"detail": exc.detail},
                                        status_code=exc.status_code)
                    await resp(scope, receive, send)
                    return
                if not owner.startswith("u:"):
                    if guest_session.is_ask_path(path):
                        if not owner.startswith("g:"):
                            resp = JSONResponse(
                                {"detail": "请先完成人机验证后开始游客问答",
                                 "code": "guest_session_required"},
                                status_code=401,
                            )
                            await resp(scope, receive, send)
                            return
                    elif guest_session.is_signed_guest_allowed(method, path):
                        if not owner.startswith("g:"):
                            resp = JSONResponse(
                                {"detail": "请先完成人机验证后使用订阅与动态功能",
                                 "code": "guest_session_required"},
                                status_code=401,
                            )
                            await resp(scope, receive, send)
                            return
                    elif guest_session.persist_enabled() and guest_session.is_persist_path(method, path):
                        if not owner.startswith("g:"):
                            resp = JSONResponse(
                                {"detail": "请先完成人机验证后查看或保存游客会话",
                                 "code": "guest_session_required"},
                                status_code=401,
                            )
                            await resp(scope, receive, send)
                            return
                    elif (
                        os.environ.get("KAUYAN_PROTECT_DATA") == "1"
                        and guest_session.is_protected_data_path(method, path)
                        and not owner.startswith("g:")
                    ):
                        resp = JSONResponse(
                            {"detail": "请先完成人机验证或登录后查看完整数据",
                             "code": "guest_session_required"},
                            status_code=401,
                        )
                        await resp(scope, receive, send)
                        return
                    elif not guest_session.is_read_allowed(method, path):
                        resp = JSONResponse(
                            {"detail": "该功能需要登录后使用，请注册或登录",
                             "code": "login_required"},
                            status_code=403,
                        )
                        await resp(scope, receive, send)
                        return
            await self.app(scope, receive, send)

    app.add_middleware(_GuestGateMiddleware)

    rt = AppRuntime(app=app, gate=gate, limiter=limiter, graph=graph, check_q=_check_q)
    register_ask_routes(rt)
    register_social_routes(app, limiter, gate)

    if os.environ.get("KY_PREWARM_RANKINGS") == "1" and not os.environ.get("PYTEST_CURRENT_TEST"):
        from .forecast.query import prewarm_rankings_async
        prewarm_rankings_async()

    return app



# LOCAL-DEPLOY-01：可选前端静态挂载（env 门控，生产 nginx 不受影响）
from pathlib import Path as _Path
from starlette.staticfiles import StaticFiles as _StaticFiles

_FRONTEND_DIR = os.environ.get("KAUYAN_FRONTEND_DIR")
app = create_app()
if _FRONTEND_DIR and _Path(_FRONTEND_DIR).is_dir():
    app.mount("/", _StaticFiles(directory=_FRONTEND_DIR, html=True),
              name="frontend")
