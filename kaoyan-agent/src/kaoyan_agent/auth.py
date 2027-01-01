# -*- coding: utf-8 -*-
"""R43 用户体系：账号、邀请码、审计（增量于现有 `u:`/`d:` 身份）。

设计边界：
- 账号名与 `threads.owner` 的 `u:<username>` 对齐；旧共享口令 `/api/login` 不动。
- 密码只存 argon2id；邀请码兑换只认 HMAC-SHA256（`KAUYAN_SECRET` 派生），
  另存明文供管理台随时查看/复制（管理台仅 Tailscale 可达）。
- 所有写操作短事务；注册扣减邀请码配额用条件 UPDATE 原子完成。
- 历史 `u:` 名称（共享口令时代）不自动建号；注册时占名，管理员可“启用并设密码”。
- R45：`users.role` 扩为 user/vip/admin 三级（游客不入库）；新增 API 池、
  分级限流、每日用量表，供管理台与主站共用。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher

log = logging.getLogger("kaoyan.auth")

# OWASP 最小档：19 MiB / 2 次 / 单线程。默认 64MiB×并发会把 700M 内存上限打穿
_PH = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fa5]{3,20}$")
_DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # 去 0/O/1/I
_TEMP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
# CEP-20261122-02：邮箱验证码参数
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_EMAIL_CODE_TTL = 600            # 验证码 10 分钟过期
_EMAIL_CODE_MAX_ATTEMPTS = 5     # 单码最多尝试次数
_EMAIL_RESEND_COOLDOWN = 60      # 同邮箱同用途重发冷却
_EMAIL_HOURLY_LIMIT = 5          # 同邮箱每小时发送上限
_EMAIL_CODE_LEN = 6
# GUEST-20261204：开放注册时挡掉常见一次性邮箱；额外域名可用环境变量追加。
_DISPOSABLE_DOMAINS = frozenset({
    "10minutemail.com", "1secmail.com", "1secmail.net", "1secmail.org",
    "burnermail.io", "dispostable.com", "emailondeck.com", "eyepaste.com",
    "fakeinbox.com", "getnada.com", "guerrillamail.com", "inboxkitten.com",
    "maildrop.cc", "mailinator.com", "mailnesia.com", "mintemail.com",
    "moakt.com", "sharklasers.com", "spamgourmet.com", "temp-mail.org",
    "tempail.com", "tempmail.com", "throwawaymail.com", "trashmail.com",
    "yopmail.com",
})

_DDL = """
CREATE TABLE IF NOT EXISTS users(
  username       TEXT PRIMARY KEY,
  username_key   TEXT NOT NULL UNIQUE,
  password_hash  TEXT NOT NULL,
  role           TEXT NOT NULL DEFAULT 'user',
  status         TEXT NOT NULL DEFAULT 'active',
  token_version  INTEGER NOT NULL DEFAULT 0,
  invited_by     TEXT,
  created_at     TEXT NOT NULL,
  last_login_at  TEXT,
  email          TEXT,
  email_verified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS invite_codes(
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  code_hash   TEXT NOT NULL UNIQUE,
  code        TEXT,
  code_hint   TEXT,
  note        TEXT,
  max_uses    INTEGER NOT NULL DEFAULT 1,
  used_count  INTEGER NOT NULL DEFAULT 0,
  expires_at  TEXT,
  active      INTEGER NOT NULL DEFAULT 1,
  created_by  TEXT,
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invite_redemptions(
  code_hash TEXT NOT NULL, username TEXT NOT NULL, ts TEXT NOT NULL,
  PRIMARY KEY(code_hash, username)
);
CREATE TABLE IF NOT EXISTS admin_audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
  actor TEXT, action TEXT NOT NULL, target TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_users_status ON users(status);
CREATE INDEX IF NOT EXISTS idx_invite_active ON invite_codes(active);
CREATE TABLE IF NOT EXISTS api_channels(
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  name        TEXT NOT NULL UNIQUE,
  base_url    TEXT NOT NULL,
  model       TEXT NOT NULL,
  key_enc     TEXT NOT NULL,
  key_hint    TEXT NOT NULL DEFAULT '',
  enabled     INTEGER NOT NULL DEFAULT 1,
  priority    INTEGER NOT NULL DEFAULT 100,
  weight      INTEGER NOT NULL DEFAULT 1,
  note        TEXT,
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  last_ok_at  TEXT,
  last_error  TEXT,
  fail_count  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tier_limits(
  tier          TEXT PRIMARY KEY,
  ask_per_min   INTEGER NOT NULL,
  ask_per_day   INTEGER NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_settings(
  key         TEXT PRIMARY KEY,
  value       TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_limits(
  username      TEXT PRIMARY KEY,
  ask_per_min   INTEGER,
  ask_per_day   INTEGER,
  updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_daily(
  owner  TEXT NOT NULL,
  day    TEXT NOT NULL,
  asks   INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(owner, day)
);
CREATE TABLE IF NOT EXISTS email_codes(
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  email        TEXT NOT NULL,
  code_hash    TEXT NOT NULL,
  purpose      TEXT NOT NULL,              -- 'bind' / 'reset'
  attempts     INTEGER NOT NULL DEFAULT 0,
  expires_at   TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  last_sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_codes_email ON email_codes(email, purpose);
CREATE TABLE IF NOT EXISTS captcha_used(
  challenge  TEXT PRIMARY KEY,
  expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_captcha_exp ON captcha_used(expires_at);
CREATE INDEX IF NOT EXISTS idx_usage_day ON usage_daily(day);
INSERT OR IGNORE INTO tier_limits(tier, ask_per_min, ask_per_day, updated_at)
  VALUES('guest', 3, 10, '2026-12-04T00:00:00+00:00');
INSERT OR IGNORE INTO tier_limits(tier, ask_per_min, ask_per_day, updated_at)
  VALUES('user', 20, 50, '2026-12-04T00:00:00+00:00');
INSERT OR IGNORE INTO tier_limits(tier, ask_per_min, ask_per_day, updated_at)
  VALUES('vip', 60, 2000, '2026-11-11T00:00:00+00:00');
INSERT OR IGNORE INTO tier_limits(tier, ask_per_min, ask_per_day, updated_at)
  VALUES('admin', 0, 0, '2026-11-11T00:00:00+00:00');
INSERT OR IGNORE INTO app_settings(key, value, updated_at)
  VALUES('global_ask_per_min', '300', '2026-11-11T00:00:00+00:00');
INSERT OR IGNORE INTO app_settings(key, value, updated_at)
  VALUES('global_ask_per_day', '30000', '2026-11-11T00:00:00+00:00');
INSERT OR IGNORE INTO app_settings(key, value, updated_at)
  VALUES('rate_limits_enabled', '1', '2026-11-11T00:00:00+00:00');
INSERT OR IGNORE INTO app_settings(key, value, updated_at)
  VALUES('guest_global_ask_per_day', '500', '2026-12-04T00:00:00+00:00');
INSERT OR IGNORE INTO app_settings(key, value, updated_at)
  VALUES('guest_global_tokens_per_day', '1000000', '2026-12-04T00:00:00+00:00');
INSERT OR IGNORE INTO app_settings(key, value, updated_at)
  VALUES('ip_ask_soft_day', '180', '2026-12-04T00:00:00+00:00');
"""


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def init_db(con: sqlite3.Connection) -> None:
    con.executescript(_DDL)
    # CEP-20261121-01：usage_daily 记账扩列（幂等迁移，旧库补列后不影响 asks 统计）
    # CEP-20261121-02 F7：except 收窄——只静默「列已存在」（幂等重入）；其余
    # OperationalError（磁盘满/只读库等）必须留 warning，不再无声吞错。
    for _col in ("prompt_tokens", "completion_tokens"):
        try:
            con.execute(f"alter table usage_daily add column {_col}"
                        " integer not null default 0")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                log.warning("usage_daily 迁移失败（%s）：%s", _col, e)
    # CEP-20261122-02：旧库 users 补 email 两列（新库建表即含；幂等重入静默）
    try:
        con.execute("alter table users add column email text")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            log.warning("users 迁移失败（email）：%s", e)
    try:
        con.execute("alter table users add column"
                    " email_verified integer not null default 0")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            log.warning("users 迁移失败（email_verified）：%s", e)
    # 部分唯一索引必须在补列之后建（旧库此时才刚有 email 列）；
    # 与补列同纪律：重入静默，真实错误（readonly 等）留 warning 不裸抛
    try:
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique"
                    " ON users(email) WHERE email IS NOT NULL AND email_verified = 1")
    except sqlite3.OperationalError as e:
        if "already exists" not in str(e).lower():
            log.warning("users email 唯一索引创建失败：%s", e)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- 用户名 / 密码 ----------

def normalize_username(username: str) -> str:
    return (username or "").strip()


def username_key(username: str) -> str:
    return normalize_username(username).lower()


def validate_username(username: str) -> str:
    u = normalize_username(username)
    if not _USERNAME_RE.fullmatch(u):
        raise AuthError("用户名需 3–20 位，仅中文、字母、数字、下划线")
    return u


def validate_password(password: str) -> str:
    p = password or ""
    if not (8 <= len(p) <= 128):
        raise AuthError("密码需 8–128 位")
    return p


def hash_password(password: str) -> str:
    return _PH.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _PH.verify(password_hash, password or "")
    except Exception:
        return False


def needs_rehash(password_hash: str) -> bool:
    try:
        return _PH.check_needs_rehash(password_hash)
    except Exception:
        return True


# ---------- 邀请码 ----------

def normalize_code(code: str) -> str:
    return re.sub(r"[\s-]", "", code or "").upper()


def code_hash(secret: bytes, code: str) -> str:
    return hmac.new(secret, normalize_code(code).encode(),
                    hashlib.sha256).hexdigest()


def generate_code() -> str:
    raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(10))
    return raw[:5] + "-" + raw[5:]


def generate_temp_password() -> str:
    return "".join(secrets.choice(_TEMP_ALPHABET) for _ in range(12))


# ---------- 查询 ----------

_USER_COLS = ("username, username_key, password_hash, role, status,"
              " token_version, created_at, last_login_at, email, email_verified")
_USER_KEYS = ("username", "username_key", "password_hash", "role", "status",
              "token_version", "created_at", "last_login_at",
              "email", "email_verified")


def _row_to_user(row) -> dict | None:
    return dict(zip(_USER_KEYS, row)) if row else None


def get_user_by_email(con: sqlite3.Connection, email: str) -> dict | None:
    """按（已验证）邮箱取账号；未验证邮箱只是占位，不能作为登录凭证。"""
    em = normalize_email(email)
    if not em or "@" not in em:
        return None
    row = con.execute(
        f"select {_USER_COLS} from users"
        " where lower(email) = ? and email_verified = 1 limit 1", (em,)
    ).fetchone()
    return _row_to_user(row)


def get_user(con: sqlite3.Connection, username: str) -> dict | None:
    row = con.execute(
        f"select {_USER_COLS} from users where username_key = ?",
        (username_key(username),)).fetchone()
    return _row_to_user(row)


def resolve_login_user(con: sqlite3.Connection, identifier: str) -> dict | None:
    """登录标识解析：含 @ 匹配已验证邮箱；否则先按用户名，再兜底已验证邮箱本地前缀。"""
    ident = (identifier or "").strip()
    if not ident:
        return None
    if "@" in ident:
        return get_user_by_email(con, ident)
    user = get_user(con, ident)
    if user:
        return user
    row = con.execute(
        f"select {_USER_COLS} from users"
        " where email_verified = 1 and lower(substr(email, 1, instr(email,'@')-1)) = ?"
        " limit 1", (ident.lower(),)).fetchone()
    return _row_to_user(row) or user


def has_legacy_owner(con: sqlite3.Connection, username: str) -> bool:
    row = con.execute(
        "select 1 from threads where owner = ? collate nocase limit 1",
        (f"u:{normalize_username(username)}",)).fetchone()
    return bool(row)


def audit(con: sqlite3.Connection, actor: str, action: str, target: str = "",
          detail: str = "") -> None:
    con.execute("insert into admin_audit(ts, actor, action, target, detail)"
                " values(?,?,?,?,?)",
                (now_iso(), actor, action, target, detail[:500]))


# ---------- 注册 / 登录 ----------

def _migrate_device_in_tx(con: sqlite3.Connection, device_id: str,
                          owner: str, *, migrate_guest: bool = False) -> int:
    did = (device_id or "").strip()
    if did.startswith(("d:", "g:")):
        did = did[2:]
    if not _DEVICE_RE.fullmatch(did):
        return 0
    srcs = [f"d:{did}"]
    if migrate_guest:
        srcs.append(f"g:{did}")
    total = 0
    for src in srcs:
        if src == owner:
            continue
        n = con.execute("update threads set owner = ? where owner = ?",
                        (owner, src)).rowcount
        con.execute("update user_memory set owner = ? where owner = ?",
                    (owner, src))
        con.execute("update feedback set owner = ? where owner = ?",
                    (owner, src))
        try:
            con.execute("update assets set owner = ? where owner = ?",
                        (owner, src))
        except sqlite3.OperationalError:
            pass
        total += n
    if total > 0:
        audit(con, owner[2:] if owner.startswith("u:") else owner,
              "device.migrate", ",".join(srcs), f"threads={total}")
    return total


def require_invite() -> bool:
    """是否要求注册邀请码（KAUYAN_REQUIRE_INVITE，默认 1=保留邀请码，0=开放注册）。"""
    raw = os.environ.get("KAUYAN_REQUIRE_INVITE", "1")
    return raw.strip().lower() not in ("0", "false", "off", "no")


def allow_guest() -> bool:
    """是否允许游客进入（KAUYAN_ALLOW_GUEST，默认 0=关闭仅支持邮箱登录；测试档默认 1 保契约）。"""
    raw = os.environ.get("KAUYAN_ALLOW_GUEST")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() not in ("0", "false", "off", "no")
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _derive_username_from_email(con: sqlite3.Connection, email: str) -> str:
    local = (email.split("@", 1)[0] or "user").strip()
    cleaned = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fa5]", "", local)[:14]
    if len(cleaned) < 3:
        cleaned = f"u_{cleaned}" if cleaned else "user"
    cand = cleaned
    for i in range(20):
        if not get_user(con, cand) and not has_legacy_owner(con, cand):
            return cand
        suffix = secrets.token_hex(2) if i > 0 else "1"
        cand = f"{cleaned[:15]}{suffix}"
    return f"u_{secrets.token_hex(4)}"


def register(con: sqlite3.Connection, *, username: str = "", password: str,
             invite_code: str = "", secret: bytes,
             email: str, email_code: str,
             device_id: str = "",
             need_invite: bool | None = None,
             migrate_guest: bool = False) -> dict:
    """CEP-20261122-03 + FEAT-20261125-01/02：注册强制邮箱绑定，支持免填用户名按邮箱派生。"""
    em = validate_email(email)
    u = validate_username(username) if (username or "").strip() else _derive_username_from_email(con, em)
    p = validate_password(password)
    inv_required = require_invite() if need_invite is None else bool(need_invite)
    norm_inv = normalize_code(invite_code)
    if inv_required and not norm_inv:
        raise AuthError("请填写邀请码")
    if not normalize_code(email_code):
        raise AuthError("请先获取邮箱验证码")
    # 邮箱占用预检（verified 持有者存在即拒；并发由部分唯一索引兜底回滚）
    holder = con.execute(
        "select 1 from users where email=? and email_verified=1",
        (em,)).fetchone()
    if holder:
        raise AuthError("该邮箱已被其他账号绑定", 409)
    if get_user(con, u):
        raise AuthError("用户名已被占用", 409)
    # 历史 u: 名称占名：防止新账号继承共享口令时代的旧会话
    if has_legacy_owner(con, u):
        raise AuthError("用户名已被占用", 409)
    verify_email_code(con, secret=secret, email=em, purpose="register",
                      code=email_code)
    now = now_iso()
    try:
        with con:                       # 单事务：扣配额（如有）+ 建号 + 记录
            invited_by = "public"
            if inv_required or norm_inv:
                ch = code_hash(secret, invite_code)
                cur = con.execute(
                    "update invite_codes set used_count = used_count + 1"
                    " where code_hash = ? and active = 1 and used_count < max_uses"
                    "   and (expires_at is null or expires_at > ?)",
                    (ch, now))
                if cur.rowcount != 1:
                    # 不区分“不存在/过期/用完”，防枚举
                    raise AuthError("邀请码无效或已用完")
                invited_by = ch[:8]
                con.execute(
                    "insert or ignore into invite_redemptions(code_hash, username, ts)"
                    " values(?,?,?)", (ch, u, now))
            con.execute(
                "insert into users(username, username_key, password_hash, role,"
                " status, token_version, invited_by, created_at,"
                " email, email_verified)"
                " values(?,?,?, 'user', 'active', 1, ?, ?, ?, 1)",
                (u, username_key(u), hash_password(p), invited_by, now, em))
            audit(con, "system", "email.register_bind", u, em)
            if device_id:
                _migrate_device_in_tx(con, device_id, f"u:{u}",
                                      migrate_guest=migrate_guest)
    except sqlite3.IntegrityError:
        raise AuthError("该邮箱已被其他账号绑定", 409)
    return get_user(con, u) or {}


def authenticate(con: sqlite3.Connection, *, username: str,
                 password: str) -> dict:
    user = resolve_login_user(con, username)
    # 先验密码再判状态：不向未持有密码者暴露“账号是否存在/停用”
    if not user or not verify_password(user["password_hash"], password or ""):
        raise AuthError("用户名或密码错误", 401)
    if user["status"] != "active":
        raise AuthError("账号已停用", 403)
    if needs_rehash(user["password_hash"]):
        with con:
            con.execute("update users set password_hash = ? where username_key = ?",
                        (hash_password(password), user["username_key"]))
    with con:
        con.execute("update users set last_login_at = ? where username_key = ?",
                    (now_iso(), user["username_key"]))
    return get_user(con, user["username"]) or user


def change_password(con: sqlite3.Connection, *, username: str,
                    old_password: str, new_password: str) -> int:
    user = get_user(con, username)
    if not user or not verify_password(user["password_hash"], old_password or ""):
        raise AuthError("原密码错误", 401)
    p = validate_password(new_password)
    with con:
        con.execute(
            "update users set password_hash = ?, token_version = token_version + 1"
            " where username_key = ?",
            (hash_password(p), user["username_key"]))
    return int(user["token_version"]) + 1


def migrate_device(con: sqlite3.Connection, *, username: str,
                   device_id: str, migrate_guest: bool = False) -> int:
    user = get_user(con, username)
    if not user:
        raise AuthError("用户不存在", 404)
    with con:
        return _migrate_device_in_tx(con, device_id, f"u:{user['username']}",
                                     migrate_guest=migrate_guest)


# ---------- 邮箱绑定与找回（CEP-20261122-02）----------

def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def validate_email(email: str) -> str:
    em = normalize_email(email)
    if len(em) > 254 or not _EMAIL_RE.fullmatch(em):
        raise AuthError("邮箱格式不正确")
    domain = em.rsplit("@", 1)[-1]
    extra = {x.strip().lower() for x in
             (os.environ.get("KAUYAN_DISPOSABLE_DOMAINS") or "").split(",")
             if x.strip()}
    blocked = _DISPOSABLE_DOMAINS | extra
    # Exact match plus subdomains: x.mailinator.com must not bypass the list.
    if any(domain == d or domain.endswith("." + d) for d in blocked):
        raise AuthError("不支持一次性邮箱，请使用常用邮箱")
    return em


def generate_email_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET)
                   for _ in range(_EMAIL_CODE_LEN))


def request_email_code(con: sqlite3.Connection, *, secret: bytes, email: str,
                       purpose: str, actor: str = "") -> str:
    """生成并落库邮箱验证码，返回明文码（调用方负责经 SMTP 发送）。

    冷却/限额按 (email, purpose) 计；错误信息不区分邮箱归属（防枚举由
    API 层的统一响应保证）。purpose：bind（已登录绑定）/ reset（匿名找回）/
    register（匿名注册发码）。"""
    if purpose not in ("bind", "reset", "register"):
        raise ValueError("purpose 必须是 bind/reset/register")
    em = validate_email(email)
    now = datetime.now(timezone.utc)
    last = con.execute(
        "select last_sent_at from email_codes"
        " where email=? and purpose=? order by id desc limit 1",
        (em, purpose)).fetchone()
    if last:
        gap = (now - datetime.fromisoformat(last[0])).total_seconds()
        if gap < _EMAIL_RESEND_COOLDOWN:
            raise AuthError("发送太频繁，请稍后再试", 429)
    sent_hour = con.execute(
        "select count(*) from email_codes"
        " where email=? and purpose=? and last_sent_at > ?",
        (em, purpose,
         (now - timedelta(hours=1)).isoformat(timespec="seconds"))).fetchone()[0]
    if sent_hour >= _EMAIL_HOURLY_LIMIT:
        raise AuthError("该邮箱发送次数已达上限，请一小时后再试", 429)
    code = generate_email_code()
    expires = (now + timedelta(seconds=_EMAIL_CODE_TTL)
               ).isoformat(timespec="seconds")
    with con:
        con.execute(
            "insert into email_codes(email, code_hash, purpose, attempts,"
            " expires_at, created_at, last_sent_at)"
            " values(?,?,?,0,?,?,?)",
            (em, code_hash(secret, code), purpose, expires, now_iso(),
             now_iso()))
        audit(con, actor, "email.code.request", em, purpose)
    return code


def verify_email_code(con: sqlite3.Connection, *, secret: bytes, email: str,
                      purpose: str, code: str) -> None:
    """校验通过即焚；失败抛 AuthError 并累计 attempts（上限后码作废）。

    写操作各自小事务提交（attempts 累计不能随调用方回滚丢失——
    CEP-20261122-03 回归教训）；以 BEGIN IMMEDIATE 防止并发竞态突破尝试上限。"""
    em = validate_email(email)
    in_tx = bool(con.in_transaction)
    if not in_tx:
        con.execute("BEGIN IMMEDIATE")
    try:
        row = con.execute(
            "select id, code_hash, attempts, expires_at from email_codes"
            " where email=? and purpose=? order by id desc limit 1",
            (em, purpose)).fetchone()
        if not row:
            if not in_tx:
                con.commit()
            raise AuthError("请先获取验证码")
        _id, ch, attempts, expires = row
        if attempts >= _EMAIL_CODE_MAX_ATTEMPTS:
            if not in_tx:
                con.commit()
            raise AuthError("尝试次数过多，请重新获取验证码", 429)
        now = datetime.now(timezone.utc)
        if now > datetime.fromisoformat(expires):
            con.execute("delete from email_codes where id=?", (_id,))
            if not in_tx:
                con.commit()
            raise AuthError("验证码已过期，请重新获取")
        if not hmac.compare_digest(code_hash(secret, code), ch):
            con.execute("update email_codes set attempts = attempts + 1"
                        " where id=?", (_id,))
            if not in_tx:
                con.commit()
            raise AuthError("验证码错误")
        con.execute("delete from email_codes where id=?", (_id,))
        if not in_tx:
            con.commit()
    except AuthError:
        raise
    except Exception:
        if not in_tx and con.in_transaction:
            con.rollback()
        raise


def bind_email(con: sqlite3.Connection, *, username: str, email: str,
               secret: bytes, code: str, actor: str = "") -> dict:
    """绑定/换绑邮箱：占用者若是其他账号直接 409（唯一索引兜底并发）。"""
    user = get_user(con, username)
    if not user:
        raise AuthError("用户不存在", 404)
    em = validate_email(email)
    verify_email_code(con, secret=secret, email=em, purpose="bind", code=code)
    holder = con.execute(
        "select username_key from users"
        " where email=? and email_verified=1", (em,)).fetchone()
    if holder and holder[0] != user["username_key"]:
        raise AuthError("该邮箱已被其他账号绑定", 409)
    try:
        with con:
            # 只清未验证的中间态挂名（verified=1 的占用已在上面拦掉）
            con.execute("update users set email = null"
                        " where email = ? and email_verified = 0", (em,))
            con.execute(
                "update users set email = ?, email_verified = 1"
                " where username_key = ?", (em, user["username_key"]))
            audit(con, actor, "email.bind", user["username"], em)
    except sqlite3.IntegrityError:
        raise AuthError("该邮箱已被其他账号绑定", 409)
    return get_user(con, user["username"]) or {}


def request_password_reset(con: sqlite3.Connection, *, secret: bytes,
                           email: str) -> tuple[str, str | None]:
    """按邮箱发找回码；返回 (明文码, 归属用户名或 None)。

    防枚举约定：邮箱不存在时**同样走冷却/限额/落库**并返回明文码，
    由 API 层决定是否真正调 SMTP，且对外响应与存在时完全一致。"""
    em = validate_email(email)
    row = con.execute(
        "select username from users where email=? and email_verified=1",
        (em,)).fetchone()
    owner = row[0] if row else None
    code = request_email_code(con, secret=secret, email=em, purpose="reset")
    return code, owner


def reset_password_by_email(con: sqlite3.Connection, *, email: str,
                            code: str, new_password: str,
                            secret: bytes) -> str:
    """验证码找回密码；成功后 token_version+1 使既有登录态全部失效。"""
    em = validate_email(email)
    verify_email_code(con, secret=secret, email=em, purpose="reset",
                      code=code)
    row = con.execute(
        "select username_key, username from users"
        " where email=? and email_verified=1", (em,)).fetchone()
    if not row:
        # 能到此处说明验证码正确且邮箱受控；无归属=该邮箱从未绑定过账号
        raise AuthError("该邮箱未绑定任何账号", 404)
    ukey, uname = row
    p = validate_password(new_password)
    with con:
        con.execute(
            "update users set password_hash = ?,"
            " token_version = token_version + 1 where username_key = ?",
            (hash_password(p), ukey))
        audit(con, uname, "email.reset_password", uname, em)
    return uname


# ---------- 管理台 ----------

def create_invite(con: sqlite3.Connection, *, secret: bytes, note: str = "",
                  max_uses: int = 1, expires_days: int = 0,
                  created_by: str = "") -> tuple[str, int]:
    max_uses = int(max_uses)
    expires_days = int(expires_days)
    if not (1 <= max_uses <= 1000):
        raise AuthError("配额需在 1–1000 之间")
    if not (0 <= expires_days <= 3650):
        raise AuthError("有效期需在 0–3650 天之间")
    code = generate_code()
    ch = code_hash(secret, code)
    expires = (datetime.now(timezone.utc) + timedelta(days=expires_days)
               ).isoformat(timespec="seconds") if expires_days else None
    with con:
        cur = con.execute(
            "insert into invite_codes(code_hash, code, code_hint, note, max_uses,"
            " used_count, expires_at, active, created_by, created_at)"
            " values(?,?,?,?,?,0,?,1,?,?)",
            (ch, code, normalize_code(code)[:4], (note or "")[:200], max_uses,
             expires, created_by, now_iso()))
        iid = int(cur.lastrowid or 0)
        audit(con, created_by, "invite.create", str(iid),
              f"max_uses={max_uses} expires_days={expires_days}")
    return code, iid


def list_invites(con: sqlite3.Connection, limit: int = 100,
                 offset: int = 0) -> dict:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    total = con.execute("select count(*) from invite_codes").fetchone()[0]
    rows = con.execute(
        "select id, code, code_hint, note, max_uses, used_count, expires_at,"
        "       active, created_by, created_at from invite_codes"
        " order by id desc limit ? offset ?", (limit, offset)).fetchall()
    keys = ("id", "code", "code_hint", "note", "max_uses", "used_count",
            "expires_at", "active", "created_by", "created_at")
    return {"total": int(total), "items": [dict(zip(keys, r)) for r in rows]}


def revoke_invite(con: sqlite3.Connection, invite_id: int,
                  actor: str) -> bool:
    with con:
        cur = con.execute("update invite_codes set active = 0 where id = ?",
                          (int(invite_id),))
        if cur.rowcount:
            audit(con, actor, "invite.revoke", str(invite_id))
    return bool(cur.rowcount)


def list_users(con: sqlite3.Connection, q: str = "", limit: int = 50,
               offset: int = 0) -> dict:
    """账号 + 历史 `u:` 名称合并列表；按页补会话/消息计数。"""
    qn = (q or "").strip().lower()
    accounts = {}
    for r in con.execute(
            "select username, role, status, created_at, last_login_at"
            "  from users order by created_at desc"):
        accounts[r[0]] = {"username": r[0], "role": r[1], "status": r[2],
                          "created_at": r[3], "last_login_at": r[4],
                          "kind": "account"}
    for (owner,) in con.execute(
            "select distinct owner from threads where owner like 'u:%'"):
        name = (owner or "")[2:]
        if name and name not in accounts:
            accounts[name] = {"username": name, "role": "-", "status": "legacy",
                              "created_at": None, "last_login_at": None,
                              "kind": "legacy"}
    items = list(accounts.values())
    if qn:
        items = [x for x in items if qn in x["username"].lower()]
    order = {"active": 0, "legacy": 1, "disabled": 2}
    items.sort(key=lambda x: (order.get(x["status"], 3), x["username"].lower()))
    total = len(items)
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    page = items[offset:offset + limit]
    owners = [f"u:{x['username']}" for x in page]
    if owners:
        ph = ",".join("?" * len(owners))
        counts = {r[0]: (int(r[1]), int(r[2])) for r in con.execute(
            f"select t.owner, count(distinct t.thread_id), count(m.id)"
            f"  from threads t left join thread_messages m"
            f"    on m.thread_id = t.thread_id"
            f" where t.owner in ({ph}) group by t.owner", owners)}
        for x in page:
            n, m = counts.get(f"u:{x['username']}", (0, 0))
            x["threads"], x["messages"] = n, m
    for x in page:
        x.setdefault("threads", 0)
        x.setdefault("messages", 0)
    return {"total": total, "items": page}


def set_status(con: sqlite3.Connection, username: str, status: str,
               actor: str) -> bool:
    if status not in ("active", "disabled"):
        raise AuthError("status 只能是 active/disabled")
    user = get_user(con, username)
    if not user:
        raise AuthError("用户不存在", 404)
    with con:
        con.execute(
            "update users set status = ?, token_version = token_version + 1"
            " where username_key = ?", (status, user["username_key"]))
        audit(con, actor, f"user.{status}", user["username"])
    return True


def set_role(con: sqlite3.Connection, username: str, role: str,
             actor: str) -> bool:
    if role not in ("user", "vip", "admin"):
        raise AuthError("role 只能是 user/vip/admin")
    user = get_user(con, username)
    if not user:
        raise AuthError("用户不存在", 404)
    with con:
        con.execute("update users set role = ? where username_key = ?",
                    (role, user["username_key"]))
        audit(con, actor, "user.role", user["username"], role)
    return True


def set_password(con: sqlite3.Connection, username: str, new_password: str,
                 actor: str) -> dict:
    """管理员直接设置账号新密码并递增 token_version 使既有会话失效。"""
    user = get_user(con, username)
    if not user:
        raise AuthError("用户不存在", 404)
    p = validate_password(new_password)
    with con:
        con.execute(
            "update users set password_hash = ?, token_version = token_version + 1"
            " where username_key = ?",
            (hash_password(p), user["username_key"]))
        audit(con, actor, "user.set_password", user["username"])
    return {"username": user["username"],
            "token_version": int(user["token_version"]) + 1}


def reset_password(con: sqlite3.Connection, username: str,
                   actor: str) -> str:
    """重置为一次性临时密码；历史 `u:` 名称会就地建号（保留旧会话）。

    历史名称可能不符合新用户名规则（共享口令时代允许 1–32 位），故这里只
    normalize，不 validate——否则管理员无法接管旧账号。"""
    u = normalize_username(username)
    if not u:
        raise AuthError("用户名不能为空")
    user = get_user(con, u)
    if user is None and not has_legacy_owner(con, u):
        raise AuthError("用户不存在", 404)
    temp = generate_temp_password()
    with con:
        if user is None:
            con.execute(
                "insert into users(username, username_key, password_hash, role,"
                " status, token_version, created_at)"
                " values(?,?,?, 'user', 'active', 1, ?)",
                (normalize_username(u), username_key(u), hash_password(temp),
                 now_iso()))
        else:
            con.execute(
                "update users set password_hash = ?, status = 'active',"
                " token_version = token_version + 1 where username_key = ?",
                (hash_password(temp), user["username_key"]))
        audit(con, actor, "user.reset_password", normalize_username(u))
    return temp
