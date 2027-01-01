# -*- coding: utf-8 -*-
"""Structure-preserving evidence packer for LLM context injection.

Replaces raw character slicing (`graph_web.py:84` 900-char / `graph_info.py:955` 1100-char):
- Pure text: sentence-boundary safe trimming up to `text_limit` (default 1800 chars).
- Markdown tables: preserves header + separator + rows matching query tokens (+/- neighbor
  rows) up to `table_limit` (default 2400 chars), never slicing mid-row or breaking `| col |`.
"""
from __future__ import annotations

import re
from typing import Iterable

_SENT_END_RE = re.compile(r"[。！？；;\n]")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,}|[\u4e00-\u9fff]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_SEP_RE = re.compile(r"^\s*\|?[\s:\-]+\|[\s:\-\|]*$")
_STOP_BIGRAMS = frozenset({"请问", "一下", "多少", "什么", "哪些", "如何", "怎么", "今年", "去年", "可以", "帮我", "告诉"})


def looks_like_table(text: str, is_table_flag: bool = False) -> bool:
    if is_table_flag:
        return True
    if not text:
        return False
    pipe_lines = sum(1 for ln in text.splitlines()[:20] if ln.count("|") >= 2)
    return pipe_lines >= 2


def _extract_terms(query: str) -> list[str]:
    """Extract ASCII/numeric codes plus Chinese bigrams (fixes whole-sentence CJK token mismatch bug)."""
    seen: set[str] = set()
    out: list[str] = []

    def _add(tok: str) -> None:
        low = tok.lower()
        if len(low) >= 2 and low not in seen and low not in _STOP_BIGRAMS:
            seen.add(low)
            out.append(low)

    for tok in _TOKEN_RE.findall(query or ""):
        if _CJK_RUN_RE.fullmatch(tok):
            if len(tok) <= 4:
                _add(tok)
            if len(tok) > 2:
                for i in range(len(tok) - 1):
                    _add(tok[i : i + 2])
        else:
            _add(tok)
    return out


def _trim_plain_text(text: str, limit: int) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    # Prefer cutting at the last sentence boundary inside [0.65 * limit, limit]
    lo = int(limit * 0.65)
    cut = -1
    for m in _SENT_END_RE.finditer(s, lo, limit):
        cut = m.end()
    if cut > 0:
        return s[:cut].rstrip() + "…"
    return s[: max(1, limit - 1)].rstrip() + "…"


