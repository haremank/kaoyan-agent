"""年份语义单源（KAOYAN-AUDIT-OPT-20261227-01 S0-c）。

此前「历史最新年 / 计划年 / 历史下界」散落在 38 处字面量里，各写各的回退值，
且 `react_loop.py`、`suggest.py` 把「当前年」写死为 2026——2027 数据落库后即错。

本模块只集中定义**回退默认值**与**从库推导**的入口，不改任何现有回退数值，
保证零行为变化。需要真实年份的调用方一律走 `from_catalog()`，不要再用字面量。

口径：
- HIST_LATEST_FALLBACK  fact_score_line 的最新招生年（当前 2026）
- PLAN_YEAR_FALLBACK    当前招生计划年（fact_plan_2027 表名由 schema 决定，= 2027）
- HISTORY_FLOOR         库内历史下界（当前 2018）
- YEAR_MIN / YEAR_MAX   问题解析允许的年份区间（question_contract 用 2018..2030）
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

HIST_LATEST_FALLBACK = 2026
PLAN_YEAR_FALLBACK = 2027
HISTORY_FLOOR = 2018
YEAR_MIN = 2018
YEAR_MAX = 2030

_WIN_CACHE_LOCK = threading.Lock()
_WIN_CACHE: dict[tuple[str, int, int, int, int], YearWindow] = {}


@dataclass(frozen=True)
class YearWindow:
    """库内实际年份窗口。`hist_hi` = fact_score_line 最大年；`plan_year` = 招生计划年。"""
    hist_hi: int
    plan_year: int
    hist_lo: int

    @property
    def hist_floor(self) -> int:
        return HISTORY_FLOOR


def from_catalog(catalog_uri_or_path: str, *, uri: bool = False) -> YearWindow:
    """从目录库推导年份窗口。任何查询失败都回退到默认值，绝不抛出。

    与 `admission_unit.recommend_units` 内联推导逐字一致，供其它调用方复用。
    """
    hist_hi = HIST_LATEST_FALLBACK
    plan_year = PLAN_YEAR_FALLBACK
    try:
        con = (sqlite3.connect(catalog_uri_or_path, uri=True) if uri
               else sqlite3.connect(catalog_uri_or_path))
        try:
            row = con.execute("SELECT MAX(year) FROM fact_score_line").fetchone()
            if row and row[0] is not None:
                hist_hi = int(row[0])
            row = con.execute("SELECT MAX(year) FROM fact_plan_2027").fetchone()
            if row and row[0] is not None:
                plan_year = int(row[0])
        finally:
            con.close()
    except Exception:
        pass
    return YearWindow(hist_hi=hist_hi, plan_year=plan_year, hist_lo=hist_hi - 2)


def cached_from_catalog(catalog_path: str | Path) -> YearWindow:
    """按 `(path, mtime_ns, size, wal_mtime_ns, wal_size)` 缓存年份窗口推导，避免每请求开库。"""
    p = Path(catalog_path)
    try:
        st = p.stat()
        wal = p.with_name(p.name + "-wal")
        if wal.is_file():
            wst = wal.stat()
            wmt, wsz = int(wst.st_mtime_ns), int(wst.st_size)
        else:
            wmt, wsz = 0, 0
        key = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size), wmt, wsz)
    except OSError:
        return YearWindow(
            hist_hi=HIST_LATEST_FALLBACK,
            plan_year=PLAN_YEAR_FALLBACK,
            hist_lo=HIST_LATEST_FALLBACK - 2,
        )
    with _WIN_CACHE_LOCK:
        hit = _WIN_CACHE.get(key)
    if hit is not None:
        return hit
    from urllib.parse import quote
    win = from_catalog(f"file:{quote(p.as_posix(), safe='/:')}?mode=ro", uri=True)
    with _WIN_CACHE_LOCK:
        if len(_WIN_CACHE) > 8:
            _WIN_CACHE.clear()
        _WIN_CACHE[key] = win
    return win
