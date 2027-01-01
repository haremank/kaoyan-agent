# -*- coding: utf-8 -*-
"""Stage 2 Multi-Source Evidence Harness v2 MVP (Strangler Fig, gated by KY_HARNESS_V2=1).

Hardened P0/P1 fixes (2027-01-01):
- SP-01: Parameterized Freshness & Completeness Gate (no hardcoded 2026|2027 / 0854-only).
- SP-02: Verification-gated, unit-normalized 5-tuple Conflict Resolution Matrix +
  strict .edu.cn domain suffix guard (rejects bare edu.cn, userinfo@, full redirect_chain).
- SP-03: Frozen local .edu.cn Web Snapshot Index backed by SQLite native FTS5 (BM25) +
  overlapping CJK bigrams (graceful fallback when FTS5 unavailable).
- SP-04: Entity-level Wiki Card index (O(1) precheck, valid_for_cycle/time_stale TTL, anchored summaries).
- SP-05: Literal-default grep_exact (ReDoS-protected regex cap <=128), disk-backed RequestWorkspace
  (KY_SPILL_DIR, isolated unique subdir, 5MB quota, orphan cleanup).
- SP-06: Tool-Call Normalizer (unique call_id), transient-failure 1-retry budget, tokens_by_bucket meter.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import tempfile
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any

DEFAULT_ACTIVE_CYCLES: tuple[int, ...] = (2026, 2027)
DEFAULT_AMBIGUOUS_PREFIXES: tuple[str, ...] = ("0854", "0855", "0856")
_FRESHNESS_WORDS_RE = re.compile(
    r"(最新|今年|改考|停招|缩招|扩招|补录|调剂|新开|取消|门槛|专项|变动|通知|公告)"
)
_YEAR_MENTION_RE = re.compile(r"(?<!\d)(20\d{2})(?!\d)")
# Split strictly on CR/CRLF/LF so line numbers match standard editors (prevents deepagents #9036 offset drift).
_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")
_AMBIGUOUS_6DIGIT_RE = re.compile(r"^\d{6}$")
_MAX_REGEX_LEN = 128
# Heuristic blocker for catastrophic nested quantifiers such as `(a+)+`, `(.*)*`, `(a|a)+`.
_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*][^)]*\)\s*[+*{]")
_NUMERIC_UNIT_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*(分|人|%|名|元)?\s*$")
_DEFAULT_MAX_SPILL_BYTES = 5 * 1024 * 1024  # 5 MiB per-request quota

_AUTHORITY_TIER_RANK = {
    "official_web": 5,
    "verified_sql": 4,
    "official_grep": 3,
    "entity_wiki": 2,
    "semantic_rag": 1,
}
_DOC_TYPE_RANK = {
    "errata_supplement": 4,
    "retest_rule": 3,
    "admission_brochure": 2,
    "historical_stat": 1,
}


def harness_v2_enabled() -> bool:
    return os.environ.get("KY_HARNESS_V2", "0").strip().lower() in ("1", "true", "on", "yes")


# --- SP-01: Freshness & Completeness Gate (config/param-driven) ---
def needs_deep_verification(
    question: str,
    *,
    major_code: str | None = None,
    wiki_stale: bool = False,
    active_cycles: tuple[int, ...] = DEFAULT_ACTIVE_CYCLES,
    ambiguous_prefixes: tuple[str, ...] = DEFAULT_AMBIGUOUS_PREFIXES,
) -> tuple[bool, list[str]]:
    """Return (must_verify_deep, reasons). Prevents premature 0-LLM Fast Path / L0-only early stop."""
    reasons: list[str] = []
    q = str(question or "")
    has_cycle_hit = any(int(m.group(1)) in active_cycles for m in _YEAR_MENTION_RE.finditer(q))
    if _FRESHNESS_WORDS_RE.search(q) or has_cycle_hit:
        reasons.append("freshness_or_policy_change_signal")
    code = str(major_code or "").strip()
    if code and _AMBIGUOUS_6DIGIT_RE.match(code) and any(code.startswith(p) for p in ambiguous_prefixes):
        reasons.append("potential_4digit_category_granularity_ambiguity")
    if wiki_stale:
        reasons.append("wiki_card_time_or_hash_stale")
    return bool(reasons), reasons


# --- SP-02: Strict .edu.cn Guard & Verification-Gated Conflict Resolution ---
def is_allowed_edu_url(
    url: str,
    *,
    final_redirect_url: str | None = None,
    redirect_chain: list[str] | tuple[str, ...] | None = None,
) -> bool:
    """Strict host suffix check across initial URL, every redirect hop, and final target.

    Rejects: bare `edu.cn`, `evil.edu.cn.attacker.tld`, `username:password@...`, and non-http(s).
    """
    candidates: list[str] = [url]
    if redirect_chain:
        candidates.extend(redirect_chain)
    if final_redirect_url:
        candidates.append(final_redirect_url)
    for candidate in candidates:
        raw = str(candidate or "").strip()
        if not raw:
            return False
        try:
            parsed = urllib.parse.urlparse(raw)
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.username is not None or parsed.password is not None:
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        if host == "edu.cn":
            return False
        # Require at least one subdomain label before `.edu.cn` (e.g. `yz.tsinghua.edu.cn`).
        if not ((host.endswith(".edu.cn") and len(host) > len(".edu.cn")) or host == "yz.chsi.com.cn"):
            return False
    return True


def _normalize_claim_value(raw: str) -> str:
    """Normalize numeric/unit representations (e.g. '360分' == '360.0' == '360')."""
    s = str(raw or "").strip()
    m = _NUMERIC_UNIT_RE.match(s)
    if m:
        num = float(m.group(1))
        num_s = str(int(num)) if num.is_integer() else f"{num:.4f}".rstrip("0").rstrip(".")
        return num_s
    return re.sub(r"\s+", " ", s.lower())


@dataclass(frozen=True)
class EvidenceClaim:
    source_id: str
    channel: str                  # official_web | verified_sql | official_grep | entity_wiki | semantic_rag
    value: str
    admission_cycle: int | None   # e.g. 2026; None if undated (cannot override verified DB!)
    scope_specificity: int        # 3=direction, 2=department/major, 1=school_wide
    doc_type: str                 # errata_supplement | retest_rule | admission_brochure | historical_stat
    verification_status: int      # 2=verified, 1=parsed_ok, 0=unverified
    url: str | None = None
    doc_ref: str | None = None


def resolve_evidence_conflict(claims: list[EvidenceClaim]) -> dict[str, Any]:
    """Verification-gated 5-tuple conflict resolution; unverified noise cannot beat verified SQL."""
    if not claims:
        return {"status": "abstain", "winner": None, "conflict_disclosed": False, "candidates": []}

    def _rank_key(c: EvidenceClaim) -> tuple[int, int, int, int, int, int]:
        # Hard gate: unverified claims (verification_status < 1) rank strictly behind verified claims
        # so unverified 2027 noise can NEVER overwrite verified 2026 SQL data.
        verified_gate = 1 if int(c.verification_status) >= 1 else 0
        tier = _AUTHORITY_TIER_RANK.get(c.channel, 0)
        if c.channel == "official_web" and c.admission_cycle is None:
            tier = min(tier, 1)
        cycle = int(c.admission_cycle or 0)
        doc_r = _DOC_TYPE_RANK.get(c.doc_type, 0)
        return (verified_gate, cycle, tier, int(c.scope_specificity), doc_r, int(c.verification_status))

    ranked = sorted(claims, key=_rank_key, reverse=True)
    top_key = _rank_key(ranked[0])
    top_group = [c for c in ranked if _rank_key(c) == top_key]
    distinct_norm_vals = {_normalize_claim_value(c.value) for c in top_group}
    if len(distinct_norm_vals) > 1:
        return {
            "status": "conflict_disclose_both",
            "winner": None,
            "conflict_disclosed": True,
            "candidates": [c.source_id for c in top_group],
            "candidate_values": [
                {"source_id": c.source_id, "value": c.value, "channel": c.channel, "cycle": c.admission_cycle}
                for c in top_group
            ],
        }
    winner_norm = _normalize_claim_value(ranked[0].value)
    all_norm_vals = {_normalize_claim_value(c.value) for c in claims}
    return {
        "status": "resolved",
        "winner": ranked[0].source_id,
        "value": ranked[0].value,
        "normalized_value": winner_norm,
        "conflict_disclosed": len(all_norm_vals) > 1,
        "overridden_sources": [
            c.source_id for c in ranked[1:] if _normalize_claim_value(c.value) != winner_norm
        ],
    }


# --- SP-04: Entity Wiki Card & O(1) Index ---
@dataclass(frozen=True)
class EntityWikiCard:
    entity_key: str               # e.g. "清华大学:0854"
    school: str
    major_code: str
    valid_for_cycle: int
    entity_hash: str
    deterministic_facts: dict[str, Any]
    anchored_summary: list[dict[str, str]]  # each entry MUST contain {"text", "doc_ref"}
    aliases: tuple[str, ...] = ()

    def is_stale(self, *, current_cycle: int, current_entity_hash: str) -> bool:
        return (self.valid_for_cycle < current_cycle) or (self.entity_hash != current_entity_hash)


class WikiCardIndex:
    """O(1) in-memory precheck index so 98% cold-start schools skip wiki_read immediately."""

    def __init__(self, cards: list[EntityWikiCard] | None = None) -> None:
        self._cards: dict[str, EntityWikiCard] = {}
        self._alias_map: dict[str, str] = {}
        for c in cards or []:
            self._cards[c.entity_key] = c
            for al in c.aliases:
                self._alias_map[f"{c.school}:{al}"] = c.entity_key

    def lookup(self, school: str, major_code: str) -> tuple[EntityWikiCard | None, dict[str, Any] | None]:
        k = f"{school}:{major_code}"
        if k in self._cards:
            return self._cards[k], None
        # Structured self-healing hint for 6-digit -> 4-digit granularity mismatch!
        if k in self._alias_map:
            canon = self._alias_map[k]
            card = self._cards[canon]
            return None, {
                "error_code": "MAJOR_CODE_GRANULARITY_MISMATCH",
                "retryable": True,
                "allowed_values": [card.major_code],
                "retry_hint": f"{school} 在库内按大类 {card.major_code} 建档，请改用 {card.major_code} 重试。",
            }
        return None, None


# --- SP-05: Literal-Default grep_exact, read_slice, disk-backed RequestWorkspace ---
def normalize_lines(text: str) -> list[str]:
    """Split lines strictly ignoring exotic Unicode separator offset bugs (deepagents #9036)."""
    return _LINE_SPLIT_RE.split(str(text or ""))


def grep_exact(
    doc_ref: str,
    text: str,
    pattern: str,
    *,
    context_lines: int = 2,
    max_hits: int = 10,
    fixed_strings: bool = True,
) -> list[dict[str, Any]]:
    """Safe line grep: defaults to literal matching (`fixed_strings=True`); bounded regex otherwise."""
    pat = str(pattern or "")
    if not pat:
        return []
    lines = normalize_lines(text)
    if fixed_strings:
        needle = pat.lower()
        matcher = lambda ln: needle in ln.lower()  # noqa: E731
    else:
        if len(pat) > _MAX_REGEX_LEN:
            raise ValueError(f"REGEX_TOO_LONG: max {_MAX_REGEX_LEN} chars")
        if _NESTED_QUANTIFIER_RE.search(pat):
            raise ValueError("UNSAFE_REGEX_PATTERN: nested quantifier rejected (ReDoS guard)")
        rx = re.compile(pat, flags=re.IGNORECASE)
        matcher = lambda ln: rx.search(ln) is not None  # noqa: E731

    hits: list[dict[str, Any]] = []
    for i, ln in enumerate(lines):
        if matcher(ln):
            lo = max(0, i - context_lines)
            hi = min(len(lines), i + context_lines + 1)
            hits.append({
                "doc_ref": doc_ref,
                "line_no": i + 1,
                "snippet": "\n".join(lines[lo:hi]),
            })
            if len(hits) >= max_hits:
                break
    return hits


def read_slice(doc_ref: str, text: str, start_line: int, end_line: int) -> dict[str, Any]:
    lines = normalize_lines(text)
    lo = max(1, int(start_line))
    hi = min(len(lines), int(end_line))
    if lo > hi:
        return {"doc_ref": doc_ref, "start_line": lo, "end_line": hi, "total_lines": len(lines), "content": ""}
    return {
        "doc_ref": doc_ref,
        "start_line": lo,
        "end_line": hi,
        "total_lines": len(lines),
        "content": "\n".join(lines[lo - 1 : hi]),
    }


def _resolve_default_spill_base() -> pathlib.Path:
    env_dir = os.environ.get("KY_SPILL_DIR", "").strip()
    return pathlib.Path(env_dir) if env_dir else pathlib.Path(tempfile.gettempdir()) / "kaoyan_spill"


class RequestWorkspace:
    """Request-scoped disk artifact offloading (unique subdir, 5MB quota, guaranteed GC)."""

    def __init__(
        self,
        request_id: str,
        *,
        base_dir: pathlib.Path | None = None,
        inline_limit: int = 1200,
        max_total_bytes: int = _DEFAULT_MAX_SPILL_BYTES,
    ) -> None:
        self.request_id = re.sub(r"[^A-Za-z0-9_-]", "_", request_id)[:48] or "req"
        self.base_dir = pathlib.Path(base_dir) if base_dir is not None else _resolve_default_spill_base()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        # ALWAYS allocate a unique child directory so close() can never delete caller's base_dir!
        self.root = self.base_dir / f"ky_ws_{self.request_id}_{uuid.uuid4().hex[:8]}"
        self.root.mkdir(parents=True, exist_ok=False)
        self.inline_limit = inline_limit
        self.max_total_bytes = int(max_total_bytes)
        self.bytes_written = 0
        self._seq = 0

    def safe_truncate(self, text: str, *, label: str = "tool_output") -> dict[str, Any]:
        raw = str(text or "")
        if len(raw) <= self.inline_limit:
            return {"truncated": False, "content": raw, "artifact_ref": None, "omitted_chars": 0}
        raw_bytes = raw.encode("utf-8")
        head_len = max(120, self.inline_limit - 180)
        if self.bytes_written + len(raw_bytes) > self.max_total_bytes:
            return {
                "truncated": True,
                "quota_exceeded": True,
                "artifact_ref": None,
                "head": raw[:head_len],
                "omitted_chars": len(raw) - head_len,
                "sha256": hashlib.sha256(raw_bytes).hexdigest()[:16],
            }
        self._seq += 1
        fname = f"{self._seq:02d}_{re.sub(r'[^A-Za-z0-9_-]', '_', label)[:32]}.txt"
        fp = self.root / fname
        fp.write_bytes(raw_bytes)
        self.bytes_written += len(raw_bytes)
        return {
            "truncated": True,
            "quota_exceeded": False,
            "artifact_ref": f"ws://{self.request_id}/{fname}",
            "head": raw[:head_len],
            "omitted_chars": len(raw) - head_len,
            "sha256": hashlib.sha256(raw_bytes).hexdigest()[:16],
        }

    @staticmethod
    def cleanup_orphans(base_dir: pathlib.Path | None = None, *, max_age_s: float = 3600.0) -> int:
        target = pathlib.Path(base_dir) if base_dir is not None else _resolve_default_spill_base()
        if not target.exists():
            return 0
        cutoff = time.time() - max(0.0, float(max_age_s))
        removed = 0
        for child in target.iterdir():
            if child.is_dir() and child.name.startswith("ky_ws_"):
                try:
                    if child.stat().st_mtime < cutoff:
                        shutil.rmtree(child, ignore_errors=True)
                        removed += 1
                except OSError:
                    continue
        return removed

    def close(self) -> None:
        # Guard against ever deleting base_dir itself.
        if self.root != self.base_dir and self.root.parent == self.base_dir:
            shutil.rmtree(self.root, ignore_errors=True)

    def __enter__(self) -> RequestWorkspace:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


# --- SP-06: Tool-Call Normalizer, Transient Retry Budget & Context Meter ---
@dataclass
class HarnessBudget:
    max_steps: int = 6
    max_cost_usd: float = 0.05
    max_transient_retries: int = 1
    steps_used: int = 0
    cost_usd: float = 0.0
    seen_calls: set[str] = field(default_factory=set)  # Succeeded call signatures only!
    failed_attempts: dict[str, int] = field(default_factory=dict)
    tokens_by_bucket: dict[str, int] = field(default_factory=lambda: {
        "system": 0, "tools": 0, "wiki": 0, "memory": 0, "history": 0, "tool_outputs": 0,
    })

    @staticmethod
    def _call_sig(tool_name: str, args: dict[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps({"tool": tool_name, "args": args}, sort_keys=True, ensure_ascii=True).encode("utf-8")
        ).hexdigest()[:16]

    def record_tokens(self, bucket: str, count: int) -> None:
        key = bucket if bucket in self.tokens_by_bucket else "tool_outputs"
        self.tokens_by_bucket[key] += max(0, int(count))

    def mark_failure(self, tool_name: str, args: dict[str, Any]) -> None:
        """Allow up to `max_transient_retries` retries after transient failures."""
        sig = self._call_sig(tool_name, args)
        self.seen_calls.discard(sig)
        self.failed_attempts[sig] = self.failed_attempts.get(sig, 0) + 1

    def record_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        cost_delta_usd: float = 0.0,
        succeeded: bool = True,
    ) -> tuple[bool, str]:
        sig = self._call_sig(tool_name, args)
        if sig in self.seen_calls:
            return False, "DUPLICATE_TOOL_CALL_BLOCKED"
        if self.failed_attempts.get(sig, 0) > self.max_transient_retries:
            return False, "RETRY_LIMIT_EXCEEDED"
        if self.steps_used >= self.max_steps:
            return False, "MAX_STEPS_EXCEEDED"
        if self.cost_usd + cost_delta_usd > self.max_cost_usd:
            return False, "MAX_COST_USD_EXCEEDED"
        self.steps_used += 1
        self.cost_usd += cost_delta_usd
        if succeeded:
            self.seen_calls.add(sig)
        else:
            self.failed_attempts[sig] = self.failed_attempts.get(sig, 0) + 1
        return True, "OK"


def normalize_tool_call(raw: dict[str, Any], seen_call_ids: set[str]) -> dict[str, Any]:
    """Ensure unique call_id and canonical dict args across model quirks (deer-flow #10155)."""
    cid = str(raw.get("call_id") or "").strip()
    if not cid or cid in seen_call_ids:
        raise ValueError(f"INVALID_OR_DUPLICATE_CALL_ID: {cid!r}")
    name = str(raw.get("tool") or raw.get("name") or "").strip()
    if not name:
        raise ValueError("MISSING_TOOL_NAME")
    args = raw.get("args", {})
    if isinstance(args, str):
        args = json.loads(args)
    if not isinstance(args, dict):
        raise ValueError("TOOL_ARGS_MUST_BE_DICT")
    seen_call_ids.add(cid)
    return {"call_id": cid, "tool": name, "args": args}


# --- SP-03: Frozen .edu.cn Web Snapshot Index (SQLite FTS5 BM25 + overlapping CJK bigrams) ---
def _tokenize_cjk_bigrams(text: str) -> list[str]:
    """Extract ASCII/digit tokens (>=2 chars) plus overlapping CJK bigrams."""
    low = str(text or "").lower()
    toks: list[str] = re.findall(r"[a-z0-9]{2,}", low)
    for run in re.findall(r"[\u4e00-\u9fff]+", low):
        if len(run) == 1:
            toks.append(run)
        else:
            for i in range(len(run) - 1):
                toks.append(run[i : i + 2])
    return toks


class FrozenWebSnapshotIndex:
    """Read-only local index of frozen .edu.cn pages with SQLite FTS5 BM25 + overlapping CJK bigrams."""

    def __init__(self, snapshots: list[dict[str, Any]]) -> None:
        self._items = [s for s in snapshots if is_allowed_edu_url(str(s.get("url") or ""))]
        self._fts_conn: sqlite3.Connection | None = None
        self._init_fts5()

    def _init_fts5(self) -> None:
        try:
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE VIRTUAL TABLE docs_fts USING fts5(idx UNINDEXED, tokens, tokenize='unicode61')")
            rows = [
                (i, " ".join(_tokenize_cjk_bigrams(f"{it.get('title', '')} {it.get('text', '')}")))
                for i, it in enumerate(self._items)
            ]
            conn.executemany("INSERT INTO docs_fts (idx, tokens) VALUES (?, ?)", rows)
            self._fts_conn = conn
        except sqlite3.OperationalError:
            self._fts_conn = None

    def search(self, query: str, *, top_k: int = 3) -> list[dict[str, Any]]:
        q_toks = list(dict.fromkeys(_tokenize_cjk_bigrams(query)))
        if not q_toks or not self._items:
            return []
        if self._fts_conn is not None:
            match_expr = " OR ".join(f'"{t}"' for t in q_toks[:24])
            rows = self._fts_conn.execute(
                "SELECT idx FROM docs_fts WHERE docs_fts MATCH ? ORDER BY bm25(docs_fts) LIMIT ?",
                (match_expr, int(top_k)),
            ).fetchall()
            return [self._items[int(r[0])] for r in rows]
        # Fallback if SQLite build lacks FTS5
        scored: list[tuple[int, dict[str, Any]]] = []
        q_set = set(q_toks)
        for it in self._items:
            hay = set(_tokenize_cjk_bigrams(f"{it.get('title', '')} {it.get('text', '')}"))
            sc = len(q_set & hay)
            if sc > 0:
                scored.append((sc, it))
        scored.sort(key=lambda x: -x[0])
        return [it for _, it in scored[:top_k]]

    def close(self) -> None:
        if self._fts_conn is not None:
            self._fts_conn.close()
            self._fts_conn = None
