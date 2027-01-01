#!/usr/bin/env python3
"""Cross-language contract drift gate (zero external deps)."""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LUA_SRC = ROOT / "contracts" / "redis" / "sliding_window.lua"
LUA_JAVA = ROOT / "kaoyan-backend-java" / "src" / "main" / "resources" / "redis" / "sliding_window.lua"
README = ROOT / "contracts" / "README.md"

REQUIRED_README_TOKENS = (
    '"aud": "kaoyan-api"',
    '"token_use": "access"',
    "auth:revoked:sid:{uid}:{sid}",
    "channel:feed:publish",
    "redis-auth",
    "redis-cache",
    "user_memory_fts",
    "user_memory_vec",
    "user_memory_history",
    "shares",
)

LEAK_PATTERNS = (
    ("domain", re.compile(r"haremank\.com", re.I)),
    ("tailnet", re.compile(r"\.ts\.net\b", re.I)),
    ("cgnat_ip", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[0-1]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
)


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> int:
    errors: list[str] = []
    if not LUA_SRC.is_file() or not LUA_JAVA.is_file():
        errors.append("missing sliding_window.lua source or java resource copy")
    else:
        h1, h2 = sha256(LUA_SRC), sha256(LUA_JAVA)
        if h1 != h2:
            errors.append(f"LUA_DRIFT: contracts={h1[:12]} != java={h2[:12]}")
        lua_txt = LUA_SRC.read_text(encoding="utf-8")
        if "if ttl == -1 then" not in lua_txt:
            errors.append("LUA_MISSING_TTL_HEAL: expected ttl == -1 EXPIRE guard in sliding_window.lua")

    if not README.is_file():
        errors.append("missing contracts/README.md")
    else:
        txt = README.read_text(encoding="utf-8")
        for tok in REQUIRED_README_TOKENS:
            if tok not in txt:
                errors.append(f"README_MISSING_CONTRACT_TOKEN: {tok}")

    for p in sorted((ROOT / "contracts").rglob("*")):
        if not p.is_file() or p.suffix.lower() not in {".md", ".lua", ".json", ".yaml", ".yml", ".py"}:
            continue
        content = p.read_text(encoding="utf-8", errors="ignore")
        for name, rx in LEAK_PATTERNS:
            if p.name == "check_contracts_sync.py":
                continue
            if rx.search(content):
                errors.append(f"CONTRACTS_LEAK[{name}]: {p.relative_to(ROOT).as_posix()}")

    if errors:
        for e in errors:
            print(f"CONTRACT_FAIL: {e}", file=sys.stderr)
        return 1
    print(f"CONTRACTS_SYNC_OK lua_sha={sha256(LUA_SRC)[:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
