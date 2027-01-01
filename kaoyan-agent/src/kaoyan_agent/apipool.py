# -*- coding: utf-8 -*-
"""R45 上游 API 池：加密存储、掩码展示、加载与健康记录。

- Key 用 `KAUYAN_SECRET` 派生 Fernet 加密后落库；列表/日志永不返回明文。
- `load_channels` 供 `llm.ChannelRouter` 每 10 秒刷新一次；禁用通道直接跳过。
- 环境变量里的主/备通道仍由 `llm.py` 追加为兜底，池为空时行为不变。
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

import httpx

from . import auth

log = logging.getLogger(__name__)
from .config import DEFAULT_DB as _DEFAULT_DB, resolve_runtime_db  # A1/OPT-20261123-01A 单源


def db_path(path: str | Path | None = None) -> Path:
    return resolve_runtime_db(Path(path) if path else None)
_TTL = 10.0
_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, list[dict]]] = {}


class PoolError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=10)
    con.execute("PRAGMA busy_timeout=5000")
    con.row_factory = sqlite3.Row
    return con


def _secret() -> bytes:
    raw = (os.environ.get("KAUYAN_SECRET") or "").strip()
    if not raw:
        raise PoolError("未配置 KAUYAN_SECRET，无法加密/解密 API Key", 503)
    return raw.encode()


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        raise PoolError("未安装 cryptography，API 池不可用", 503)
    key = base64.urlsafe_b64encode(
        hashlib.sha256(b"kaoyan-api-pool-v1|" + _secret()).digest())
    return Fernet(key)


def encrypt_key(key: str) -> str:
    return "v1:" + _fernet().encrypt((key or "").encode()).decode()


def decrypt_key(token: str) -> str:
    if not (token or "").startswith("v1:"):
        raise PoolError("不支持的密钥格式", 500)
    try:
        from cryptography.fernet import InvalidToken
        return _fernet().decrypt(token[3:].encode()).decode()
    except PoolError:
        raise
    except InvalidToken:
        raise PoolError("密钥无法解密（KAUYAN_SECRET 可能已变更）", 500)
    except Exception as e:                       # 不把密文/Key 带进错误
        raise PoolError(f"密钥解密失败：{type(e).__name__}", 500)


def mask_key(key: str) -> str:
    k = key or ""
    return "••••" + (k[-4:] if len(k) >= 12 else "")


def _validate(name: str, base_url: str, model: str, api_key: str,
              priority, weight) -> dict:
    n = (name or "").strip()
    if not (1 <= len(n) <= 40):
        raise PoolError("通道名需 1–40 字")
    url = (base_url or "").strip().rstrip("/")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise PoolError("base_url 必须是 http(s) 地址")
    if len(url) > 500:
        raise PoolError("base_url 过长")
    m = (model or "").strip()
    if not (1 <= len(m) <= 100):
        raise PoolError("模型名需 1–100 字")
    k = (api_key or "").strip()
    if not (1 <= len(k) <= 500):
        raise PoolError("API Key 需 1–500 字")
    try:
        pri = int(priority)
        wei = int(weight)
    except (TypeError, ValueError):
        raise PoolError("优先级/权重必须是整数")
    if not (1 <= pri <= 10000):
        raise PoolError("优先级需在 1–10000")
    if not (1 <= wei <= 20):
        raise PoolError("权重需在 1–20")
    return {"name": n, "base_url": url, "model": m, "api_key": k,
            "priority": pri, "weight": wei}


def _row_dict(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    return {"id": int(r["id"]), "name": r["name"], "base_url": r["base_url"],
            "model": r["model"], "key_hint": r["key_hint"],
            "enabled": int(r["enabled"]), "priority": int(r["priority"]),
            "weight": int(r["weight"]), "note": r["note"] or "",
            "created_at": r["created_at"], "updated_at": r["updated_at"],
            "last_ok_at": r["last_ok_at"], "last_error": r["last_error"] or "",
            "fail_count": int(r["fail_count"]), "source": "db",
            "editable": True}


def env_channels() -> list[dict]:
    out = []
    for idx, (prefix, default) in enumerate((
            ("KAUYAN_LLM_PRIMARY", "gemini-4-argon"),
            ("KAUYAN_LLM_BACKUP", "glm-5.3-flash"))):
        url = (os.environ.get(f"{prefix}_URL") or "").strip()
        if not url:
            continue
        out.append({
            "id": None,
            "name": (os.environ.get(f"{prefix}_NAME") or prefix.lower()),
            "base_url": url.rstrip("/"),
            "model": (os.environ.get(f"{prefix}_MODEL") or default),
            "key_hint": "环境变量", "enabled": 1,
            "priority": 1000 + idx * 10, "weight": 1,
            "note": "环境变量兜底", "created_at": None, "updated_at": None,
            "last_ok_at": None, "last_error": "", "fail_count": 0,
            "source": "env", "editable": False,
        })
    return out


def list_all(path: str | Path | None = None) -> list[dict]:
    p = db_path(path)
    rows = []
    if p.is_file():
        con = _connect(p)
        try:
            rows = [_row_dict(r) for r in con.execute(
                "select * from api_channels order by priority, weight desc, id")]
        except sqlite3.OperationalError:
            rows = []
        finally:
            con.close()
    return rows + env_channels()


def get_channel(channel_id: int,
                path: str | Path | None = None) -> dict | None:
    p = db_path(path)
    if not p.is_file():
        return None
    con = _connect(p)
    try:
        return _row_dict(con.execute(
            "select * from api_channels where id = ?",
            (int(channel_id),)).fetchone())
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()


def create_channel(path: str | Path | None, *, name: str, base_url: str,
                   model: str, api_key: str, priority: int = 100,
                   weight: int = 1, enabled: bool = True, note: str = "",
                   actor: str = "") -> dict:
    v = _validate(name, base_url, model, api_key, priority, weight)
    enc = encrypt_key(v["api_key"])
    hint = mask_key(v["api_key"])
    p = db_path(path)
    con = _connect(p)
    try:
        now = auth.now_iso()
        with con:
            try:
                cur = con.execute(
                    "insert into api_channels(name, base_url, model, key_enc,"
                    " key_hint, enabled, priority, weight, note, created_at,"
                    " updated_at) values(?,?,?,?,?,?,?,?,?,?,?)",
                    (v["name"], v["base_url"], v["model"], enc, hint,
                     1 if enabled else 0, v["priority"], v["weight"],
                     (note or "")[:200], now, now))
            except sqlite3.IntegrityError:
                raise PoolError("通道名已存在", 409)
            cid = int(cur.lastrowid or 0)
            auth.audit(con, actor, "apipool.create", str(cid),
                       f"{v['name']} {v['base_url']} {v['model']}")
        invalidate()
        return get_channel(cid, p) or {}
    finally:
        con.close()


def update_channel(path: str | Path | None, channel_id: int, *,
                   actor: str = "", **fields) -> dict:
    cur = get_channel(channel_id, path)
    if cur is None:
        raise PoolError("通道不存在", 404)
    sets, vals = [], []
    if fields.get("name") is not None:
        name = str(fields["name"]).strip()
        if not (1 <= len(name) <= 40):
            raise PoolError("通道名需 1–40 字")
        sets.append("name = ?")
        vals.append(name)
    if fields.get("base_url") is not None:
        url = str(fields["base_url"]).strip().rstrip("/")
        if not (url.startswith("http://") or url.startswith("https://")):
            raise PoolError("base_url 必须是 http(s) 地址")
        sets.append("base_url = ?")
        vals.append(url)
    if fields.get("model") is not None:
        model = str(fields["model"]).strip()
        if not (1 <= len(model) <= 100):
            raise PoolError("模型名需 1–100 字")
        sets.append("model = ?")
        vals.append(model)
    if fields.get("api_key"):
        raw = str(fields["api_key"]).strip()
        if not (1 <= len(raw) <= 500):
            raise PoolError("API Key 需 1–500 字")
        sets += ["key_enc = ?", "key_hint = ?"]
        vals += [encrypt_key(raw), mask_key(raw)]
    if fields.get("priority") is not None:
        sets.append("priority = ?")
        vals.append(_validate_int(fields["priority"], "优先级", 1, 10000))
    if fields.get("weight") is not None:
        sets.append("weight = ?")
        vals.append(_validate_int(fields["weight"], "权重", 1, 20))
    if fields.get("enabled") is not None:
        sets.append("enabled = ?")
        vals.append(1 if str(fields["enabled"]).lower() in
                    ("1", "true", "on", "yes") else 0)
    if fields.get("note") is not None:
        sets.append("note = ?")
        vals.append(str(fields["note"])[:200])
    if not sets:
        raise PoolError("没有可更新的字段")
    sets.append("updated_at = ?")
    vals.append(auth.now_iso())
    p = db_path(path)
    con = _connect(p)
    try:
        with con:
            try:
                con.execute(f"update api_channels set {', '.join(sets)}"
                            f" where id = ?", vals + [int(channel_id)])
            except sqlite3.IntegrityError:
                raise PoolError("通道名已存在", 409)
            auth.audit(con, actor, "apipool.update", str(channel_id),
                       ",".join(s.split(" = ")[0] for s in sets))
    finally:
        con.close()
    invalidate()
    return get_channel(channel_id, p) or {}


def delete_channel(path: str | Path | None, channel_id: int,
                   actor: str = "") -> bool:
    p = db_path(path)
    con = _connect(p)
    try:
        with con:
            row = con.execute("select name from api_channels where id = ?",
                              (int(channel_id),)).fetchone()
            if not row:
                return False
            con.execute("delete from api_channels where id = ?",
                        (int(channel_id),))
            auth.audit(con, actor, "apipool.delete", str(channel_id), row[0])
    finally:
        con.close()
    invalidate()
    return True


def _validate_int(value, label: str, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise PoolError(f"{label}必须是整数")
    if not (lo <= n <= hi):
        raise PoolError(f"{label}需在 {lo}–{hi}")
    return n


def load_channels(path: str | Path | None = None) -> list[dict]:
    """启用中的池通道（已解密）；10s 缓存。失败时返回空，由环境通道兜底。"""
    if (os.environ.get("KAUYAN_API_POOL", "1") or "1").strip().lower() \
            in ("0", "false", "off", "no"):
        return []
    p = db_path(path)
    key = str(p)
    now = time.monotonic()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < _TTL:
            return hit[1]
    out: list[dict] = []
    if p.is_file():
        con = _connect(p)
        try:
            for r in con.execute(
                    "select * from api_channels where enabled = 1"
                    " order by priority, weight desc, id"):
                try:
                    key_plain = decrypt_key(r["key_enc"])
                except PoolError as e:
                    log.warning("API 池通道 %s 密钥不可用：%s", r["name"],
                                e.message)
                    continue
                out.append({"id": int(r["id"]), "name": r["name"],
                            "url": r["base_url"].rstrip("/"),
                            "key": key_plain, "model": r["model"],
                            "priority": int(r["priority"]),
                            "weight": int(r["weight"]), "source": "db"})
        except sqlite3.OperationalError:
            out = []
        finally:
            con.close()
    with _LOCK:
        _CACHE[key] = (now, out)
    return out


def invalidate(path: str | Path | None = None) -> None:
    with _LOCK:
        if path is None:
            _CACHE.clear()
        else:
            _CACHE.pop(str(db_path(path)), None)


def record_health(channel_id: int | None, ok: bool, error: str = "",
                  path: str | Path | None = None) -> None:
    if not channel_id:
        return
    p = db_path(path)
    if not p.is_file():
        return
    try:
        con = _connect(p)
        try:
            with con:
                if ok:
                    con.execute(
                        "update api_channels set fail_count = 0,"
                        " last_ok_at = ?, last_error = '' where id = ?",
                        (auth.now_iso(), int(channel_id)))
                else:
                    con.execute(
                        "update api_channels set fail_count = fail_count + 1,"
                        " last_error = ? where id = ?",
                        ((error or "")[:300], int(channel_id)))
        finally:
            con.close()
    except sqlite3.Error as e:
        log.warning("API 池健康状态写入失败：%s", e)


def test_channel(channel_id: int,
                 path: str | Path | None = None) -> dict:
    """用 1 个 token 的真实请求探测通道；不返回 Key。"""
    cur = get_channel(channel_id, path)
    if cur is None:
        raise PoolError("通道不存在", 404)
    p = db_path(path)
    con = _connect(p)
    try:
        row = con.execute("select key_enc from api_channels where id = ?",
                          (int(channel_id),)).fetchone()
    finally:
        con.close()
    if row is None:
        raise PoolError("通道不存在", 404)
    key = decrypt_key(row["key_enc"])
    t0 = time.monotonic()
    try:
        r = httpx.post(
            f"{cur['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": cur["model"],
                  "messages": [{"role": "user", "content": "ping"}],
                  "max_tokens": 1, "stream": False},
            timeout=httpx.Timeout(10, connect=3.0), trust_env=False)
        ms = int((time.monotonic() - t0) * 1000)
        if r.status_code != 200:
            err = (r.text or "")[:200]
            if key:
                err = err.replace(key, "***")
            return {"ok": False, "status": r.status_code, "latency_ms": ms,
                    "error": err}
        return {"ok": True, "status": 200, "latency_ms": ms, "error": ""}
    except httpx.HTTPError as e:
        ms = int((time.monotonic() - t0) * 1000)
        return {"ok": False, "status": 0, "latency_ms": ms,
                "error": f"{type(e).__name__}: {e}"[:200]}
