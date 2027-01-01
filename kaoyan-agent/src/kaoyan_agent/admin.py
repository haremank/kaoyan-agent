# -*- coding: utf-8 -*-
"""R42：管理控制台（独立后台服务）。

与主站的关系：
- **独立端口/独立进程**：`uvicorn kaoyan_agent.admin:app`，只监听 Tailscale
  IP 或 127.0.0.1；主站 `api.py` 不注册任何管理路由，公网入口看不到后台。
- **专属账号**：`KAUYAN_ADMIN_USER`（默认 admin）+ `KAUYAN_ADMIN_PASS`；
  未配置口令 = 管理台关闭（503），不是空口令可进。
- **权限**：登录签发 `role=admin` 的 HMAC token（8h）；管理 API 只认该 token，
  普通用户 token（`u:<name>`）无效。
- **读写分离**：统计聚合走 `mode=ro` 连接；用户/邀请码/设置/Ops Inbox 等写路由走
  受控写连接并记录审计（见 routers/admin_ops.py 与各写端点）。
- **网络边界**：请求来源必须是本机或 Tailscale CGNAT 段（100.64.0.0/10 /
  fd7a:115c:a1e0::/48），可用 `KAUYAN_ADMIN_ALLOW_CIDRS` 覆盖；不信任
  X-Forwarded-For（后台不挂反代）。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import importlib.util
import ipaddress
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import (FileResponse, JSONResponse, RedirectResponse,
                               Response)
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from starlette.staticfiles import StaticFiles

from . import apipool
from . import auth
from . import limits
from . import ops_metrics
from . import ops_events
from .config import resolve_runtime_db
from .routers.admin_ops import register_admin_ops_routes
from .routers.admin_w5 import register_admin_hub_routes, register_admin_w5_routes

_ADMIN_ROLE = "admin"
_TZ = timezone(timedelta(hours=8))          # 面向国内用户，统计日按 UTC+8 切
_ROOT = Path(__file__).resolve().parents[2]
_DIST = _ROOT / "frontend" / "dist"
_log = logging.getLogger(__name__)
_DEFAULT_CIDRS = "127.0.0.1/32,::1/128,100.64.0.0/10,fd7a:115c:a1e0::/48"


# ---------- token：口令派生密钥，改口令即全部失效 ----------

def _admin_configured() -> bool:
    return bool((os.environ.get("KAUYAN_ADMIN_PASS") or "").strip())


def _admin_secret() -> bytes:
    dedicated = (os.environ.get("KAUYAN_ADMIN_SECRET") or "").strip()
    passwd = (os.environ.get("KAUYAN_ADMIN_PASS") or "").strip()
    if dedicated:
        return hashlib.sha256(("kaoyan-admin-token-v2|" + dedicated).encode("utf-8")).digest()
    if not passwd:
        # Never derive a token key from a public constant: an unconfigured
        # admin service must fail closed, not accept self-signed tokens.
        raise RuntimeError("admin password not configured")
    return hashlib.sha256(("kaoyan-admin-token-v1|" + passwd).encode("utf-8")).digest()


def _issue_token(user: str, ttl: int = 8 * 3600) -> str:
    raw = f"{user}|{int(time.time()) + ttl}"
    sig = hmac.new(_admin_secret(), raw.encode(),
                   hashlib.sha256).hexdigest()[:32]
    body = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    return f"a:{body}.{sig}"


def _verify_token(tok: str) -> str | None:
    if not _admin_configured():
        return None
    if not (tok or "").startswith("a:"):
        return None
    body, _, sig = tok[2:].partition(".")
    if not re.fullmatch(r"[0-9a-f]{32}", sig or ""):
        return None
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
    except Exception:
        return None
    expected = hmac.new(_admin_secret(), raw.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected.encode("utf-8"), sig.encode("utf-8")):
        return None
    user, _, exp = raw.rpartition("|")
    try:
        if int(exp) < int(time.time()):
            return None
    except ValueError:
        return None
    return user or None


# ---------- 只读聚合 ----------

def _ro(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True,
                          timeout=5)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA mmap_size=0")
        con.execute("PRAGMA cache_size=-1000")
    except sqlite3.Error:
        pass
    return con


def _rw(db_path: Path) -> sqlite3.Connection:
    """管理写操作：与主站对齐 WAL + busy_timeout + synchronous=NORMAL + 安全 autocheckpoint。"""
    con = sqlite3.connect(str(db_path), timeout=10)
    con.execute("PRAGMA busy_timeout=5000")
    try:
        jm = con.execute("PRAGMA journal_mode").fetchone()[0]
        con.execute("PRAGMA synchronous=NORMAL" if str(jm).lower() == "wal"
                    else "PRAGMA synchronous=FULL")
        con.execute("PRAGMA wal_autocheckpoint=2000")
    except sqlite3.Error:
        pass
    con.row_factory = sqlite3.Row
    return con


def _invite_secret() -> bytes:
    # 必须与主站 _secret() 同源（KAUYAN_SECRET），否则跨进程无法兑换
    raw = (os.environ.get("KAUYAN_SECRET") or "").strip()
    if not raw:
        raise HTTPException(status_code=503,
                            detail="未配置 KAUYAN_SECRET，无法生成邀请码")
    return raw.encode()


def _mask_owner(owner: str | None) -> dict:
    """登录名原样（管理员需要识别账号）、匿名只留后 4 位、IP 不显示地址。"""
    o = (owner or "").strip()
    if o.startswith("u:"):
        return {"kind": "登录用户", "label": o[2:][:32]}
    if o.startswith("d:"):
        return {"kind": "匿名设备", "label": "…" + o[-4:]}
    if o.startswith("ip:"):
        return {"kind": "IP 访客", "label": ""}
    return {"kind": "未知", "label": ""}


def _user_breakdown(con: sqlite3.Connection) -> dict:
    owners = [r[0] for r in con.execute("select distinct owner from threads")]
    out = {"total": 0, "logged_in": 0, "anonymous": 0, "ip": 0, "other": 0}
    for o in owners:
        o = (o or "").strip()
        key = ("other" if not o else
               "logged_in" if o.startswith("u:") else
               "anonymous" if o.startswith("d:") else
               "ip" if o.startswith("ip:") else "other")
        out[key] += 1
        out["total"] += 1
    return out


def _trend(con: sqlite3.Connection, days: int) -> list[dict]:
    days = max(1, min(days, 90))
    rows = con.execute(
        "select substr(datetime(updated_at, '+8 hours'), 1, 10) d,"
        "       count(*) n from threads"
        " where datetime(updated_at, '+8 hours')"
        "       >= datetime('now', '+8 hours', ?)"
        " group by d", (f"-{days - 1} days",)).fetchall()
    got = {r["d"]: int(r["n"]) for r in rows if r["d"]}
    today = datetime.now(_TZ).date()
    return [{"date": (today - timedelta(days=i)).isoformat(),
             "threads": got.get((today - timedelta(days=i)).isoformat(), 0)}
            for i in range(days - 1, -1, -1)]


def _schools(con: sqlite3.Connection, top: int = 10) -> list[dict]:
    """Top 学校会话数：审核 F13——优先 SQL json_extract 聚合，旧 SQLite/脏 JSON 回退逐行解析。"""
    try:
        rows = con.execute(
            "select json_extract(slots_json, '$.school') as school, count(*) as n"
            " from threads"
            " where json_extract(slots_json, '$.school') is not null"
            " and json_extract(slots_json, '$.school') != ''"
            " group by 1 order by n desc limit ?", (int(top),)).fetchall()
        return [{"school": str(r["school"]), "threads": int(r["n"])} for r in rows]
    except (sqlite3.OperationalError, ValueError, TypeError):
        cnt: Counter[str] = Counter()
        for r in con.execute("select slots_json from threads"):
            try:
                school = (json.loads(r["slots_json"] or "{}") or {}).get("school")
            except (ValueError, TypeError, AttributeError):
                continue
            if school:
                cnt[str(school)] += 1
        return [{"school": s, "threads": n} for s, n in cnt.most_common(top)]


def _stats(db_path: Path, days: int) -> dict:
    con = _ro(db_path)
    try:
        users = _user_breakdown(con)
        total = con.execute("select count(*) from threads").fetchone()[0]
        roles = {r["role"]: int(r["n"]) for r in con.execute(
            "select role, count(*) n from thread_messages group by role")}
        fb = con.execute("select rating, comment from feedback").fetchall()
        up = sum(1 for r in fb if r["rating"] == 1)
        down = sum(1 for r in fb if r["rating"] == -1)
        shares = con.execute("select count(*) from shares").fetchone()[0]
        try:
            acc = {r[0]: int(r[1]) for r in con.execute(
                "select status, count(*) from users group by status")}
        except sqlite3.OperationalError:      # 旧库尚未建 users 表
            acc = {}
        trend = _trend(con, days)
        last7 = con.execute(
            "select count(*) from threads where datetime(updated_at, '+8 hours')"
            " >= datetime('now', '+8 hours', '-6 days')").fetchone()[0]
        last30 = con.execute(
            "select count(*) from threads where datetime(updated_at, '+8 hours')"
            " >= datetime('now', '+8 hours', '-29 days')").fetchone()[0]
        return {
            "generated_at": datetime.now(_TZ).isoformat(timespec="seconds"),
            "users": users,
            "threads": {"total": int(total),
                        "today": trend[-1]["threads"] if trend else 0,
                        "last7": int(last7), "last30": int(last30)},
            "messages": {"total": sum(roles.values()),
                         "user": roles.get("user", 0),
                         "assistant": roles.get("assistant", 0)},
            "feedback": {"total": len(fb), "up": up, "down": down,
                         "positive_rate": (round(up / len(fb), 3)
                                           if fb else None),
                         "comments": sum(1 for r in fb
                                         if (r["comment"] or "").strip())},
            "shares": {"total": int(shares)},
            "accounts": {"total": sum(acc.values()),
                         "active": acc.get("active", 0),
                         "disabled": acc.get("disabled", 0)},
            "trend": trend,
            "schools": _schools(con),
        }
    finally:
        con.close()


def _threads(db_path: Path, limit: int, offset: int) -> dict:
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    con = _ro(db_path)
    try:
        total = con.execute("select count(*) from threads").fetchone()[0]
        # 先取 30 行，再按这批 thread_id 批量取消息数/首问——不能用相关子查询：
        # 实测 SQLite 会在 ORDER BY 排序阶段对全部 4452 个会话各跑一遍（13–18s）。
        rows = con.execute(
            "select thread_id, title, updated_at, owner, slots_json"
            "  from threads order by updated_at desc limit ? offset ?",
            (limit, offset)).fetchall()
        ids = [r["thread_id"] for r in rows]
        counts: dict[str, int] = {}
        first: dict[str, str] = {}
        if ids:
            ph = ",".join("?" * len(ids))
            counts = {r[0]: int(r[1]) for r in con.execute(
                f"select thread_id, count(*) from thread_messages"
                f" where thread_id in ({ph}) group by thread_id", ids)}
            for r in con.execute(
                    f"select thread_id, content from thread_messages"
                    f" where thread_id in ({ph}) and role = 'user'"
                    f" order by id", ids):
                first.setdefault(r[0], r[1])
    finally:
        con.close()
    items = []
    for r in rows:
        slots = {}
        try:
            slots = json.loads(r["slots_json"] or "{}") or {}
        except (ValueError, TypeError):
            pass
        items.append({
            "thread_id": r["thread_id"],
            "title": (r["title"] or "")[:60],
            "question": (first.get(r["thread_id"]) or "")[:120],
            "updated_at": r["updated_at"],
            "owner": _mask_owner(r["owner"]),
            "messages": counts.get(r["thread_id"], 0),
            "school": slots.get("school"),
            "major_code": slots.get("major_code"),
            "year": slots.get("year"),
        })
    return {"total": int(total), "limit": limit, "offset": offset,
            "items": items}


def _safe_http_url(url: str) -> str:
    """审核 F05：外链仅允许 http(s)，拒绝 javascript:/data: 等协议。"""
    s = (url or "").strip()
    return s if s.lower().startswith(("http://", "https://")) else ""


# ---------- 鉴权与网络边界 ----------

def _mask_owner_brief(owner: str) -> str:
    """CEP-20261121-01：用量报表的 owner 掩码（报表不放全名）。

    注意与上方既有 `_mask_owner`(-> dict) 是两回事——threads 列表用的是它，
    这里只服务 /api/admin/usage 的 Top 榜。"""
    o = (owner or "").strip()
    if ":" in o:
        pre, rest = o.split(":", 1)
        return f"{pre}:{rest[:2]}***" if rest else f"{pre}:***"
    return (o[:2] + "***") if len(o) > 2 else o


def _require_admin(request: Request) -> str:
    if not _admin_configured():
        raise HTTPException(status_code=503,
                            detail="管理台未启用（未配置管理口令）")
    tok = (request.headers.get("x-admin-token") or "").strip()
    if not tok:
        auth = (request.headers.get("authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
    user = _verify_token(tok) if tok else None
    if not user:
        raise HTTPException(status_code=401,
                            detail="管理登录已失效，请重新登录")
    return user


def _allowed_networks() -> list:
    raw = os.environ.get("KAUYAN_ADMIN_ALLOW_CIDRS") or _DEFAULT_CIDRS
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return out


def _client_allowed(host: str) -> bool:
    if host == "testclient":                  # Starlette TestClient（无真实网络）
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in net for net in _allowed_networks())


def create_admin_app(db_path: Path | None = None) -> FastAPI:
    db = resolve_runtime_db(Path(db_path) if db_path else None)
    # 管理台可能先于主站启动；走版本化迁移确保表/种子存在（幂等）。
    try:
        from . import schema
        con = _rw(db)
        try:
            schema.migrate_runtime_db(con, db, init_auth_fn=auth.init_db)
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise RuntimeError(f"admin runtime migration failed: {exc}") from exc
    # P0 Ops Inbox：独立 ops.db 幂等建表；fail-open，不阻塞管理台启动。
    ops_events.init_ops_db()

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        task = None
        if os.environ.get("KAUYAN_MONITOR_ENABLED", "0") == "1":
            from . import crawl_monitor

            async def _monitor_loop():
                from starlette.concurrency import run_in_threadpool
                use_rs = os.environ.get("KAUYAN_MONITOR_ENGINE", "httpx").strip().lower() == "crawl_rs"
                while True:
                    await asyncio.sleep(60)
                    try:
                        cdb = crawl_monitor.resolve_crawl_db()
                        if use_rs and crawl_monitor._resolve_crawl_rs_bin() is not None:
                            await run_in_threadpool(
                                crawl_monitor.run_crawl_rs_single_cycle,
                                cdb, runtime_db=db, limit=120,
                            )
                        else:
                            await crawl_monitor.run_due_probes_async(
                                cdb, limit=15, runtime_db=db, concurrency=5,
                            )
                    except asyncio.CancelledError:
                        raise
                    except Exception as _exc:
                        _log.warning("monitor loop cycle failed: %r", _exc)

            task = asyncio.create_task(_monitor_loop())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(title="kaoyan-admin", version="1.0.0",
                  docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=_lifespan)
    def _key(request: Request) -> str:
        return request.client.host if request.client else "?"

    limiter = Limiter(key_func=_key,
                      default_limits=[os.environ.get("KAUYAN_ADMIN_RATE_LIMIT",
                                                     "60/minute")])
    app.state.limiter = limiter

    @app.exception_handler(RateLimitExceeded)
    async def _rate_limited(request: Request, exc: RateLimitExceeded):
        return JSONResponse(status_code=429,
                            content={"detail": "请求太频繁，请稍后再试"})

    @app.middleware("http")
    async def _guard(request: Request, call_next):
        host = request.client.host if request.client else ""
        if not _client_allowed(host):
            return JSONResponse(status_code=403,
                                content={"detail": "管理台仅限本机或 Tailscale 访问"})
        resp = await call_next(request)
        # 后台不缓存、不嵌 iframe、不嗅探、显式 CSP
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob: https:; object-src 'none'; "
            "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
        )
        return resp

    @app.post("/api/admin/login")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_LOGIN_LIMIT", "5/minute"))
    def login(request: Request, username: str = Form(default=""),
              password: str = Form(default="")):
        want_user = (os.environ.get("KAUYAN_ADMIN_USER") or "admin").strip()
        want_pass = (os.environ.get("KAUYAN_ADMIN_PASS") or "").strip()
        if not want_pass:
            raise HTTPException(status_code=503,
                                detail="管理台未启用（未配置管理口令）")
        user_ok = hmac.compare_digest(username.strip().encode("utf-8"), want_user.encode("utf-8"))
        pass_ok = hmac.compare_digest((password or "").encode("utf-8"), want_pass.encode("utf-8"))
        if not (user_ok and pass_ok):
            raise HTTPException(status_code=401, detail="账号或口令错误")
        ttl = 8 * 3600
        return {"token": _issue_token(want_user, ttl=ttl), "user": want_user,
                "role": _ADMIN_ROLE, "expires_in": ttl}

    @app.get("/api/admin/whoami")
    def whoami(request: Request):
        return {"user": _require_admin(request), "role": _ADMIN_ROLE}

    @app.get("/api/admin/stats")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def stats(request: Request, days: int = 14):
        _require_admin(request)
        return _stats(db, days)

    @app.get("/api/admin/usage")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def usage_report(request: Request, days: int = 14):
        """CEP-20261121-01：按日 LLM token/提问量聚合 + 最新日 owner Top（掩码）。"""
        _require_admin(request)
        days = max(1, min(int(days or 14), 90))
        p = Path(db)
        if not p.is_file():
            return {"days": days, "items": [], "top": []}
        con = _ro(p)
        try:
            cols = {r[1] for r in con.execute("pragma table_info(usage_daily)")}
            if "prompt_tokens" not in cols:
                return {"days": days, "items": [], "top": []}   # 旧库未迁移
            items = [dict(r) for r in con.execute(
                "select day, sum(asks) asks, sum(prompt_tokens) prompt_tokens,"
                " sum(completion_tokens) completion_tokens, count(*) owners"
                "  from usage_daily group by day order by day desc limit ?",
                (days,))]
            top = []
            if items:
                latest = items[0]["day"]
                top = [{"owner": _mask_owner_brief(r["owner"]),
                        "asks": int(r["asks"]),
                        "prompt_tokens": int(r["prompt_tokens"] or 0),
                        "completion_tokens": int(r["completion_tokens"] or 0)}
                       for r in con.execute(
                           "select owner, asks, prompt_tokens,"
                           " completion_tokens from usage_daily"
                           " where day = ?"
                           " order by (prompt_tokens + completion_tokens) desc"
                           " limit 20", (latest,))]
        finally:
            con.close()
        return {"days": days, "items": items, "top": top}

    @app.get("/api/admin/threads")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def threads(request: Request, limit: int = 30, offset: int = 0):
        _require_admin(request)
        return _threads(db, limit, offset)

    # ---------- R43：用户 / 邀请码管理（写操作） ----------

    @app.get("/api/admin/users")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def users(request: Request, q: str = "", limit: int = 50, offset: int = 0):
        _require_admin(request)
        con = _ro(db)
        try:
            out = auth.list_users(con, q=q, limit=limit, offset=offset)
            names = [x["username"] for x in out["items"]]
            lm = limits.user_limits_map(con, names)
            today = limits.day_key()
            for x in out["items"]:
                x["tier"] = (x["role"] if x["role"] in limits.TIERS
                             else "user")
                x["limits"] = lm.get(x["username"].lower(),
                                     {"ask_per_min": None,
                                      "ask_per_day": None})
                try:
                    row = con.execute(
                        "select asks from usage_daily where owner = ?"
                        " and day = ?", (f"u:{x['username']}", today)
                    ).fetchone()
                    x["asks_today"] = int(row[0]) if row else 0
                except sqlite3.OperationalError:
                    x["asks_today"] = 0
            return out
        finally:
            con.close()

    @app.patch("/api/admin/users/{username}")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def user_update(request: Request, username: str,
                    status: str = Form(default=""),
                    role: str = Form(default="")):
        actor = _require_admin(request)
        con = _rw(db)
        try:
            if status:
                auth.set_status(con, username, status, actor)
            if role:
                auth.set_role(con, username, role, actor)
            if not status and not role:
                raise HTTPException(status_code=400,
                                    detail="status/role 至少给一个")
            return {"ok": True}
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        finally:
            con.close()

    @app.post("/api/admin/users/{username}/reset-password")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def user_reset_password(request: Request, username: str):
        actor = _require_admin(request)
        con = _rw(db)
        try:
            temp = auth.reset_password(con, username, actor)
            return {"ok": True, "username": username, "password": temp}
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        finally:
            con.close()

    @app.post("/api/admin/users/{username}/password")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def user_set_password(request: Request, username: str,
                          password: str = Form(default="")):
        """管理员直接设置用户密码并吊销旧登录态。"""
        actor = _require_admin(request)
        con = _rw(db)
        try:
            info = auth.set_password(con, username, password, actor)
            return {"ok": True, **info, "reauth_required": True}
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        finally:
            con.close()

    @app.get("/api/admin/invites")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def invites(request: Request, limit: int = 100, offset: int = 0):
        _require_admin(request)
        con = _ro(db)
        try:
            return auth.list_invites(con, limit=limit, offset=offset)
        finally:
            con.close()

    @app.post("/api/admin/invites")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def invite_create(request: Request, note: str = Form(default=""),
                      max_uses: int = Form(default=1),
                      expires_days: int = Form(default=0)):
        actor = _require_admin(request)
        con = _rw(db)
        try:
            code, iid = auth.create_invite(
                con, secret=_invite_secret(), note=note, max_uses=max_uses,
                expires_days=expires_days, created_by=actor)
            return {"ok": True, "id": iid, "code": code}
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        finally:
            con.close()

    @app.patch("/api/admin/invites/{invite_id}")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def invite_revoke(request: Request, invite_id: int,
                      active: int = Form(default=0)):
        actor = _require_admin(request)
        con = _rw(db)
        try:
            if active != 0:
                raise HTTPException(status_code=400, detail="只支持撤销（active=0）")
            ok = auth.revoke_invite(con, invite_id, actor)
            if not ok:
                raise HTTPException(status_code=404, detail="邀请码不存在")
            return {"ok": True}
        finally:
            con.close()

    # ---------- W3：纠错工单队列 + 运营看板（PLAN-KAOYAN-W3TICKET-20261129-01） ----------

    def _open_feedback_count(con) -> int:
        try:
            return con.execute(
                "SELECT COUNT(*) FROM feedback WHERE status = 'open'"
            ).fetchone()[0]
        except sqlite3.OperationalError:
            return 0

    @app.get("/api/admin/feedback")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def feedback_list(request: Request, status: str = "", fb_type: str = "",
                      limit: int = 30, offset: int = 0):
        """纠错工单列表：status/fb_type 筛选 + 分页；owner 一律脱敏。"""
        _require_admin(request)
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        where, args = [], []
        if status:
            where.append("status = ?")
            args.append(status)
        if fb_type:
            where.append("fb_type = ?")
            args.append(fb_type)
        con = _ro(db)
        try:
            cond = (" WHERE " + " AND ".join(where)) if where else ""
            total = con.execute("SELECT COUNT(*) FROM feedback" + cond,
                                args).fetchone()[0]
            rows = con.execute(
                "SELECT id, ts, thread_id, rating, comment, question,"
                " answer_head, fb_type, school, major_code, year, msg_id,"
                " status, resolved_release, resolved_at, owner"
                " FROM feedback" + cond +
                " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                args + [limit, offset]).fetchall()
            items = []
            for r in rows:
                item = dict(r)
                item["owner"] = _mask_owner_brief(item.get("owner") or "")
                if item.get("answer_head"):
                    item["answer_head"] = item["answer_head"][:200]
                items.append(item)
            return {"total": total, "items": items,
                    "open_count": _open_feedback_count(con)}
        finally:
            con.close()

    @app.patch("/api/admin/feedback/{fid}")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def feedback_resolve(request: Request, fid: int,
                         status: str = Form(default=""),
                         resolved_release: str = Form(default="")):
        """工单状态流转（open|resolved|wontfix）；resolved_release 记录修复
        所在的 catalog release 名，与跨仓 SOP 的回填闭环对齐。写 admin_audit。"""
        actor = _require_admin(request)
        if status not in ("open", "resolved", "wontfix"):
            raise HTTPException(status_code=400,
                                detail="status 仅支持 open|resolved|wontfix")
        con = _rw(db)
        try:
            fb_row = con.execute(
                "SELECT school, major_code, year, fb_type FROM feedback WHERE id = ?",
                (fid,),
            ).fetchone()
            if not fb_row:
                raise HTTPException(status_code=404, detail="工单不存在")
            sets, args = ["status = ?"], [status]
            now_iso = datetime.now(_TZ).isoformat(timespec="seconds")
            if status in ("resolved", "wontfix"):
                sets.append("resolved_at = ?")
                args.append(now_iso)
                if resolved_release.strip():
                    sets.append("resolved_release = ?")
                    args.append(resolved_release.strip()[:40])
            else:  # 重开 open：清残留修复字段，防报表按 resolved_at 误计
                sets.append("resolved_at = NULL")
                sets.append("resolved_release = NULL")
            args.append(fid)
            con.execute("UPDATE feedback SET " + ", ".join(sets)
                        + " WHERE id = ?", args)
            if status == "resolved":
                try:
                    sch = str(fb_row[0] or "").strip()
                    mc = str(fb_row[1] or "").strip()
                    yr = int(fb_row[2] or 0)
                    rel_tag = f"fb:{fid}:resolved"
                    ftitle = f"{sch or '系统数据'} {mc} 纠错已核实处理".strip()[:300]
                    fbody = (
                        f"用户反馈#{fid} 已核实修复"
                        + (f"（发布版本 {resolved_release.strip()}）" if resolved_release.strip() else "。")
                    )[:300]
                    con.execute(
                        "INSERT OR IGNORE INTO feed_items"
                        "(kind, school, major_code, year, topic, title, body, release_name, created_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?)",
                        ("data_fix", sch[:100], mc[:16], yr, "纠错已核实", ftitle, fbody, rel_tag, now_iso),
                    )
                except sqlite3.Error:
                    pass
            auth.audit(con, actor, "feedback.status", str(fid),
                       f"status={status},release={resolved_release.strip() or '-'}")
            con.commit()
            return {"ok": True}
        finally:
            con.close()

    @app.get("/api/admin/hotspots")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def hotspots(request: Request, days: int = 30, limit: int = 30):
        """缺口热点榜（unanswered_events 聚合；窗口方向由 hotspot_rows 保证）。
        入口 clamp 与同批端点对齐，回显 clamp 后值（审核 P2-4）。"""
        _require_admin(request)
        days = max(1, min(int(days), 365))
        limit = max(1, min(int(limit), 200))
        return {"days": days,
                "items": ops_metrics.hotspot_rows(db, days=days, limit=limit)}

    @app.get("/api/admin/ops-metrics")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def ops_metrics_view(request: Request, days: int = 14):
        """运营看板：ask 日汇总（含延迟直方图）+ 成本账本汇总 + 工单积压。
        单价折算只在视图层（PRICE_TABLE/env），不回写账本。"""
        _require_admin(request)
        days = max(1, min(int(days), 90))
        day_from = (datetime.now(_TZ) - timedelta(days=days - 1)).strftime(
            "%Y-%m-%d")
        con = _ro(db)
        try:
            try:
                daily = [dict(r) for r in con.execute(
                    "SELECT * FROM ask_metrics_daily WHERE day >= ?"
                    " ORDER BY day DESC", (day_from,))]
            except sqlite3.OperationalError:
                daily = []
            for d in daily:
                try:
                    b = json.loads(d.pop("lat_buckets_json", None) or "{}")
                except ValueError:
                    b = {}
                d["lat_buckets"] = b if isinstance(b, dict) else {}  # N-1 防御
            try:
                rows = con.execute(
                    "SELECT model, stage, usage_source, SUM(calls) AS calls,"
                    " SUM(prompt_tokens) AS prompt_tokens,"
                    " SUM(completion_tokens) AS completion_tokens,"
                    " SUM(est_cost_fen) AS est_cost_fen"
                    " FROM cost_ledger_daily WHERE day >= ?"
                    " GROUP BY model, stage, usage_source"
                    " ORDER BY prompt_tokens DESC", (day_from,)).fetchall()
            except sqlite3.OperationalError:
                rows = []
            prices = ops_metrics.price_table()
            cost = []
            for r in rows:
                item = dict(r)
                price = prices.get(item["model"] or "")
                if price and (item["prompt_tokens"] or item["completion_tokens"]):
                    item["est_cost_fen_priced"] = round(
                        (item["prompt_tokens"] or 0) / 1000.0 * price[0]
                        + (item["completion_tokens"] or 0) / 1000.0 * price[1], 2)
                    item["priced"] = True
                else:
                    item["est_cost_fen_priced"] = None
                    item["priced"] = False
                cost.append(item)
            return {"days": days, "daily": daily, "cost": cost,
                    "open_feedback": _open_feedback_count(con)}
        finally:
            con.close()

    @app.get("/api/admin/survey/overview")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def survey_overview(request: Request, campaign_id: str = "2027_launch_v1"):
        """管理台只读汇总：有奖问卷回收数、提额发放数、选项分布与 Q5/Q8 线索。"""
        _require_admin(request)
        con = _ro(db)
        try:
            try:
                rows = con.execute(
                    "SELECT owner, payload_json, reward_granted, created_at"
                    " FROM survey_responses WHERE campaign_id=? ORDER BY id DESC LIMIT 500",
                    (campaign_id[:64],),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            stages: dict[str, int] = {}
            needs: dict[str, int] = {}
            pay_prefs: dict[str, int] = {}
            clues: list[dict] = []
            granted_n = 0
            for owner_s, pjson, rg, ts in rows:
                if rg:
                    granted_n += 1
                try:
                    p = json.loads(pjson or "{}")
                except ValueError:
                    p = {}
                st = str(p.get("q1_stage") or "未知")
                stages[st] = stages.get(st, 0) + 1
                for nd in (p.get("q2_needs") or []):
                    s_nd = str(nd)
                    needs[s_nd] = needs.get(s_nd, 0) + 1
                pp = str(p.get("q7_willingness") or "未填")
                pay_prefs[pp] = pay_prefs.get(pp, 0) + 1
                q5_s = ops_metrics._mask_pii(str(p.get("q5_school") or "").strip()[:60])
                q5_d = ops_metrics._mask_pii(str(p.get("q5_detail") or "").strip()[:180])
                q8_s = ops_metrics._mask_pii(str(p.get("q8_suggestion") or "").strip()[:200])
                if q5_s or q5_d or q8_s:
                    clues.append({
                        "owner": str(owner_s)[:12],
                        "school": q5_s,
                        "detail": q5_d,
                        "suggestion": q8_s,
                        "created_at": ts,
                    })
            return {
                "campaign_id": campaign_id,
                "total": len(rows),
                "rewards_granted": granted_n,
                "stages": stages,
                "needs": needs,
                "willingness": pay_prefs,
                "clues": clues[:30],
            }
        finally:
            con.close()

    # ---------- R45：分级限流 / API 池 ----------

    def _pool_on() -> bool:
        return (os.environ.get("KAUYAN_API_POOL", "1") or "1").strip().lower() \
            not in ("0", "false", "off", "no")

    @app.get("/api/admin/limits")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def admin_limits(request: Request):
        _require_admin(request)
        cfg = limits.get_config(db)
        cfg["usage"] = limits.usage_summary(db)
        return cfg

    @app.patch("/api/admin/limits")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def admin_limits_update(request: Request, ask_per_min: int = Form(...),
                            ask_per_day: int = Form(...),
                            enabled: str = Form(default="")):
        actor = _require_admin(request)
        en = None
        if enabled in ("0", "1"):
            en = enabled == "1"
        try:
            limits.set_global(db, ask_per_min=ask_per_min,
                              ask_per_day=ask_per_day, actor=actor,
                              enabled=en)
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return {"ok": True, **limits.get_config(db)}

    @app.patch("/api/admin/limits/guest")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def admin_guest_limits_update(request: Request,
                                  ask_per_day: int = Form(...),
                                  tokens_per_day: int = Form(...),
                                  ip_soft_day: int = Form(...)):
        actor = _require_admin(request)
        try:
            limits.set_guest_limits(db, ask_per_day=ask_per_day,
                                    tokens_per_day=tokens_per_day,
                                    ip_soft_day=ip_soft_day, actor=actor)
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return {"ok": True, **limits.get_config(db)}

    @app.patch("/api/admin/limits/tiers/{tier}")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def admin_tier_update(request: Request, tier: str,
                          ask_per_min: int = Form(...),
                          ask_per_day: int = Form(...)):
        actor = _require_admin(request)
        try:
            limits.set_tier(db, tier, ask_per_min=ask_per_min,
                            ask_per_day=ask_per_day, actor=actor)
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return {"ok": True}

    # ---------- 外部搜索服务设置（已下线，2026-12-16） ----------
    # 知乎渠道按渠道黑名单移除：不再读写 app_settings 的 search_zhihu_* 死配置，
    # GET 只回固定「未启用」状态，POST 返回 410（旧入口保留以防前端缓存页误打）。

    @app.get("/api/admin/settings/search")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def admin_search_settings(request: Request):
        _require_admin(request)
        return {"zhihu_enabled": False,
                "zhihu_key_set": False,
                "zhihu_key_updated_at": None,
                "env_key": False,
                "deprecated": True}

    @app.post("/api/admin/settings/search")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def admin_search_settings_update(request: Request):
        _require_admin(request)
        raise HTTPException(
            status_code=410,
            detail="知乎渠道已按黑名单政策停用，外部搜索设置入口已移除")

    @app.post("/api/admin/settings/search/test")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_TEST_LIMIT", "10/minute"))
    def admin_search_test(request: Request,
                          query: str = Form(default="华中科技大学 2026 计算机 院线"),
                          scope: str = Form(default="global")):
        _require_admin(request)
        # 渠道黑名单：zhihu 已停用，管理台测试入口固定返回不可用。
        return {"ok": False, "error": "知乎渠道已按黑名单政策停用"}

    @app.patch("/api/admin/users/{username}/limits")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def admin_user_limits(request: Request, username: str,
                          ask_per_min: str = Form(default=""),
                          ask_per_day: str = Form(default="")):
        actor = _require_admin(request)

        def _opt(v: str):
            s = (v or "").strip()
            if s == "":
                return None
            try:
                return int(s)
            except ValueError:
                raise HTTPException(status_code=400, detail="限额必须是整数")

        try:
            limits.set_user_limits(db, username,
                                   ask_per_min=_opt(ask_per_min),
                                   ask_per_day=_opt(ask_per_day), actor=actor)
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return {"ok": True}

    @app.get("/api/admin/api-pool")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute"))
    def api_pool_list(request: Request):
        _require_admin(request)
        return {
            "items": apipool.list_all(db),
            "pool_enabled": _pool_on(),
            "secret_ok": bool((os.environ.get("KAUYAN_SECRET") or "").strip()),
            "crypto_ok": importlib.util.find_spec("cryptography") is not None,
        }

    @app.post("/api/admin/api-pool")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def api_pool_create(request: Request, name: str = Form(...),
                        base_url: str = Form(...), model: str = Form(...),
                        api_key: str = Form(...), priority: int = Form(default=100),
                        weight: int = Form(default=1),
                        enabled: int = Form(default=1),
                        note: str = Form(default="")):
        actor = _require_admin(request)
        try:
            item = apipool.create_channel(
                db, name=name, base_url=base_url, model=model,
                api_key=api_key, priority=priority, weight=weight,
                enabled=bool(enabled), note=note, actor=actor)
        except apipool.PoolError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return {"ok": True, "item": item}

    @app.patch("/api/admin/api-pool/{channel_id}")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def api_pool_update(request: Request, channel_id: int,
                        name: str | None = Form(default=None),
                        base_url: str | None = Form(default=None),
                        model: str | None = Form(default=None),
                        api_key: str = Form(default=""),
                        priority: int | None = Form(default=None),
                        weight: int | None = Form(default=None),
                        enabled: int | None = Form(default=None),
                        note: str | None = Form(default=None)):
        actor = _require_admin(request)
        fields = {}
        for k, v in (("name", name), ("base_url", base_url),
                     ("model", model), ("priority", priority),
                     ("weight", weight), ("enabled", enabled),
                     ("note", note)):
            if v is not None:
                fields[k] = v
        if (api_key or "").strip():
            fields["api_key"] = api_key
        try:
            item = apipool.update_channel(db, channel_id, actor=actor, **fields)
        except apipool.PoolError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return {"ok": True, "item": item}

    @app.delete("/api/admin/api-pool/{channel_id}")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def api_pool_delete(request: Request, channel_id: int):
        actor = _require_admin(request)
        if not apipool.delete_channel(db, channel_id, actor):
            raise HTTPException(status_code=404, detail="通道不存在")
        return {"ok": True}

    @app.post("/api/admin/api-pool/{channel_id}/test")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def api_pool_test(request: Request, channel_id: int):
        _require_admin(request)
        try:
            return apipool.test_channel(channel_id, db)
        except apipool.PoolError as e:
            raise HTTPException(status_code=e.status, detail=e.message)

    # ---------- P0 Ops Inbox：只读事件层 ----------
    register_admin_ops_routes(app, db=db, limiter=limiter,
                              require_admin=_require_admin)

    # ---------- W5-B：数据中台 / 爬取监控 / 运维增强（只读 + 门控草稿） ----------
    register_admin_w5_routes(app, db=db, limiter=limiter)
    register_admin_hub_routes(app, db=db, limiter=limiter,
                              require_admin=_require_admin)

    # 管理前端：独立 Vite 入口 admin.html，只有本服务会提供
    if _DIST.is_dir():
        app.mount("/assets", StaticFiles(directory=_DIST / "assets"),
                  name="assets")

        @app.get("/admin")
        def admin_page():
            target = _DIST / "admin.html"
            if not target.is_file():
                return Response("admin.html 未构建（npm run build）",
                                status_code=503)
            return FileResponse(target)

        @app.get("/")
        def index():
            return RedirectResponse("/admin")

    @app.get("/api/admin/healthz")
    def healthz():
        return {"ok": True, "db": db.is_file()}

    return app


app = create_admin_app()
