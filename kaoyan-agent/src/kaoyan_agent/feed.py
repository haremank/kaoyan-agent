# -*- coding: utf-8 -*-
"""W5a：订阅视角 feed 匹配引擎（PLAN-KAOYAN-W5A-20261129-01）。

纯函数、不碰数据库——只吃 feed_items/subscriptions 的行字典，做
(school, major_code, year, topic) 前缀匹配 + since 过滤。数据全部来自
本仓 runtime.db，不外传（方案 §2 铁律①）。

匹配语义（订阅字段空 = 不限/通配）：
- sub.school 非空 → feed.school 必须相等；
- sub.major_code 非空 → feed.major_code 必须相等；
- sub.year != 0 → feed.year 必须相等；
- sub.topic 非空 → feed.topic 包含该关键词（话题模糊匹配）。
subscription.kind 与 feed.kind 是不同维度（订阅类型 vs 事件类型），不参与匹配。
"""
from __future__ import annotations

from datetime import date, datetime, timezone


def _today_utc() -> str:
    """与 created_at 写入同源（datetime.now(timezone.utc)）——UTC+8 本地
    00:00–08:00 的 feed 其 UTC 日期是前一日，用本地 date.today() 会漏 8 小时。"""
    return datetime.now(timezone.utc).date().isoformat()


def match_feed(feed_rows: list[dict], sub_rows: list[dict],
               since: str | None = None, today_only: bool = False,
               limit: int = 100) -> list[dict]:
    """返回订阅视角动态流（created_at DESC、去重、限 limit）。"""
    subs = [s for s in sub_rows if any([
        (s.get("school") or ""), (s.get("major_code") or ""),
        (s.get("year") or 0), (s.get("topic") or ""),
    ])]
    if not subs:
        return []
    out: dict[int, dict] = {}
    for f in feed_rows:
        created = str(f.get("created_at") or "")
        if since and created <= since:
            continue
        if today_only and not created.startswith(_today_utc()):
            continue
        for s in subs:
            if _matches(f, s):
                out[f["id"]] = f
                break
    return sorted(out.values(), key=lambda r: str(r.get("created_at") or ""),
                  reverse=True)[:limit]


def _matches(f: dict, s: dict) -> bool:
    school = s.get("school") or ""
    major = s.get("major_code") or ""
    year = s.get("year") or 0
    topic = s.get("topic") or ""
    if school and (f.get("school") or "") != school:
        return False
    if major and (f.get("major_code") or "") != major:
        return False
    if year and (f.get("year") or 0) != year:
        return False
    if topic and topic not in (f.get("topic") or ""):
        return False
    return True


def today_feed(feed_rows: list[dict], limit: int = 20) -> list[dict]:
    """「今日发现」默认流：不看订阅，取今日 feed（created_at DESC）。"""
    today = _today_utc()
    rows = [f for f in feed_rows if str(f.get("created_at") or "").startswith(today)]
    return sorted(rows, key=lambda r: str(r.get("created_at") or ""),
                  reverse=True)[:limit]
