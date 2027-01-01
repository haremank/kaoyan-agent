"""运营观测写入方（PLAN-KAOYAN-W2SCHEMA-20261129-01）——unanswered_events /
ask_metrics_daily / 热点榜只读查询。全部 fail-open：观测失败绝不影响问答主链路。

隐私红线：只记脱敏业务槽位与归因——不存 owner/IP/原文，q_hash=sha256(norm)[:16]
仅用于日内去重，q_head 截断前 60 字。
热点榜日期窗口由 Python 计算（UTC+8 日字符串 + 参数化 SQL）——不用
date('now','+N days')，根绝方案 v2 §1.A 的窗口方向 bug（审核实证）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

_log = logging.getLogger("kaoyan.ops")

LAT_BUCKETS = (("le_1s", 1.0), ("le_3s", 3.0), ("le_5s", 5.0), ("le_10s", 10.0))

# 单价表（分/千 token：[prompt, completion]）——仅看板视图层折算用，不回写账本
# （cost_ledger_daily.est_cost_fen 保持写入时值）。默认无单价：诚实标 unpriced，
# 不编造数字。env KAUYAN_PRICE_TABLE（JSON：model→[p,c]）可覆盖。
_DEFAULT_PRICE_TABLE: dict[str, tuple[float, float]] = {}


def price_table() -> dict[str, tuple[float, float]]:
    raw = os.environ.get("KAUYAN_PRICE_TABLE")
    if not raw:
        return dict(_DEFAULT_PRICE_TABLE)
    try:
        d = json.loads(raw)
        return {str(k): (float(v[0]), float(v[1])) for k, v in d.items()}
    except (ValueError, TypeError, IndexError, KeyError):
        _log.warning("KAUYAN_PRICE_TABLE invalid, fallback to defaults")
        return dict(_DEFAULT_PRICE_TABLE)


def _tz8_day() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def _norm_q(q: str) -> str:
    """归一化：NFKC 折叠全半角 + 去标点/空白（审核修订 C2：与声明对齐，
    同义标点变体不再绕过日内去重）。"""
    import unicodedata
    s = unicodedata.normalize("NFKC", q or "")
    s = re.sub(r"[\W_]+", "", s, flags=re.UNICODE)
    return s


def q_hash(q: str) -> str:
    return hashlib.sha256(_norm_q(q).encode("utf-8")).hexdigest()[:16]


def map_miss_reason(rejected: bool, checks: dict) -> str | None:
    """checks → miss_reason。无缺口/正常回答返回 None（不记事件）。"""
    checks = checks or {}
    if checks.get("domain9_missing"):
        return "domain9_missing"
    if checks.get("web") in ("no_qualified", "error"):
        return "web_no_qualified"
    if checks.get("db_error"):
        return "db_error"
    if checks.get("future_year") or checks.get("year_oob"):
        return "future_year"
    if rejected:
        return "rejected"
    return None


# C0a（PLAN-W5-REMAINING-20261130-01）：PII 形态扩展——既有规则只盖连续
# ≥11 位数字，漏掉邮箱与带分隔符手机号。全部规则输出统一 ■■■ 标记
# （suggest.py 热点路依赖该标记过滤），替换产物不再命中任何规则 → 幂等。
_PII_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# +86/+86-/+86<空格> + 连续 11 位以上号码（整体吞掉，防残留半截）
_PII_TEL_CC_RE = re.compile(r"\+?86[\s-]+\d{11,}")
# 分段手机号：1[3-9] 开头 3-4-4 三组，分隔符空格/连字符（可带 +86 前缀）
_PII_TEL_SEG_RE = re.compile(r"(?:\+?86[\s-]+)?1[3-9]\d[\s-]+\d{4}[\s-]+\d{4}")
# 分段座机：0 区号 2-3 位 + 7-8 位号码（年份数字串不匹配）
_PII_TEL_LAND_RE = re.compile(r"0\d{2,3}[\s-]\d{7,8}")
# 既有规则（审核修订 C3）：连续 ≥11 位数字（手机号/证件号片段），兜底保留
_PII_CONTIG_RE = re.compile(r"\d{11,}")


def _mask_pii(head: str) -> str:
    """审核修订 C3 + C0a：写入 q_head 前打码 PII——连续 ≥11 位数字、邮箱、
    分段/带分隔符手机号（138 0000 0000、138-0000-0000、+86 前缀）与分段
    座机。统一标记 ■■■；幂等：对已脱敏文本再跑一次结果不变。"""
    s = _PII_EMAIL_RE.sub("■■■", head)
    s = _PII_TEL_CC_RE.sub("■■■", s)
    s = _PII_TEL_SEG_RE.sub("■■■", s)
    s = _PII_TEL_LAND_RE.sub("■■■", s)
    return _PII_CONTIG_RE.sub("■■■", s)


def _connect_rw(runtime_path: str | Path) -> sqlite3.Connection:
    p = Path(runtime_path)
    con = sqlite3.connect(str(p), timeout=10)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        pass
    return con


def record_unanswered(runtime_path: str | Path, q: str, rejected: bool,
                      checks: dict, slots: dict | None = None) -> bool:
    """未命中/缺口事件落盘（fail-open）。True=写入或命中既有去重行。"""
    reason = map_miss_reason(rejected, checks)
    if not reason:
        return False
    slots = slots or {}
    try:
        day = _tz8_day()
        con = _connect_rw(runtime_path)
        try:
            con.execute(
                "INSERT OR IGNORE INTO unanswered_events"
                "(ts, day, miss_reason, school, major_code, year, q_hash, q_head)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 day, reason,
                 (str(slots.get("school"))[:80] if slots.get("school") else None),
                 (str(slots.get("major_code"))[:12] if slots.get("major_code") else None),
                 (int(slots["year"]) if str(slots.get("year") or "").isdigit() else None),
                 q_hash(q), _mask_pii((q or "").strip()[:60])))
            con.commit()
        finally:
            con.close()
        return True
    except sqlite3.Error as e:            # 表缺失（未迁移）等 → fail-open
        _log.warning("record_unanswered skipped: %r", e)
        return False


def bump_ask_daily(runtime_path: str | Path, outcome: str, elapsed_s: float,
                   limited: bool = False, lane: str | None = None) -> bool:
    """/api/ask 日汇总 upsert（fail-open）。outcome∈ok|no_data|rejected|error。
    W5b：lane∈fast|deep 时同步累加 lane_fast_count/lane_deep_count（快慢轨
    占比看板）；列不存在（未迁移库）单独 fail-open，不影响既有计数。"""
    if outcome not in ("ok", "no_data", "rejected", "error"):
        outcome = "error"
    if limited:
        outcome = "limited"
    bucket = "gt_10s"
    for name, th in LAT_BUCKETS:
        if elapsed_s <= th:
            bucket = name
            break
    day = _tz8_day()
    lane_col = {"fast": "lane_fast_count", "deep": "lane_deep_count"}.get(lane)
    try:
        con = _connect_rw(runtime_path)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT INTO ask_metrics_daily(day, " + outcome + ", lat_buckets_json)"
                " VALUES(?,1,'{}')"          # 桶计数统一走下方读改写，防首插双计
                " ON CONFLICT(day) DO UPDATE SET "
                + outcome + "=" + outcome + "+1",
                (day,))
            if not limited:  # 审核修订 C1：limited 请求无延迟语义，不进直方图
                row = con.execute("SELECT lat_buckets_json FROM ask_metrics_daily"
                                  " WHERE day=?", (day,)).fetchone()
                buckets = json.loads(row[0] or "{}")
                buckets[bucket] = int(buckets.get(bucket, 0)) + 1
                con.execute("UPDATE ask_metrics_daily SET lat_buckets_json=?"
                            " WHERE day=?", (json.dumps(buckets), day))
            if lane_col:
                try:
                    con.execute(f"UPDATE ask_metrics_daily SET {lane_col}="
                                f"{lane_col}+1 WHERE day=?", (day,))
                except sqlite3.OperationalError as e:
                    # 未迁移库（user_version<4）缺 lane 列：计数跳过，不拖累主计数
                    _log.debug("lane count skipped (schema<4): %r", e)
            con.commit()
        finally:
            con.close()
        return True
    except sqlite3.Error as e:
        _log.warning("bump_ask_daily skipped: %r", e)
        return False


def hotspot_rows(runtime_path: str | Path, days: int = 30,
                 limit: int = 30) -> list[dict]:
    """缺口热点榜（只读）。days 必须为正——窗口方向由本函数保证。"""
    days = max(1, min(int(days), 365))
    limit = max(1, min(int(limit), 200))
    day_from = (datetime.now(timezone.utc) + timedelta(hours=8)
                - timedelta(days=days)).strftime("%Y-%m-%d")
    sql = (
        "SELECT COALESCE(school,'(未识别校名)') AS school,"
        " COALESCE(major_code,'') AS major_code, year, miss_reason,"
        " COUNT(*) AS hits, COUNT(DISTINCT q_hash) AS uniq_queries,"
        " MAX(ts) AS last_seen, MAX(q_head) AS sample_q"
        " FROM unanswered_events WHERE day >= ?"
        " GROUP BY 1,2,3,4 ORDER BY hits DESC, last_seen DESC LIMIT ?")
    try:
        con = sqlite3.connect(f"file:{Path(runtime_path).as_posix()}?mode=ro",
                              uri=True)
        try:
            cols = ("school", "major_code", "year", "miss_reason", "hits",
                    "uniq_queries", "last_seen", "sample_q")
            return [dict(zip(cols, r))
                    for r in con.execute(sql, (day_from, limit)).fetchall()]
        finally:
            con.close()
    except sqlite3.Error as e:
        _log.warning("hotspot_rows failed: %r", e)
        return []


# ============ X-05：无 PII 结构化链路追踪（KY_TRACE_METRICS=1 暴露） ============
def trace_enabled() -> bool:
    return os.environ.get("KY_TRACE_METRICS", "0").strip().lower() in ("1", "true", "on")


def build_trace_summary(final: dict | None, elapsed_s: float) -> dict:
    """提取脱敏结构化链路遥测，绝不记录原问/PII/owner/token。"""
    st = final or {}
    checks = st.get("checks") if isinstance(st.get("checks"), dict) else {}
    usage = checks.get("usage") if isinstance(checks.get("usage"), dict) else None
    cache_pt = cache_ct = None
    if usage:
        from .llm import extract_cache_usage
        _cm = extract_cache_usage(usage)
        cache_pt = int(_cm["prompt_tokens"])
        cache_ct = int(_cm["cached_tokens"])
    return {
        "intent": st.get("intent"),
        "lane": st.get("lane"),
        "channel": checks.get("channel"),
        "prompt_tokens": cache_pt,
        "cached_tokens": cache_ct,
        "l2_cache_hit": bool(checks.get("l2_cache_hit")),
        "sidecar_fallback": bool(checks.get("sidecar_fallback")),
        "stage1_k": checks.get("stage1_k"),
        "rerank_mode": checks.get("rerank_mode"),
        "rerank_ms": checks.get("rerank_ms"),
        "rerank_degraded": bool(checks.get("rerank_degraded")),
        "crag_grade": checks.get("crag_grade"),
        "crag_grade_shadow": checks.get("crag_grade_shadow"),
        "rerank_score_top1": checks.get("rerank_score_top1"),
        "rerank_score_top2": checks.get("rerank_score_top2"),
        "vec_sim_top1": checks.get("vec_sim_top1"),
        "parent_expanded": int(checks.get("parent_expanded") or 0),
        "decomp_subqueries": int(checks.get("decomp_subqueries") or 0),
        "fallback_reason": (
            checks.get("pruned")
            or checks.get("school_recommend")
            or checks.get("web")
            or ("db_error" if checks.get("db_error") else None)
        ),
        "elapsed_ms": round(max(0.0, float(elapsed_s or 0.0)) * 1000.0, 1),
        "rejected": bool(st.get("rejected")),
    }


def log_trace(rid: str | None, summary: dict) -> None:
    try:
        _log.info(
            "ask.trace rid=%s intent=%s lane=%s channel=%s l2=%s sidecar_fb=%s pt=%s cached=%s ms=%.1f",
            rid or "-", summary.get("intent"), summary.get("lane"),
            summary.get("channel"), summary.get("l2_cache_hit"),
            summary.get("sidecar_fallback"), summary.get("prompt_tokens"),
            summary.get("cached_tokens"), float(summary.get("elapsed_ms") or 0.0),
        )
    except Exception:
        pass
