# -*- coding: utf-8 -*-
"""拟录取名录表格确定性脱敏聚合（PLAN-KAOYAN-DOMAIN9-20261127-01）。

设计原则：
1. 禁止把考生姓名/准考证号等 PII 保留在输出结构中；
2. 必须按口径剔除推免/专项/未录取与不匹配的学习方式（全日制 vs 非全日制）；
3. 最低录取分、录取均分、最高分统一由确定性 Python 算术计算，不依赖模型心算。
"""
from __future__ import annotations

import re
import statistics

_EXEMPT_RE = re.compile(r"推免|免试|保研|直博")
_SPECIAL_RE = re.compile(r"士兵|退役|少骨|少数民族|骨干|对口支援|单独考试|专项|援藏|强军")
_NOT_ADMIT_RE = re.compile(r"未录取|不录取|放弃|拟递补|候补|淘汰")
_ADMIT_RE = re.compile(r"拟录取|正式录取|待录取|(?<![未不])录取")
_NUM_RE = re.compile(r"\b\d{2,3}(?:\.\d+)?\b")

_FIRST_HDR_HINTS = ("初试总分", "初试成绩", "初试分", "总分", "初试")
_RETEST_HDR_HINTS = ("复试总分", "复试成绩", "复试分", "复试")
_TOTAL_HDR_HINTS = ("综合总分", "综合成绩", "总成绩", "加权总分", "录取总成绩")
_MODE_HDR_HINTS = ("学习方式", "培养方式", "学制方式")
_STATUS_HDR_HINTS = ("备注", "录取结果", "状态", "录取状态", "拟录取状态", "拟录取情况", "录取情况", "录取类别")
_TYPE_HDR_HINTS = ("录取类别", "报考类别", "考生类别", "专项计划", "考试方式")


def _parse_num(cell: str) -> float | None:
    s = re.sub(r"[,，\s]", "", str(cell or ""))
    m = _NUM_RE.search(s)
    if not m:
        return None
    val = float(m.group(0))
    return val if val > 0 else None


def _find_col(headers: list[str], hints: tuple[str, ...]) -> int | None:
    for h_hint in hints:
        for idx, hdr in enumerate(headers):
            if h_hint in hdr:
                return idx
    return None


def _row_study_mode(blob: str) -> str | None:
    if "非全日制" in blob:
        return "非全日制"
    if "全日制" in blob:
        return "全日制"
    return None


def _parse_markdown_tables(text: str) -> list[tuple[list[str], list[list[str]]]]:
    tables: list[tuple[list[str], list[list[str]]]] = []
    lines = (text or "").splitlines()
    i = 0
    while i < len(lines) - 1:
        line = lines[i].strip()
        sep = lines[i + 1].strip()
        if "|" in line and re.match(r"^\|?[\s:|-]+\|[\s:|-]*$", sep):
            headers = [c.strip() for c in line.strip("|").split("|")]
            rows: list[list[str]] = []
            j = i + 2
            while j < len(lines) and "|" in lines[j]:
                cells = [c.strip() for c in lines[j].strip().strip("|").split("|")]
                if len(cells) >= max(2, len(headers) - 1):
                    rows.append(cells)
                j += 1
            if headers and rows:
                tables.append((headers, rows))
            i = j
            continue
        i += 1
    return tables


