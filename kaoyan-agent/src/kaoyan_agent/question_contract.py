# -*- coding: utf-8 -*-
"""O2：question contract（原问/检索问解耦 + 必答项确定性契约）。

纯函数模块：不读文件、不调 LLM、不连 DB，方便单测与灰度。契约只做
「问题结构」的确定性表达，不判断事实真伪（faithfulness 归 verifier/judge）。

启用开关：`KY_QUESTION_CONTRACT=1`；默认 0 时调用方保持旧行为。
"""
from __future__ import annotations

import os
import re

# 维度词表：与 roadmap §3.1 对齐的 7 个契约维度（确定性关键词匹配）。
DIMENSION_HINTS = (
    ("ratio", ("复录比", "报录比", "差额比", "难度", "难不难", "好不好考", "好考吗", "竞争")),
    ("quota", ("名额", "招生人数", "招多少人", "计划招生", "招生计划")),
    ("subjects", ("考试科目", "考什么", "考哪些", "考哪几门", "专业课", "初试科目", "科目")),
    ("trend", ("趋势", "走势", "近几年变化", "逐年变化", "近三年", "近两年", "近四年", "近五年")),
    ("plan", ("2027计划", "招生简章", "招生目录", "专业目录", "计划招生")),
    ("admission", ("拟录取", "录取名单", "录取最低", "录取均分")),
    ("score", ("院线", "分数线", "复试线", "国家线", "复试分数线")),
)
_KNOWN_DIMS = {name for name, _ in DIMENSION_HINTS} | {
    # 兼容 graph 既有维度（slots 里可能已带这些值）
    "tuition", "duration", "curriculum", "admitted_min", "admitted_avg",
    "bonus_policy", "special_program", "equal_edu", "scholarship", "retest_policy",
}

# 与 graph._WEB_INTENT_RE 同口径；不导入 graph，避免循环依赖。
_WEB_INTENT_RE = re.compile(
    r"联网|网上(查|搜|找)|网络搜索|网络检索|搜一下|搜索一下|上网查|帮我搜|"
    r"只(?:搜|查|找)|仅(?:搜|查|找)")
_SQL_RE = re.compile(r"\b(?:select|insert|update|delete|drop|create|alter)\b", re.I)
_YEAR_RE = re.compile(r"(?<!\d)(20[1-9]\d|2030)(?!\d)")
_CODE6_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_CODE4_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")

_NO_DATA_WORDS = ("未公布", "未发布", "未采集", "无数据", "暂无", "没有数据", "查不到")


def is_enabled() -> bool:
    """`KY_QUESTION_CONTRACT=1` 才启用；默认 0（旧行为）。"""
    return (os.environ.get("KY_QUESTION_CONTRACT") or "").strip() == "1"


def clean_search_query(q: str) -> str:
    """剥掉「联网/帮我搜」等检索意图词；空串回退原文。"""
    q = q or ""
    return _WEB_INTENT_RE.sub("", q).strip() or q


def detect_dimensions(question: str) -> list[str]:
    """问句 → 契约维度（按 DIMENSION_HINTS 顺序，空列表表示无显式维度）。"""
    s = question or ""
    return [name for name, words in DIMENSION_HINTS if any(w in s for w in words)]


def _dedupe(items) -> list:
    out = []
    for x in items:
        if x is None:
            continue
        x = str(x).strip()
        if x and x not in out:
            out.append(x)
    return out


def _years(question: str, slots: dict) -> list[int]:
    raw = [slots.get("year"), slots.get("year_from"), slots.get("year_to")]
    if not any(x is not None for x in raw):
        raw = _YEAR_RE.findall(question or "")
    out: list[int] = []
    for x in raw:
        try:
            y = int(x)
        except (TypeError, ValueError):
            continue
        if 2018 <= y <= 2030 and y not in out:
            out.append(y)
    return out


def _major_codes(question: str, slots: dict) -> list[str]:
    q = question or ""
    four = [c for c in _CODE4_RE.findall(q) if not (2018 <= int(c) <= 2030)]
    raw = [slots.get("major_code"), *(slots.get("major_codes") or []),
           *_CODE6_RE.findall(q), *four]
    return _dedupe(raw)


def _schools(slots: dict) -> list[str]:
    raw = [slots.get("school"), *(slots.get("multi_schools") or [])]
    for pair in slots.get("compare_pairs") or []:
        if isinstance(pair, dict):
            raw.append(pair.get("school"))
    return _dedupe(raw)