def _trim_markdown_table(text: str, limit: int, terms: list[str]) -> str:
    raw = (text or "").strip()
    if len(raw) <= limit:
        return raw

    lines = raw.splitlines()
    # Identify header block (optional 1-line intro + header + separator)
    header_idx: list[int] = []
    body_idx: list[int] = []
    found_sep = False
    for i, ln in enumerate(lines):
        if not found_sep:
            if _SEP_RE.match(ln) and i >= 1 and "|" in lines[i - 1]:
                # Keep at most 1 non-table intro line before header
                if i >= 2 and "|" not in lines[i - 2] and len(lines[i - 2]) <= 120:
                    header_idx.append(i - 2)
                header_idx.extend([i - 1, i])
                found_sep = True
                continue
        else:
            if ln.strip():
                body_idx.append(i)

    if not found_sep or not body_idx:
        # Not a clean Markdown table; fall back to line-boundary trim
        acc: list[str] = []
        used = 0
        for ln in lines:
            cost = len(ln) + (1 if acc else 0)
            if used + cost > limit:
                break
            acc.append(ln)
            used += cost
        if not acc:
            return _trim_plain_text(raw, limit)
        omitted = len(lines) - len(acc)
        return "\n".join(acc) + (f"\n…（已按行省略 {omitted} 行）" if omitted > 0 else "")

    header_lines = [lines[i] for i in header_idx]
    header_str = "\n".join(header_lines)
    # Reserve space for omission marker
    reserve = 32
    budget = max(0, limit - len(header_str) - 1 - reserve)
    if budget <= 0:
        return header_str[: max(1, limit - 1)] + "…"

    # Score body rows by query term coverage; keep matched rows + +/-1 neighbor rows
    scored: list[tuple[int, int]] = []
    for pos, li in enumerate(body_idx):
        low = lines[li].lower()
        sc = sum(1 for t in terms if t in low)
        scored.append((sc, pos))

    keep_pos: set[int] = set()
    used = 0
    matched = sorted([p for sc, p in scored if sc > 0], key=lambda p: (-dict((x, s) for s, x in scored)[p], p))
    candidates: list[int] = []
    if matched:
        for p in matched:
            for np_ in (p, p - 1, p + 1):
                if 0 <= np_ < len(body_idx) and np_ not in candidates:
                    candidates.append(np_)
    else:
        candidates = list(range(len(body_idx)))

    for p in candidates:
        ln = lines[body_idx[p]]
        cost = len(ln) + 1
        if used + cost > budget:
            continue
        keep_pos.add(p)
        used += cost

    # Always include at least the first body row if header fits
    if not keep_pos and body_idx:
        first_ln = lines[body_idx[0]]
        if len(header_str) + 1 + len(first_ln) <= limit:
            keep_pos.add(0)

    ordered = sorted(keep_pos)
    out_lines = list(header_lines)
    prev_p = -1
    omitted_total = len(body_idx) - len(ordered)
    for p in ordered:
        if prev_p >= 0 and p > prev_p + 1:
            out_lines.append(f"…（省略 {p - prev_p - 1} 行）")
        out_lines.append(lines[body_idx[p]])
        prev_p = p
    if ordered and ordered[-1] < len(body_idx) - 1:
        tail_omitted = len(body_idx) - 1 - ordered[-1]
        out_lines.append(f"…（末尾省略 {tail_omitted} 行，共省 {omitted_total} 行）")
    elif not ordered and omitted_total > 0:
        out_lines.append(f"…（已省略 {omitted_total} 行）")
    return "\n".join(out_lines)


def pack_evidence_text(
    text: str,
    *,
    is_table: bool = False,
    parent_expanded: bool = False,
    reranked: bool = False,
    query: str = "",
    remaining_budget: int = 2400,
    text_limit: int = 1800,
    table_limit: int = 2400,
) -> str:
    """Pack one evidence snippet/parent block without breaking Markdown table rows."""
    raw = (text or "").strip()
    if not raw or remaining_budget <= 0:
        return ""
    is_tbl = looks_like_table(raw, is_table)
    if is_tbl:
        base_lim = table_limit
    elif parent_expanded:
        base_lim = text_limit
    elif reranked:
        base_lim = min(text_limit, 1200)
    else:
        base_lim = min(text_limit, 900)
    eff_limit = min(base_lim, max(200, remaining_budget))
    if is_tbl:
        return _trim_markdown_table(raw, eff_limit, _extract_terms(query))
    return _trim_plain_text(raw, eff_limit)


def pack_evidence_batch(
    rows: Iterable[dict],
    *,
    query: str = "",
    total_budget: int = 6000,
    text_limit: int = 1800,
    table_limit: int = 2400,
) -> list[tuple[dict, str]]:
    """Greedily pack ranked rows under a global character budget."""
    packed: list[tuple[dict, str]] = []
    used = 0
    for r in rows:
        rem = total_budget - used
        if rem < 200:
            break
        txt = pack_evidence_text(
            str(r.get("text") or ""),
            is_table=bool(r.get("is_table")),
            parent_expanded=bool(r.get("parent_expanded")),
            reranked=(r.get("rerank_score") is not None),
            query=query,
            remaining_budget=rem,
            text_limit=text_limit,
            table_limit=table_limit,
        )
        if txt:
            packed.append((r, txt))
            used += len(txt)
    return packed
