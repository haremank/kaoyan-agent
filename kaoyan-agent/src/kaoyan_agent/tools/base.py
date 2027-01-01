"""工具注册表基础设施（避免 __init__ 与实现的循环导入）。"""
from __future__ import annotations

from typing import Any

TOOL_REGISTRY: dict[str, Any] = {}


def register(name: str):
    def deco(fn):
        TOOL_REGISTRY[name] = fn
        return fn
    return deco
