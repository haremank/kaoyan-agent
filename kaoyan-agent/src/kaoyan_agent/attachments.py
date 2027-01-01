# -*- coding: utf-8 -*-
"""R33：用户上传图片的收口（魔数嗅探 + 尺寸上限 + data URL 生成）。

只做「校验 + 转 data URL」两件事：模型侧不用改（`llm.py:102` 把 messages 原样
透传给 OpenAI 兼容 `/chat/completions`，多模态只需上层组装 content parts），
持久化由 `api.py` 的 `thread_images` 表负责。

安全取舍：类型判定**只看魔数**，不信任上传头里的 content-type / 文件名后缀
（两者都可伪造）；文案里不含任何内部路径，可直接透给用户。
"""
from __future__ import annotations

import base64

ALLOWED = ("image/png", "image/jpeg", "image/webp")
MAX_BYTES = 1_500_000        # 单张 1.5MB（前端上传前已压到最长边 ≤1280 / JPEG q0.82）
MAX_PER_MSG = 2              # 单条消息最多 2 张（收敛 prompt 预算与滥用面）


class AttachmentError(ValueError):
    """上传被拒；文案面向用户，故不含内部细节。"""


def sniff_mime(raw: bytes) -> str | None:
    """按魔数判类型（PNG / JPEG / WebP），否则 None。"""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_image(raw: bytes, declared: str | None = None) -> tuple[str, str]:
    """→ (mime, data_url)。不合法抛 AttachmentError。`declared` 仅用于日志/扩展，
    判定一律以魔数为准（浏览器给的 content-type 不可信）。"""
    if not raw:
        raise AttachmentError("图片是空的")
    if len(raw) > MAX_BYTES:
        raise AttachmentError(f"图片太大（上限 {MAX_BYTES // 1024} KB，请压缩后重试）")
    mime = sniff_mime(raw)
    if mime is None or mime not in ALLOWED:
        raise AttachmentError("只支持 PNG / JPEG / WebP 图片")
    return mime, to_data_url(raw, mime)


def to_data_url(raw: bytes, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def split_data_url(data_url: str) -> tuple[str, str]:
    """data URL → (mime, 纯 base64)，供落库用；格式不对抛 AttachmentError。"""
    if (not isinstance(data_url, str) or not data_url.startswith("data:image/")
            or ";base64," not in data_url):
        raise AttachmentError("图片格式不正确")
    head, _, b64 = data_url.partition(";base64,")
    return head[len("data:"):], b64

