# -*- coding: utf-8 -*-
"""KAOYAN-ARCH-OPT-20261228-01 (F-06 hardened): 纯算法句/字符级引用偏移对齐（零模型）。

修复项：
1. **跨语言坐标系对齐**：同时输出 Python 码点 `(char_start, char_end)` 与 **JS UTF-16 码元**
   `(utf16_start, utf16_end)`，确保含 emoji/扩展区生僻字时前端 `String.slice()` 绝不错位或切裂代理对；
2. 句级 3-gram 改用 **F1 综合打分**（替代纯召回率），抑制长句高频模板词误命中；
3. 结构化库行透传 `db_row` span 供前端徽标展示；
4. 仅作 `verifier.py` 通过后的 UI 高亮增强（默认开关 `KAUYAN_SPAN_CITATION=0`）。
"""
from __future__ import annotations

import os
import re
import unicodedata
from typing import Any

_SENT_SPLIT_RE = re.compile(r"[。；;！？!?\n]+")
_WS_RE = re.compile(r"\s+")


def enabled() -> bool:
    return (os.environ.get("KAUYAN_SPAN_CITATION") or "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le", errors="surrogatepass")) // 2


def _with_utf16(parent_text: str, char_start: int, char_end: int, **extra: Any) -> dict[str, Any]:
    u_start = _utf16_len(parent_text[:char_start])
    u_end = u_start + _utf16_len(parent_text[char_start:char_end])
    return {
        "char_start": char_start,
        "char_end": char_end,
        "utf16_start": u_start,
        "utf16_end": u_end,
        **extra,
    }


def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    norm_chars: list[str] = []
    idx_map: list[int] = []
    prev_ws = True
    for orig_i, ch in enumerate(text):
        nfkc = unicodedata.normalize("NFKC", ch)
        for nc in nfkc:
            if nc.isspace():
                if not prev_ws:
                    norm_chars.append(" ")
                    idx_map.append(orig_i)
                    prev_ws = True
                continue
            norm_chars.append(nc)
            idx_map.append(orig_i)
            prev_ws = False
    while norm_chars and norm_chars[-1] == " ":
        norm_chars.pop()
        idx_map.pop()
    return "".join(norm_chars), idx_map


def _ngram_set(s: str, n: int = 3) -> set[str]:
    t = _WS_RE.sub("", s)
    if len(t) < n:
        return {t} if t else set()
    return {t[i:i + n] for i in range(len(t) - n + 1)}


def _f1_overlap(needle_ng: set[str], seg_ng: set[str]) -> float:
    if not needle_ng or not seg_ng:
        return 0.0
    inter = len(needle_ng & seg_ng)
    if inter == 0:
        return 0.0
    prec = inter / float(len(seg_ng))
    rec = inter / float(len(needle_ng))
    return (2.0 * prec * rec) / (prec + rec)


def locate_span(parent_text: str, needle: str, *, min_chars: int = 6) -> dict[str, Any] | None:
    pt = str(parent_text or "")
    nd = str(needle or "").strip()
    if not pt or len(nd) < min_chars:
        return None

    # 1. 原文精确命中
    pos = pt.find(nd)
    if pos >= 0:
        return _with_utf16(pt, pos, pos + len(nd), match_mode="exact", confidence=1.0)

    # 2. 规范化映射命中（处理全半角/换行/空格）
    pt_norm, idx_map = _normalize_with_map(pt)
    nd_norm, _ = _normalize_with_map(nd)
    if pt_norm and len(nd_norm) >= min_chars:
        npos = pt_norm.find(nd_norm)
        if npos >= 0:
            end_i = npos + len(nd_norm) - 1
            if npos < len(idx_map) and end_i < len(idx_map):
                char_start = idx_map[npos]
                char_end = min(len(pt), idx_map[end_i] + 1)
                return _with_utf16(pt, char_start, char_end, match_mode="normalized", confidence=0.96)

    # 3. 句级 3-gram F1 最佳重叠兜底（降低长模板句误命中）
    nd_ng = _ngram_set(nd_norm or nd, n=3)
    if not nd_ng:
        return None
    best_score = 0.0
    best_span: tuple[int, int] | None = None
    cursor = 0
    for m in _SENT_SPLIT_RE.finditer(pt):
        seg_start = cursor
        seg_end = m.start()
        cursor = m.end()
        seg = pt[seg_start:seg_end].strip()
        if len(seg) < min_chars:
            continue
        lead_ws = len(pt[seg_start:seg_end]) - len(pt[seg_start:seg_end].lstrip())
        s_start = seg_start + lead_ws
        s_end = s_start + len(seg)
        score = _f1_overlap(nd_ng, _ngram_set(unicodedata.normalize("NFKC", seg), n=3))
        if score > best_score:
            best_score = score
            best_span = (s_start, s_end)
    if cursor < len(pt):
        tail = pt[cursor:]
        seg = tail.strip()
        if len(seg) >= min_chars:
            lead_ws = len(tail) - len(tail.lstrip())
            s_start = cursor + lead_ws
            s_end = s_start + len(seg)
            score = _f1_overlap(nd_ng, _ngram_set(unicodedata.normalize("NFKC", seg), n=3))
            if score > best_score:
                best_score = score
                best_span = (s_start, s_end)

    if best_span is not None and best_score >= 0.45:
        return _with_utf16(
            pt,
            best_span[0],
            best_span[1],
            match_mode="sentence_ngram",
            confidence=round(min(0.95, best_score), 3),
        )
    return None


def attach_spans_to_citations(citations: list[dict[str, Any]] | None, *, force: bool = False) -> list[dict[str, Any]]:
    if not citations:
        return []
    if not force and not enabled():
        return list(citations)
    out: list[dict[str, Any]] = []
    for raw in citations:
        if not isinstance(raw, dict):
            out.append(raw)
            continue
        c = dict(raw)
        if c.get("row_id") is not None and not c.get("parent_text"):
            c["span"] = {"kind": "db_row", "row_id": c["row_id"], "confidence": 1.0}
            out.append(c)
            continue
        parent = c.get("parent_text")
        needle = c.get("matched_child") or c.get("quote") or ""
        if parent and needle:
            sp = locate_span(str(parent), str(needle))
            if sp is not None:
                doc_id = c.get("doc_id") or c.get("parent_id") or c.get("url") or ""
                sp["kind"] = "text_span"
                if doc_id:
                    sp["doc_id"] = str(doc_id)
                c["span"] = sp
        out.append(c)
    return out
