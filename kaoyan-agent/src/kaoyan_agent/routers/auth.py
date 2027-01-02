"""OPT-20261123-01D：认证/邮箱路由（从 api.create_app 拆出，13 条）。

约束：测试 monkeypatch `kaoyan_agent.api` 的模块属性（_DB/_db/_secret/
_issue_token/_owner/_auth_user/_login_bucket_ok），所以处理器在**调用时**
经 `_api()` 取属性，不能在注册时绑定（与 routers/read.py 同款）。

路由：/api/login（R20 兼容）、/api/auth/{config,register,login,me,password,
migrate-device}、/api/limits/me、/api/account/email/{register-code,bind-request,
bind-confirm}、/api/account/password/{reset-request,reset-confirm}。
"""
from __future__ import annotations

import os

from fastapi import Form, HTTPException, Request
from fastapi.responses import JSONResponse

from .. import auth, captcha, email_service, guest_session, limits
from ._common import _api


def _auth_payload(user: dict) -> dict:
    a = _api()
    name = user["username"]
    return {"owner": f"u:{name}", "name": name, "role": user["role"],
            "tier": user["role"],
            "token": a._issue_token(f"u:{name}", ver=user["token_version"])}


def _send_or_503(code: str, purpose: str, to: str) -> None:
    try:
        email_service.send_code(code, purpose, to)
    except email_service.EmailDisabledError:
        raise HTTPException(status_code=503, detail="邮件服务未配置")
    except email_service.EmailSendError:
        raise HTTPException(status_code=503,
                            detail="邮件发送失败，请稍后再试")


def _verified_guest_match(request: Request, device_id: str) -> bool:
    """Proof-of-Possession: g:<did> cloud migration requires matching signed ky_guest token."""
    raw = (device_id or "").strip()
    if raw.startswith(("d:", "g:")):
        raw = raw[2:]
    did = guest_session.valid_device(raw)
    if not did:
        return False
    tok_did = guest_session.verified_device_from_request(request)
    return bool(tok_did and tok_did == did)


def _auth_json_with_cookie_clear(user: dict, *, clear_guest: bool) -> JSONResponse:
    resp = JSONResponse(_auth_payload(user))
    if clear_guest:
        guest_session.clear_cookie(resp)
    return resp