def aggregate_admitted_list(
    text: str,
    *,
    study_mode: str | None = None,
    exclude_exempt: bool = True,
    exclude_special: bool = True,
) -> dict:
    """从拟录取名单文本/Markdown 表格抽取并脱敏聚合统考录取统计。"""
    tables = _parse_markdown_tables(text)
    excluded = {
        "exempt": 0,
        "special_plan": 0,
        "not_admitted": 0,
        "study_mode_mismatch": 0,
        "invalid_score": 0,
    }
    first_scores: list[float] = []
    retest_scores: list[float] = []
    total_scores: list[float] = []
    by_mode: dict[str, dict] = {}

    for headers, rows in tables:
        col_first = _find_col(headers, _FIRST_HDR_HINTS)
        col_retest = _find_col(headers, _RETEST_HDR_HINTS)
        col_total = _find_col(headers, _TOTAL_HDR_HINTS)
        col_mode = _find_col(headers, _MODE_HDR_HINTS)
        col_status = _find_col(headers, _STATUS_HDR_HINTS)
        col_type = _find_col(headers, _TYPE_HDR_HINTS)
        if col_first is None and col_total is None:
            continue

        for cells in rows:
            def _at(idx: int | None) -> str:
                return cells[idx] if idx is not None and idx < len(cells) else ""

            row_blob = " ".join(cells)
            meta_blob = " ".join(
                _at(idx) for idx in (col_status, col_type, col_mode) if idx is not None
            ) or row_blob

            if _NOT_ADMIT_RE.search(meta_blob) or _NOT_ADMIT_RE.search(row_blob):
                excluded["not_admitted"] += 1
                continue
            if col_status is not None and _at(col_status) and not (
                _ADMIT_RE.search(meta_blob) or _EXEMPT_RE.search(meta_blob) or _SPECIAL_RE.search(row_blob)
            ):
                excluded["not_admitted"] += 1
                continue
            if exclude_exempt and (_EXEMPT_RE.search(meta_blob) or _EXEMPT_RE.search(row_blob)):
                excluded["exempt"] += 1
                continue
            if exclude_special and (_SPECIAL_RE.search(meta_blob) or _SPECIAL_RE.search(row_blob)):
                excluded["special_plan"] += 1
                continue

            row_mode = _row_study_mode(_at(col_mode) or meta_blob) or "未分"
            if study_mode and row_mode != "未分" and row_mode != study_mode:
                excluded["study_mode_mismatch"] += 1
                continue

            fs = _parse_num(_at(col_first)) if col_first is not None else None
            rs = _parse_num(_at(col_retest)) if col_retest is not None else None
            ts = _parse_num(_at(col_total)) if col_total is not None else None

            if fs is not None and fs < 100:
                excluded["invalid_score"] += 1
                continue
            if fs is None and ts is None:
                excluded["invalid_score"] += 1
                continue

            if fs is not None:
                first_scores.append(fs)
            if rs is not None:
                retest_scores.append(rs)
            if ts is not None:
                total_scores.append(ts)

            grp = by_mode.setdefault(row_mode, {"n": 0, "first": [], "total": []})
            grp["n"] += 1
            if fs is not None:
                grp["first"].append(fs)
            if ts is not None:
                grp["total"].append(ts)

    def _stats(vals: list[float]) -> tuple[float | None, float | None, float | None]:
        if not vals:
            return None, None, None
        return round(min(vals), 1), round(statistics.mean(vals), 1), round(max(vals), 1)

    f_min, f_avg, f_max = _stats(first_scores)
    _, r_avg, _ = _stats(retest_scores)
    t_min, t_avg, t_max = _stats(total_scores)

    mode_summary = {}
    for m_name, grp in by_mode.items():
        mf_min, mf_avg, mf_max = _stats(grp["first"])
        mt_min, mt_avg, mt_max = _stats(grp["total"])
        mode_summary[m_name] = {
            "n_admitted": grp["n"],
            "first_min": mf_min,
            "first_avg": mf_avg,
            "first_max": mf_max,
            "total_min": mt_min,
            "total_avg": mt_avg,
            "total_max": mt_max,
        }

    return {
        "n_admitted": max(len(first_scores), len(total_scores)),
        "first_min": f_min,
        "first_avg": f_avg,
        "first_max": f_max,
        "retest_avg": r_avg,
        "total_min": t_min,
        "total_avg": t_avg,
        "total_max": t_max,
        "by_study_mode": mode_summary,
        "excluded": excluded,
    }


def format_admitted_summary(
    agg: dict,
    *,
    school: str = "",
    major_code: str | None = None,
    year: int | None = None,
) -> str:
    """将脱敏聚合统计格式化为可引用的中文说明行。"""
    if not agg or not agg.get("n_admitted"):
        return ""
    head = " ".join(x for x in (school, f"{year}年" if year else "", major_code or "") if x)
    parts = [f"{head} 拟录取名录脱敏统计（统考有效 {agg['n_admitted']} 人）".strip()]
    if agg.get("first_min") is not None:
        parts.append(f"初试最低录取 {agg['first_min']} 分")
    if agg.get("first_avg") is not None:
        parts.append(f"初试录取均分 {agg['first_avg']} 分")
    if agg.get("total_min") is not None:
        parts.append(f"综合最低 {agg['total_min']} 分")
    if agg.get("total_avg") is not None:
        parts.append(f"综合均分 {agg['total_avg']} 分")
    ex = agg.get("excluded") or {}
    ex_notes = []
    if ex.get("exempt"):
        ex_notes.append(f"剔除推免{ex['exempt']}人")
    if ex.get("special_plan"):
        ex_notes.append(f"剔除专项{ex['special_plan']}人")
    if ex.get("study_mode_mismatch"):
        ex_notes.append(f"隔离跨学习方式{ex['study_mode_mismatch']}人")
    if ex_notes:
        parts.append("（" + "、".join(ex_notes) + "）")
    return "：".join([parts[0], "，".join(parts[1:])]) if len(parts) > 1 else parts[0]
