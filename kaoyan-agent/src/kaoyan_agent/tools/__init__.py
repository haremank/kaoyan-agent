"""Agent 工具注册表（真实实现随步骤逐步替换存根）。

约定：
- 每个工具是纯函数，输入输出均为可 JSON 化结构；
- 数值类工具只从 DB 溯源字段读取，LLM 永不生成数字；
- 存根返回空结果，graph 节点按「未收录」路径处理，不造数。
"""
from __future__ import annotations

from typing import Any

from .base import TOOL_REGISTRY, register
from .db import (
    catalog_search, list_category_majors, list_facets,
    query_admission_difficulty, query_faceted_db, query_plan_2027,
    query_program_duration, query_program_tuition, query_retest_unit,
    query_school_db, query_subject_changes, resolve_major_category_meta,
    search_schools,
)
from .subject import search_by_subject, resolve_subject
from .fts import fts_search
from .official_index import official_search
from ..verifier import evidence_check
from ..engine import run_checks_tool as run_checks, pool_prior_tool as pool_prior, \
    score_card_tool as score_card

TOOL_REGISTRY["query_school_db"] = query_school_db
TOOL_REGISTRY["query_faceted_db"] = query_faceted_db
TOOL_REGISTRY["list_facets"] = list_facets
TOOL_REGISTRY["query_plan_2027"] = query_plan_2027
TOOL_REGISTRY["query_program_tuition"] = query_program_tuition
TOOL_REGISTRY["query_program_duration"] = query_program_duration
TOOL_REGISTRY["query_retest_unit"] = query_retest_unit
TOOL_REGISTRY["query_admission_difficulty"] = query_admission_difficulty
TOOL_REGISTRY["query_subject_changes"] = query_subject_changes
TOOL_REGISTRY["catalog_search"] = catalog_search
TOOL_REGISTRY["search_schools"] = search_schools
TOOL_REGISTRY["fts_search"] = fts_search
TOOL_REGISTRY["official_search"] = official_search
TOOL_REGISTRY["run_checks"] = run_checks
TOOL_REGISTRY["pool_prior"] = pool_prior
TOOL_REGISTRY["score_card"] = score_card
TOOL_REGISTRY["list_category_majors"] = list_category_majors
TOOL_REGISTRY["evidence_check"] = evidence_check
TOOL_REGISTRY["search_by_subject"] = search_by_subject

__all__ = ["query_school_db", "query_faceted_db", "list_facets",
           "list_category_majors", "resolve_major_category_meta",
           "query_plan_2027", "query_program_tuition", "query_program_duration",
           "query_retest_unit",
           "query_admission_difficulty", "query_subject_changes",
           "catalog_search", "search_schools", "fts_search", "official_search",
           "run_checks", "pool_prior", "score_card", "evidence_check",
           "search_by_subject", "resolve_subject", "register",
           "TOOL_REGISTRY"]