def register_auth_routes(app, limiter) -> None:
    @app.post("/api/login")
    @limiter.limit(os.environ.get("KAUYAN_LOGIN_LIMIT", "5/minute"))
    def login(request: Request, username: str = Form(...),
              password: str = Form(default="")):
        """R20 极简登录（prod 默认关闭，须 KAUYAN_LEGACY_SHARED_LOGIN=1）。"""
        if (os.environ.get("KAUYAN_ENV") or "").strip().lower() == "prod" and (
            os.environ.get("KAUYAN_LEGACY_SHARED_LOGIN") or "0"
        ).strip() != "1":
            raise HTTPException(status_code=403, detail="共享口令登录已在生产环境停用")
        a = _api()
        import hmac as _hmac
        want = os.environ.get("KAUYAN_LOGIN_PASS", "")
        name = username.strip()[:32]
        if not want:
            raise HTTPException(status_code=503, detail="服务未启用登录（未配置口令）")
        if not a._login_bucket_ok(name):
            # R27：第二桶按用户名（IP 桶挡横向，用户名桶挡对单账号的纵向爆破）
            raise HTTPException(status_code=429, detail="尝试次数过多，请稍后再试")
        if not name or not _hmac.compare_digest(password.encode("utf-8"), want.encode("utf-8")):
            raise HTTPException(status_code=401, detail="用户名或口令错误")
        # R43：共享口令不得冒充已建号账号（否则知道共享口令即可接管任意用户名）
        con = a._db()
        if auth.get_user(con, name):
            raise HTTPException(status_code=409,
                                detail="该账号已启用密码登录，请使用登录页")
        tok = a._issue_token(f"u:{name}")
        return {"owner": f"u:{name}", "name": name, "token": tok}

    # ---------- R43：账号体系（增量；旧 /api/login 保留兼容） ----------

    @app.get("/api/auth/config")
    async def auth_config():
        gate = (os.environ.get("KAUYAN_AUTH_GATE", "1") or "1").strip().lower()
        return {
            "gate": gate not in ("0", "false", "off", "no"),
            "allow_guest": auth.allow_guest(),
            "guest_session": guest_session.enabled(),
            "guest_persist": guest_session.persist_enabled(),
            "require_invite": auth.require_invite(),
            "captcha": captcha.public_config(),
        }

    @app.get("/api/auth/captcha/challenge")
    @limiter.limit(os.environ.get("KAUYAN_CAPTCHA_LIMIT", "30/minute"))
    def auth_captcha_challenge(request: Request):
        if captcha.strict_turnstile() and captcha.active_provider() == "turnstile":
            raise HTTPException(status_code=403, detail="当前策略仅允许 Cloudflare Turnstile 验证")
        a = _api()
        return captcha.create_challenge(a._secret())

    @app.post("/api/guest/session")
    @limiter.limit(os.environ.get("KAUYAN_GUEST_SESSION_LIMIT", "10/minute"))
    def guest_session_start(request: Request, device_id: str = Form(...),
                            captcha_payload: str = Form(default="")):
        """Exchanges a one-time ALTCHA payload for a signed guest token.

        The token is device-bound, HttpOnly-cookie friendly, and deliberately
        cannot access write APIs. It is available whenever guest access is
        enabled; `KAUYAN_GUEST_SESSION=1` additionally makes it mandatory for
        AI asks and activates the guest read-only allowlist.
        """
        if not auth.allow_guest():
            raise HTTPException(status_code=403, detail="游客访问已关闭")
        if guest_session.enabled() and not captcha.enabled():
            # Secure guest mode requires a one-time captcha; never issue a
            # signed token without it just because the deployment forgot the
            # captcha switch.
            raise HTTPException(status_code=503,
                                detail="游客安全验证未配置，暂时无法进入")
        if guest_session.enabled() and not (os.environ.get("KAUYAN_SECRET") or "").strip():
            # Without a stable secret, different workers sign with different
            # process-random keys and a guest token is invalid on the next
            # request. Fail closed instead of issuing a one-worker token.
            raise HTTPException(status_code=503,
                                detail="游客会话密钥未配置，暂时无法进入")
        did = guest_session.valid_device(device_id)
        if not did:
            raise HTTPException(status_code=400, detail="设备标识无效")
        a = _api()
        con = a._ephemeral_db() if hasattr(a, "_ephemeral_db") else a._db()
        if captcha.enabled():
            try:
                captcha.verify_payload(con, captcha_payload, a._secret(),
                                       remote_ip=a._client_ip(request),
                                       expected_action="guest_session")
            except captcha.CaptchaError as e:
                raise HTTPException(status_code=e.status, detail=e.message)
        token = guest_session.issue(did)
        owner = guest_session.principal(did)
        rt = a._runtime_target() if hasattr(a, "_runtime_target") else a._DB
        desc = limits.describe(owner, rt)
        _cs_env = (os.environ.get("KAUYAN_COOKIE_SECURE") or "").strip().lower()
        secure = (
            _cs_env in ("1", "true", "yes", "on")
            if _cs_env != ""
            else (request.url.scheme == "https"
                  or (request.headers.get("x-forwarded-proto") or "").lower() == "https")
        )
        resp = JSONResponse({
            "ok": True, "owner": owner, "token": token,
            "expires_in": guest_session.ttl(),
            "tier": desc["tier"], "limits": desc["limits"], "usage": desc["usage"],
        }, headers={"Cache-Control": "no-store"})
        guest_session.set_cookie(resp, token, secure=secure)
        return resp

    @app.delete("/api/guest/session")
    def guest_session_clear():
        """Clear HttpOnly ky_guest cookie for shared-PC privacy reset."""
        resp = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
        guest_session.clear_cookie(resp)
        return resp

    @app.post("/api/auth/register")
    @limiter.limit(os.environ.get("KAUYAN_REGISTER_LIMIT", "5/minute"))
    def auth_register(request: Request, username: str = Form(default=""),
                      password: str = Form(...),
                      invite_code: str = Form(default=""),
                      email: str = Form(...),
                      email_code: str = Form(...),
                      device_id: str = Form(default=""),
                      captcha_payload: str = Form(default="")):
        # Wave 6: 启用 Java MySQL 单一账号源后停用旧 Python SQLite 注册写入口，防止双库裂脑
        if os.environ.get("KAUYAN_AUTH_VERIFY_JAVA_JWT", "0").strip().lower() in ("1", "true", "yes", "on"):
            raise HTTPException(
                status_code=410,
                detail="注册入口已迁移至统一账号服务（/api/v2/auth/register），请刷新页面后重试",
            )
        # CEP-20261122-03 + FEAT-20261125-01/02：注册强制邮箱绑定 + Turnstile/ALTCHA + 邀请码开关
        a = _api()
        con = a._db()
        econ = a._ephemeral_db() if hasattr(a, "_ephemeral_db") else con
        if captcha.enabled() and not (email_code or "").strip():
            try:
                captcha.verify_payload(econ, captcha_payload, a._secret(),
                                       remote_ip=a._client_ip(request),
                                       expected_action="register")
            except captcha.CaptchaError as e:
                raise HTTPException(status_code=e.status, detail=e.message)
        has_proof = _verified_guest_match(request, device_id) if guest_session.enabled() else ((os.environ.get("KAUYAN_ENV") or "").strip().lower() != "prod")
        eff_device_id = device_id if has_proof else ""
        try:
            user = auth.register(con, username=username, password=password,
                                 invite_code=invite_code, secret=a._secret(),
                                 email=email, email_code=email_code,
                                 device_id=eff_device_id,
                                 migrate_guest=bool(eff_device_id and has_proof))
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return _auth_json_with_cookie_clear(user, clear_guest=bool(guest_session.token_from_request(request)))

    @app.post("/api/account/email/register-code")
    @limiter.limit(os.environ.get("KAUYAN_EMAIL_LIMIT", "3/minute"))
    def email_register_code(request: Request, email: str = Form(...),
                            captcha_payload: str = Form(default="")):
        """匿名注册发码（CEP-20261122-03）：register 前给新邮箱发验证码。"""
        a = _api()
        con = a._db()
        econ = a._ephemeral_db() if hasattr(a, "_ephemeral_db") else con
        if captcha.enabled():
            try:
                captcha.verify_payload(econ, captcha_payload, a._secret(),
                                       remote_ip=a._client_ip(request),
                                       expected_action="email_register_code")
            except captcha.CaptchaError as e:
                raise HTTPException(status_code=e.status, detail=e.message)
        em = auth.normalize_email(email)
        try:
            code = auth.request_email_code(con, secret=a._secret(), email=em,
                                           purpose="register")
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        _send_or_503(code, "register", em)
        return {"ok": True}

    @app.post("/api/auth/login")
    @limiter.limit(os.environ.get("KAUYAN_AUTH_LIMIT", "10/minute"))
    def auth_login(request: Request, username: str = Form(...),
                   password: str = Form(default=""),
                   device_id: str = Form(default="")):
        a = _api()
        login_key = (username or "").strip().lower()[:64]
        if login_key and not a._login_bucket_ok(login_key):
            raise HTTPException(status_code=429, detail="该账号尝试次数过多，请稍后再试")
        con = a._db()
        has_proof = _verified_guest_match(request, device_id) if guest_session.enabled() else ((os.environ.get("KAUYAN_ENV") or "").strip().lower() != "prod")
        eff_device_id = device_id if has_proof else ""
        try:
            user = auth.authenticate(con, username=username, password=password)
            if eff_device_id:
                auth.migrate_device(con, username=user["username"],
                                    device_id=eff_device_id,
                                    migrate_guest=bool(has_proof))
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return _auth_json_with_cookie_clear(user, clear_guest=bool(guest_session.token_from_request(request)))

    @app.get("/api/auth/me")
    def auth_me(request: Request):
        a = _api()
        owner = a._owner(request)
        if not owner.startswith("u:"):
            raise HTTPException(status_code=401, detail="未登录")
        user = a._auth_user(owner)
        if not user:
            raise HTTPException(status_code=401, detail="账号不存在")
        rt = a._runtime_target() if hasattr(a, "_runtime_target") else a._DB
        desc = limits.describe(owner, rt)
        return {"owner": owner, "name": user["username"],
                "role": user["role"], "tier": desc["tier"],
                "limits": desc["limits"], "usage": desc["usage"],
                "created_at": user["created_at"],
                "last_login_at": user["last_login_at"]}

    @app.get("/api/limits/me")
    @limiter.limit(os.environ.get("KAUYAN_LIMITS_ME_LIMIT", "60/minute"))
    def limits_me(request: Request):
        """当前身份（登录/游客设备）的等级、限额与今日用量；不消耗额度。"""
        a = _api()
        owner = a._owner(request)
        rt = a._runtime_target() if hasattr(a, "_runtime_target") else a._DB
        desc = limits.describe(owner, rt)
        if not owner.startswith("u:"):
            # 匿名/游客身份不暴露全站实时配额消耗（防探针统计流量）
            desc.pop("global", None)
            desc.pop("guest_global", None)
        return desc

    @app.post("/api/auth/password")
    @limiter.limit(os.environ.get("KAUYAN_AUTH_LIMIT", "10/minute"))
    def auth_password(request: Request, old_password: str = Form(...),
                      new_password: str = Form(...)):
        a = _api()
        owner = a._owner(request)
        if not owner.startswith("u:"):
            raise HTTPException(status_code=401, detail="未登录")
        con = a._db()
        try:
            ver = auth.change_password(con, username=owner[2:],
                                       old_password=old_password,
                                       new_password=new_password)
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return {"ok": True, "token": a._issue_token(owner, ver=ver)}

    @app.post("/api/auth/migrate-device")
    @limiter.limit(os.environ.get("KAUYAN_AUTH_MIGRATE_LIMIT", "10/minute"))
    def auth_migrate(request: Request, device_id: str = Form(...)):
        a = _api()
        owner = a._owner(request)
        if not owner.startswith("u:"):
            raise HTTPException(status_code=401, detail="未登录")
        con = a._db()
        if guest_session.enabled() and not _verified_guest_match(request, device_id):
            raise HTTPException(status_code=403, detail="迁移游客会话需要当前设备的有效签名会话凭证")
        try:
            moved = auth.migrate_device(con, username=owner[2:],
                                        device_id=device_id,
                                        migrate_guest=True)
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        resp = JSONResponse({"moved": moved})
        guest_session.clear_cookie(resp)
        return resp

    # ---------- CEP-20261122-02：邮箱绑定与找回 ----------
    # 约束：bind-* 必须登录态（防任意邮箱被轰炸）；reset-* 匿名可调但
    # 响应与邮箱归属解耦（防枚举）；SMTP 未配置统一 503。

    @app.post("/api/account/email/bind-request")
    @limiter.limit(os.environ.get("KAUYAN_EMAIL_LIMIT", "3/minute"))
    def email_bind_request(request: Request, email: str = Form(...)):
        a = _api()
        owner = a._owner(request)
        if not owner.startswith("u:"):
            raise HTTPException(status_code=401, detail="未登录")
        con = a._db()
        try:
            code = auth.request_email_code(con, secret=a._secret(), email=email,
                                           purpose="bind", actor=owner[2:])
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        _send_or_503(code, "bind", auth.normalize_email(email))
        return {"ok": True}

    @app.post("/api/account/email/bind-confirm")
    @limiter.limit(os.environ.get("KAUYAN_EMAIL_LIMIT", "10/minute"))
    def email_bind_confirm(request: Request, email: str = Form(...),
                           code: str = Form(...)):
        a = _api()
        owner = a._owner(request)
        if not owner.startswith("u:"):
            raise HTTPException(status_code=401, detail="未登录")
        con = a._db()
        try:
            user = auth.bind_email(con, username=owner[2:], email=email,
                                   secret=a._secret(), code=code,
                                   actor=owner[2:])
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return {"ok": True, "email": user.get("email")}

    @app.post("/api/account/password/reset-request")
    @limiter.limit(os.environ.get("KAUYAN_EMAIL_LIMIT", "3/minute"))
    def password_reset_request(request: Request, email: str = Form(...),
                               captcha_payload: str = Form(default="")):
        a = _api()
        con = a._db()
        econ = a._ephemeral_db() if hasattr(a, "_ephemeral_db") else con
        if captcha.enabled():
            try:
                captcha.verify_payload(econ, captcha_payload, a._secret(),
                                       remote_ip=a._client_ip(request))
            except captcha.CaptchaError as e:
                raise HTTPException(status_code=e.status, detail=e.message)
        em = auth.normalize_email(email)
        try:
            code, owner = auth.request_password_reset(con, secret=a._secret(),
                                                      email=em)
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        if owner:                       # 防枚举：无归属不发信，响应不变
            _send_or_503(code, "reset", em)
        return {"ok": True,
                "message": "如该邮箱已绑定账号，验证码已发送"}

    @app.post("/api/account/password/reset-confirm")
    @limiter.limit(os.environ.get("KAUYAN_EMAIL_LIMIT", "10/minute"))
    def password_reset_confirm(request: Request, email: str = Form(...),
                               code: str = Form(...),
                               new_password: str = Form(...)):
        a = _api()
        em = auth.normalize_email(email)
        con = a._db()
        try:
            auth.reset_password_by_email(con, email=em, code=code,
                                         new_password=new_password,
                                         secret=a._secret())
        except auth.AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.message)
        return {"ok": True}
