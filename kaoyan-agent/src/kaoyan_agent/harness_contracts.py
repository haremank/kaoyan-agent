"""Typed Pydantic v2 boundary contracts for Harness v2 shadow/cutover integration.

Feature flag: `KY_HARNESS_V2 = 0 | shadow | 1` (default `0` for zero-risk rollout).
"""
from __future__ import annotations

import os
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

HarnessMode = Literal["0", "shadow", "1"]


def harness_v2_mode() -> HarnessMode:
    raw = os.environ.get("KY_HARNESS_V2", "0").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return "1"
    if raw == "shadow":
        return "shadow"
    return "0"


class RouteDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: str
    school: str | None = None
    major_code: str | None = None
    year: int | None = None
    needs_deep_verification: bool = False
    trigger_reasons: list[str] = Field(default_factory=list)


class ConflictDisclosure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolved: bool
    has_conflict: bool
    winner_source_id: str | None = None
    winner_value: str | None = None
    rationale: str = ""
    discarded_sources: list[str] = Field(default_factory=list)


class EvidenceEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str
    sources_count: int = Field(ge=0)
    official_edu_count: int = Field(ge=0)
    crag_grade: Literal["CORRECT", "AMBIGUOUS", "INCORRECT", "SKIPPED"] = "SKIPPED"
    adaptive_k_kept: int = Field(ge=0, default=0)
    conflict: ConflictDisclosure | None = None


class AnswerContract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route: RouteDecision
    evidence: EvidenceEnvelope
    answer_sha256_16: str
    has_citations: bool
    mode: HarnessMode = "shadow"


def adaptive_k_truncate(
    items: list[dict[str, Any]],
    *,
    score_key: str = "score",
    ratio: float = 0.70,
    min_k: int = 4,
    max_k: int = 15,
) -> list[dict[str, Any]]:
    """Adaptive-k truncation keeping items with score >= ratio * top1, clamped to [min_k, max_k]."""
    if not items:
        return []
    ranked = sorted(items, key=lambda x: float(x.get(score_key) or 0.0), reverse=True)
    top1 = float(ranked[0].get(score_key) or 0.0)
    if top1 <= 0.0:
        return ranked[: min(min_k, len(ranked))]
    cutoff = ratio * top1
    kept = [it for it in ranked if float(it.get(score_key) or 0.0) >= cutoff]
    target = min(max(len(kept), min_k), max_k)
    return ranked[: min(target, len(ranked))]


def build_shadow_telemetry(
    *,
    request_id: str,
    intent: str,
    question: str,
    school: str | None = None,
    major_code: str | None = None,
    year: int | None = None,
    citations: list[dict[str, Any]] | None = None,
    answer_text: str = "",
    crag_grade: str | None = None,
    conflict: bool | None = None,
) -> dict[str, Any]:
    """Build compact non-blocking telemetry snapshot comparing Harness v2 route vs legacy flow."""
    import hashlib

    from .harness_v2 import is_allowed_edu_url, needs_deep_verification

    need_deep, reasons = needs_deep_verification(question, major_code=major_code)
    cits = citations or []
    edu_cnt = sum(1 for c in cits if c.get("url") and is_allowed_edu_url(str(c["url"])))
    contract = AnswerContract(
        route=RouteDecision(
            intent=intent,
            school=school,
            major_code=major_code,
            year=year,
            needs_deep_verification=need_deep,
            trigger_reasons=list(reasons),
        ),
        evidence=EvidenceEnvelope(
            request_id=request_id,
            sources_count=len(cits),
            official_edu_count=edu_cnt,
            adaptive_k_kept=min(len(cits), 15),
        ),
        answer_sha256_16=hashlib.sha256(answer_text.encode("utf-8")).hexdigest()[:16],
        has_citations=bool(cits),
        mode=harness_v2_mode(),
    )
    out = contract.model_dump()
    if crag_grade is not None:
        out["crag_grade"] = crag_grade
    if conflict is not None:
        out["conflict"] = bool(conflict)
    return out
