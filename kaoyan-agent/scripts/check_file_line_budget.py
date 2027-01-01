#!/usr/bin/env python3
"""CI line-budget ratchet for `src/kaoyan_agent/`.

Prevents grandfathered monoliths from growing and enforces <= 600 LOC on all new modules.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / "src" / "kaoyan_agent"
DEFAULT_MAX_LINES = 600

# Grandfathered ceiling (actual line counts as of 2027-01-01, strictly non-increasing ratchet).
LEGACY_CEILINGS: dict[str, int] = {
    "graph_info.py": 3897,
    "graph.py": 2797,
    "tools/rag_engine.py": 2786,
    "api.py": 2132,
    "forecast/backtest.py": 2128,
    "ephemeral_state.py": 1786,
    "crawl_monitor.py": 1549,
    "memory_service.py": 1538,
    "limits.py": 1508,
    "tools/db_faceted.py": 1411,
    "routers/social.py": 1396,
    "llm.py": 1332,
    "tools/db_catalog.py": 1253,
    "routers/admin_w5.py": 1117,
    "admin.py": 1096,
    "tools/web.py": 1066,
    "graph_recommend.py": 1031,
    "routers/read.py": 1024,
    "tools/db_compare.py": 979,
    "forecast/contract.py": 892,
    "tools/search_pool.py": 880,
    "graph_planner.py": 872,
    "auth.py": 853,
    "routers/ask.py": 799,
    "tools/fts.py": 769,
    "memory_recall.py": 727,
    "forecast/snapshot.py": 726,
    "forecast/query.py": 695,
    "mcp_server.py": 652,
    "tools/db_conn.py": 630,
    "datahub.py": 623,
    "slo_guard.py": 616,
}


def check_budgets(pkg_dir: Path = PKG_DIR, *, max_new: int = DEFAULT_MAX_LINES) -> list[str]:
    violations: list[str] = []
    for path in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in path.parts or path.name == "__init__.py":
            continue
        rel = path.relative_to(pkg_dir).as_posix()
        n_lines = len(path.read_text(encoding="utf-8").splitlines())
        limit = LEGACY_CEILINGS.get(rel, max_new)
        if n_lines > limit:
            violations.append(f"{rel}: {n_lines} lines > budget {limit}")
    return violations


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pkg-dir", type=Path, default=PKG_DIR)
    ap.add_argument("--max-new", type=int, default=DEFAULT_MAX_LINES)
    args = ap.parse_args()
    violations = check_budgets(args.pkg_dir.resolve(), max_new=args.max_new)
    if violations:
        for v in violations:
            print(f"LINE_BUDGET_FAIL: {v}", file=sys.stderr)
        return 1
    checked = sum(1 for p in args.pkg_dir.rglob("*.py") if "__pycache__" not in p.parts and p.name != "__init__.py")
    print(f"LINE_BUDGET_OK checked={checked} max_new={args.max_new} legacy_ratchets={len(LEGACY_CEILINGS)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