def _retrieval_query(question: str, slots: dict) -> str:
    rewritten = str(slots.get("rewritten_intent") or "").strip()
    if rewritten and not _SQL_RE.search(rewritten):
        return rewritten
    supplied = str(slots.get("retrieval_query") or "").strip()
    if supplied:
        return supplied
    return clean_search_query(question)


def build_question_contract(question: str, slots: dict | None = None) -> dict:
    """从原问 + 已解析槽位组装 question contract（JSON 可序列化）。"""
    question = question or ""
    slots = slots or {}
    schools = _schools(slots)
    years = _years(question, slots)
    major_codes = _major_codes(question, slots)
    dims = [d for d in (slots.get("dimensions") or []) if d in _KNOWN_DIMS]
    if not dims:
        dims = detect_dimensions(question)
    constraints = {
        "no_cross_year_fill": bool(years),
        "school_specific": bool(schools),
        "exact_major": bool(major_codes),
        "no_unsourced_number": True,
    }
    must_answer: list[str] = []
    must_answer += [f"school:{s}" for s in schools]
    must_answer += [f"year:{y}" for y in years]
    must_answer += [f"major_code:{c}" for c in major_codes]
    must_answer += [f"dimension:{d}" for d in dims]
    return {
        "original_user_question": question,
        "retrieval_query": _retrieval_query(question, slots),
        "required": {
            "schools": schools,
            "years": years,
            "major_codes": major_codes,
            "dimensions": dims,
        },
        "constraints": constraints,
        "must_answer": must_answer,
    }


def _has_school(answer: str, school: str) -> bool:
    if not answer or not school:
        return False
    if school in answer:
        return True
    short = school.replace("大学", "").replace("学院", "").replace("学校", "")
    return len(short) >= 2 and short in answer


def _citation_years(citations: list[dict]) -> set[int]:
    out: set[int] = set()
    for c in citations or []:
        try:
            if c.get("year") is not None:
                out.add(int(c["year"]))
        except (TypeError, ValueError):
            continue
    return out


def _citation_major_codes(citations: list[dict]) -> set[str]:
    return {str(c.get("major_code")) for c in citations or []
            if c.get("major_code") is not None}


def _has_no_data(answer: str) -> bool:
    return any(w in (answer or "") for w in _NO_DATA_WORDS)


def _check_item(key: str, answer: str, citations: list[dict]) -> bool:
    kind, _, value = key.partition(":")
    if kind == "school":
        return _has_school(answer, value)
    if kind == "year":
        return value in (answer or "") or int(value) in _citation_years(citations)
    if kind == "major_code":
        return value in (answer or "") or value in _citation_major_codes(citations)
    if kind == "dimension":
        words = dict(DIMENSION_HINTS).get(value, ())
        return any(w in (answer or "") for w in words)
    return False


def _check_constraint(name: str, contract: dict, answer: str,
                      citations: list[dict]) -> bool:
    req = contract.get("required") or {}
    if name == "no_cross_year_fill":
        years = set(req.get("years") or [])
        if not years:
            return True
        if _has_no_data(answer):
            return True
        cited = _citation_years(citations)
        return not cited or cited <= years
    if name == "school_specific":
        schools = req.get("schools") or []
        return not schools or all(_has_school(answer, s) for s in schools)
    if name == "exact_major":
        codes = set(req.get("major_codes") or [])
        if not codes:
            return True
        return bool(codes & _citation_major_codes(citations)) or any(
            c in (answer or "") for c in codes)
    if name == "no_unsourced_number":
        # 只做保守观测：有数字且无引用、又不是诚实无数据时记为不满足。
        has_digit = any(ch.isdigit() for ch in (answer or ""))
        return (not has_digit) or bool(citations) or _has_no_data(answer)
    return True


def score_answer(contract: dict, answer: str, citations: list[dict]) -> dict:
    """按契约算必答项覆盖率与约束满足率（0–1，附缺失清单）。"""
    must = contract.get("must_answer") or []
    missing = [k for k in must if not _check_item(k, answer or "", citations or [])]
    coverage = 1.0 if not must else round((len(must) - len(missing)) / len(must), 4)
    constraints = contract.get("constraints") or {}
    active = [k for k, v in constraints.items() if v]
    failed = [k for k in active
              if not _check_constraint(k, contract, answer or "", citations or [])]
    satisfaction = 1.0 if not active else round(
        (len(active) - len(failed)) / len(active), 4)
    return {
        "must_answer_coverage": coverage,
        "constraint_satisfaction": satisfaction,
        "details": {"missing": missing, "failed_constraints": failed},
    }
