"""Phase 0 cross-language DI contracts (opt-in; zero impact on existing live path).

Provides:
- `AuthVerifier` / `RateLimiter` Protocols so pytest & future Redis/JWKS migrations
  don't depend on brittle module-level `monkeypatch.setattr` hacks.
- `load_sliding_window_lua()` pointing to the single-source `contracts/redis/sliding_window.lua`.
"""
from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class AuthVerifier(Protocol):
    def verify(self, token: str) -> tuple[str, int] | None: ...


@runtime_checkable
class RateLimiter(Protocol):
    def check_and_consume(self, scope: str, ident: str, min_limit: int, day_limit: int) -> dict: ...


def sliding_window_lua_path() -> Path:
    """Resolve the single-source Redis Lua sliding window script (env override -> monorepo -> deployed fallback)."""
    import os

    env_path = (os.environ.get("KAUYAN_SLIDING_WINDOW_LUA") or "").strip()
    if env_path:
        return Path(env_path)
    here = Path(__file__).resolve()
    candidates = [
        here.parents[idx] / "contracts" / "redis" / "sliding_window.lua"
        for idx in (3, 2)
        if len(here.parents) > idx
    ]
    for p in candidates:
        if p.is_file():
            return p
    return candidates[0] if candidates else Path("contracts/redis/sliding_window.lua")


def load_sliding_window_lua() -> str:
    return sliding_window_lua_path().read_text(encoding="utf-8")
