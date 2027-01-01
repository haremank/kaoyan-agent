# -*- coding: utf-8 -*-
"""W5d：资产表外置（PLAN-KAOYAN-W5D-20261129-01）。

设计红线（v4.2 §5 裁定）：
- **BLOB 禁入 runtime.db**——litestream 只复制 runtime.db（<5MB），2MB BLOB
  累积会把 ltx-replica 撑大 33–84GB 并阻塞 checkpoint；assets 表只存元数据，
  本体落 `data/assets/YYYYMM/<id>.bin`（`.tmp` → `os.replace` 原子落盘）。
- **随机 ID**（`a:<32hex>`）——不用内容寻址：两名用户生成同一份对比表若
  同 sha 主键会冲突/覆盖 owner 造成越权；随机 ID 下同内容=多行、各归各 owner。
- 读取协议见 api.py `GET /api/assets/{aid}`（复刻 R58E attach 守卫）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from .config import _ROOT

KINDS = ("table", "report", "image", "chart")
# S2（安全审计）：mime 白名单——拒绝 text/html、application/javascript、
# image/svg+xml 等内容混淆/存储型 XSS 载体；非白名单回落 octet-stream。
MIME_ALLOWED = ("text/plain", "text/markdown", "application/json",
                "application/octet-stream", "image/png", "image/jpeg", "image/webp")
MAX_BYTES = 2_000_000          # 单条应用层上限 2MB（v4.1 P2-1）
SUMMARY_MAX = 200
DEFAULT_TTL_DAYS = 90          # 30–90 天；有分享引用者豁免（purge 时排除）
_ID_RE = re.compile(r"^a:[0-9a-f]{32}$")


class AssetError(ValueError):
    """资产写入/读取失败；文案面向用户，不含内部路径。"""


def assets_root(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("KAUYAN_ASSETS_DIR")
                or (_ROOT / "data" / "assets"))


def new_id() -> str:
    return "a:" + uuid.uuid4().hex


def _ym() -> str:
    return date.today().strftime("%Y%m")


def _relpath(aid: str) -> str:
    # 相对 assets_root（KAUYAN_ASSETS_DIR / data/assets），不再带 assets/ 前缀
    return f"{_ym()}/{aid[2:]}.bin"


def write_asset(con, *, owner: str | None, thread_id: str | None, msg_id: int | None,
                kind: str, mime: str, payload: bytes, summary: str,
                meta: dict | None = None, ttl_days: int = DEFAULT_TTL_DAYS,
                env: dict | None = None) -> dict:
    """落盘本体 + 写 assets 元数据行，返回资产描述 dict（供消息体标记）。"""
    if kind not in KINDS:
        raise AssetError("资产类型不支持")
    # S2：写入端 mime 白名单（拒绝 text/html/javascript/svg+xml）
    if mime not in MIME_ALLOWED:
        raise AssetError("资产 MIME 类型不支持")
    if not isinstance(payload, (bytes, bytearray)) or not payload:
        raise AssetError("资产内容为空")
    if len(payload) > MAX_BYTES:
        raise AssetError("资产超过单条 2MB 上限")
    aid = new_id()
    root = assets_root(env)
    rel = _relpath(aid)                 # C5：_ym() 只算一次，元数据与落盘同月
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".bin.tmp")
    try:
        tmp.write_bytes(payload)
        os.replace(tmp, target)          # 原子落盘，避免半截文件
    finally:
        if tmp.exists():
            tmp.unlink()
    now = datetime.now().isoformat(timespec="seconds")
    expires = (datetime.now() + timedelta(days=max(0, ttl_days))).isoformat(
        timespec="seconds") if ttl_days > 0 else None
    try:
        con.execute(
            "INSERT INTO assets(id,owner,thread_id,msg_id,kind,mime,size_bytes,"
            " sha256,summary,meta_json,storage_relpath,expires_at,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, owner, thread_id, msg_id, kind, mime, len(payload),
             hashlib.sha256(payload).hexdigest(), str(summary)[:SUMMARY_MAX],
             json.dumps(meta or {}, ensure_ascii=False), rel, expires, now))
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return {"id": aid, "kind": kind, "summary": str(summary)[:SUMMARY_MAX],
            "size_bytes": len(payload)}


def read_asset(con, aid: str, env: dict | None = None) -> tuple[dict, bytes] | None:
    """读元数据+本体；ID 非法/文件缺失/**已过期**返回 None（端点统一 404，
    防存在性探测）。小修B（PLAN-W5-REMAINING-20261130-01）：过期视同不存在，
    与 purge_expired 同口径——expires_at 与比较基准均为本地时间字符串（同款
    零填充 ISO 格式，字典序=时间序），`expires_at <= now` 即过期；NULL 永不过期。"""
    if not _ID_RE.fullmatch(aid or ""):
        return None
    row = con.execute(
        "SELECT owner,thread_id,kind,mime,size_bytes,sha256,summary,"
        " meta_json,storage_relpath,expires_at,created_at FROM assets WHERE id=?",
        (aid,)).fetchone()
    if not row:
        return None
    # 小修B：过期判定在读端生效（purge 同口径 <=；写端亦为 datetime.now() 本地串）
    if row[9] is not None and row[9] <= datetime.now().isoformat(timespec="seconds"):
        return None
    root = assets_root(env).resolve()
    p = (root / row[8]).resolve()
    if not p.is_relative_to(root):
        return None
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    if len(raw) != row[4] or hashlib.sha256(raw).hexdigest() != row[5]:
        return None                    # 本体被篡改/截断 → 视为不存在
    meta = {"owner": row[0], "thread_id": row[1], "kind": row[2], "mime": row[3],
            "size_bytes": row[4], "sha256": row[5], "summary": row[6],
            "meta_json": row[7], "storage_relpath": row[8],
            "expires_at": row[9], "created_at": row[10]}
    return meta, raw


def purge_expired(con, *, keep_shared_ids: set[str] | None = None,
                  env: dict | None = None, now: str | None = None) -> list[str]:
    """清理过期资产（有分享引用者豁免），返回被删 id 列表。"""
    now = now or datetime.now().isoformat(timespec="seconds")
    keep = keep_shared_ids or set()
    rows = con.execute(
        "SELECT id, storage_relpath FROM assets"
        " WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,)).fetchall()
    removed = []
    for aid, rel in rows:
        if aid in keep:
            continue
        try:
            (assets_root(env) / rel).unlink(missing_ok=True)
        except OSError:
            continue
        con.execute("DELETE FROM assets WHERE id=?", (aid,))
        removed.append(aid)
    return removed


def delete_by_threads(con, thread_ids: list[str], *, env: dict | None = None) -> int:
    """级联清理指定会话名下的资产元数据与磁盘文件，忽略不存在的表/文件。"""
    tids = [str(t) for t in thread_ids if t]
    if not tids:
        return 0
    placeholders = ",".join("?" for _ in tids)
    try:
        rows = con.execute(
            f"SELECT id, storage_relpath FROM assets WHERE thread_id IN ({placeholders})",
            tids,
        ).fetchall()
    except Exception:
        return 0
    root = assets_root(env).resolve()
    removed = 0
    for aid, rel in rows:
        try:
            p = (root / str(rel or "")).resolve()
            if p.is_relative_to(root):
                p.unlink(missing_ok=True)
        except OSError:
            pass
        con.execute("DELETE FROM assets WHERE id=?", (aid,))
        removed += 1
    return removed

