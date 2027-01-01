"""T008: staleness gate + 禁止跨年补位（确定性规则，无 LLM）。

规则（v3.4 时效门槛，Phase 0 即生效）：
- 目标年份无行 → 硬输出"未发布"，禁止跨年补位（哪怕相邻年有完美数据）；
- 核验日期 >30 天 → 强制降级 A3（数据滞后披露，不下架）。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

STALE_DAYS = 30
GRADE_DOWNGRADE = "A3"


def _today_tz8() -> date:
    """统一使用 UTC+8 日历日（与 ops_metrics / slo_guard 口径一致）。"""
    return (datetime.now(timezone.utc) + timedelta(hours=8)).date()


def _parse_checked_at(checked_at: str | None) -> date | None:
    if not checked_at:
        return None
    try:
        return datetime.strptime(checked_at[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def published_for_year(rows: list[dict], year: int) -> bool:
    """目标年份是否有库内行——无行即未发布，调用方不得用其他年份行补位。"""
    return any(r.get("year") == year for r in rows)


def staleness_of(row: dict, as_of: date | None = None) -> dict:
    as_of = as_of or _today_tz8()
    d = _parse_checked_at(row.get("citation", {}).get("checked_at")
                          or row.get("checked_at"))
    if d is None:
        return {"stale": True, "days": None, "downgrade": GRADE_DOWNGRADE,
                "reason": "无核验日期，按最严处理"}
    days = (as_of - d).days
    raw_year = row.get("year")
    try:
        ry = int(raw_year) if raw_year is not None else None
    except (TypeError, ValueError):
        ry = None
    # 历史封存年度（早于当前年份）且具备有效核验日期时，不因静态发版间隔超 30 天集体误降级 A3；
    # 仅当年/未来/计划或缺失核验日期的动态行受 30 天阈值约束。
    if ry is not None and ry < as_of.year:
        grade = str((row.get("citation") or {}).get("grade") or row.get("value_status") or "")
        if "网" not in grade and "计划" not in grade:
            return {"stale": False, "days": days, "downgrade": None,
                    "reason": None, "archived": True}
    return {"stale": days > STALE_DAYS, "days": days,
            "downgrade": GRADE_DOWNGRADE if days > STALE_DAYS else None,
            "reason": f"核验于 {days} 天前" if days > STALE_DAYS else None}


def gate(rows: list[dict], year: int, as_of: date | None = None) -> dict:
    """综合门：published=False → 文案"未发布"；published=True → 逐行 staleness。"""
    if not published_for_year(rows, year):
        return {"published": False, "message": f"{year} 年数据未发布（禁止跨年补位）",
                "stale_rows": [], "downgraded": False}
    marks = [staleness_of(r, as_of) for r in rows if r.get("year") == year]
    downgraded = any(m["stale"] for m in marks)
    return {"published": True, "message": None, "stale_rows": marks,
            "downgraded": downgraded}
