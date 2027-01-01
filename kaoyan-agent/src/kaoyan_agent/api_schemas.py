# -*- coding: utf-8 -*-
"""KAOYAN-ARCH-OPT-20261228-02: 核心只读接口 OpenAPI 响应模型（零运行期开销，仅供 schema 契约导出）。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _OpenResp(BaseModel):
    model_config = ConfigDict(extra="allow")


class VersionResp(_OpenResp):
    commit: str | None = None
    source_tree_sha256: str | None = None
    dist_tree_sha256: str | None = None
    db_schema_version: int | None = None
    db_versions: dict[str, Any] = Field(default_factory=dict)
    crag_config_sha: str | None = None
    manifest_present: bool = False


class ReadyzResp(_OpenResp):
    status: str
    checks: dict[str, Any] = Field(default_factory=dict)
    db_versions: dict[str, Any] = Field(default_factory=dict)
    catalog_rev: str | None = None
    fts_rev: str | None = None
    crag_config_sha: str | None = None


class HealthzResp(_OpenResp):
    status: str
    ok: bool | None = None
    llm: bool | None = None
    chunks: int | None = None


class FacetsResp(_OpenResp):
    provinces: list[Any] = Field(default_factory=list)
    areas: list[Any] = Field(default_factory=list)
    years: list[int] = Field(default_factory=list)
    school_tiers: list[Any] = Field(default_factory=list)


class SchoolsResp(_OpenResp):
    prefix: str
    matches: list[Any] = Field(default_factory=list)


class MajorsResp(_OpenResp):
    prefix: str
    matches: list[Any] = Field(default_factory=list)


class FeaturesResp(_OpenResp):
    features: dict[str, bool] = Field(default_factory=dict)


class SearchResp(_OpenResp):
    school: str | None = None
    hits: list[dict[str, Any]] = Field(default_factory=list)
