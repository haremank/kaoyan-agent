# -*- coding: utf-8 -*-
"""MEM-LLM-20261122-01 S2：结果审核（audit_verify）。

LLM 对照用户问题与查询槽位审核结果行：match / mismatch（带修正槽位）/
insufficient。fail-open：LLM 失败/超时/解析失败一律 skip（不比现状差）。
预算：行摘要 ≤2000 字符，effort low。重派由调用方执行（上限 1）。
观测：bump(stage, outcome) 计数进 /api/metrics（Q6 观测面，不泄漏通道名）。
"""
from __future__ import annotations

import json
import os
import re

_MAX_DATA = 2000
# fixed_slots 白名单（Q1：防 LLM 幻觉槽位直进 State）
_SLOT_KEYS = ("school", "major_code", "major_codes", "year",
              "year_from", "year_to")
_METRICS: dict[str, int] = {}


def enabled() -> bool:
    """KY_AUDIT_VERIFY=0 热回滚开关（v3 D3）。"""
    return os.environ.get("KY_AUDIT_VERIFY", "1").lower() not in ("0", "false", "no")


def bump(stage: str, outcome: str) -> None:
    """kaoyan_llm_stage_total{stage,outcome} 计数（跨 worker 启用时同步累加至 ephemeral.db）。"""
    try:
        key = f"{stage}|{outcome}"
        _METRICS[key] = _METRICS.get(key, 0) + 1
        from . import ephemeral_state
        ephemeral_state.metrics_inc_batch({f"audit:{key}": 1})
    except Exception:
        pass


def snapshot() -> dict[str, int]:
    snap = dict(_METRICS)
    try:
        from . import ephemeral_state
        if ephemeral_state.cross_worker_enabled():
            agg = ephemeral_state.metrics_snapshot("audit:")
            if agg:
                # F-05：跨 worker 模式以 ephemeral_state 为单一真源，避免库轮换后混用新旧计数
                snap = {k[len("audit:"):]: int(v) for k, v in agg.items()}
    except Exception:
        pass
    return snap


def llm_rate(floor: float = 0.9) -> bool:
    """LLM 参与率跌破阈值告警判定（Q6）。规则快路径与无行 skipped 不计入分母，无 LLM 样本时视为健康。"""
    snap = snapshot()
    ok = sum(v for k, v in snap.items() if k.endswith("|llm"))
    total = sum(
        v for k, v in snap.items()
        if not k.endswith("|rule_fastpath") and not k.endswith("|skipped")
    )
    return total == 0 or (ok / total) >= floor


def _row_digest(rows: list[dict] | None, limit: int = 12) -> str:
    lines = []
    for r in (rows or [])[:limit]:
        lines.append("|".join(str(r.get(k) or "") for k in
                              ("school", "major_code", "major_name",
                               "year", "yuanxian", "subject_combo")))
    return "\n".join(lines)[:_MAX_DATA]


def _fixed_slots(obj: dict) -> dict:
    out: dict = {}
    for k in _SLOT_KEYS:
        v = obj.get(k)
        if v is None or v == "":
            continue
        if k == "major_codes":
            if isinstance(v, list) and all(isinstance(x, (str, int)) for x in v):
                out[k] = [str(x) for x in v][:12]
            continue
        if k in ("year", "year_from", "year_to"):
            s = re.findall(r"\d{4}", str(v))
            if s:
                out[k] = int(s[0])
            continue
        out[k] = str(v)[:60]
    return out


_COMPLEX_AUDIT_Q_RE = re.compile(
    r"对比|比较|区别|哪个|哪所|推荐|趋势|走势|近\s*[二两三四五六七八九十\d]+\s*年|"
    r"历年|相比|变化|涨幅|跌幅|还是|和|与|及|以及|分别|同时|调剂|学费|学制|复录比|报录比|均分|压分|参考书|复试科目"
)


def _deterministic_match(slots: dict, rows: list[dict] | None, question: str = "") -> bool:
    """Rank #1 规则快路径（R3-RES-02 收窄版）：
    仅允许无多维/对比/区间/跨年词的简单「单校 + 精确单年」查分且全行精确匹配时免调 LLM。"""
    if os.environ.get("KY_AUDIT_FASTPATH", "1").strip().lower() in ("0", "false", "off", "no"):
        return False
    if not rows or not isinstance(slots, dict):
        return False
    q_s = str(question or "").strip()
    if q_s:
        if _COMPLEX_AUDIT_Q_RE.search(q_s):
            return False
        q_years = set(re.findall(r"(?<!\d)(20\d{2})(?!\d)", q_s))
        if len(q_years) > 1:
            return False
    s_school = str(slots.get("school") or "").strip()
    s_code = str(slots.get("major_code") or "").strip()
    s_codes = {str(x).strip() for x in (slots.get("major_codes") or []) if str(x).strip()}
    s_year = slots.get("year")
    s_yf, s_yt = slots.get("year_from"), slots.get("year_to")
    # 严禁区间、多校、多专业码或漏抽专业码走快路径（防“问专业名/408但槽位漏码”误放行）
    if not s_school or s_year is None or s_yf is not None or s_yt is not None:
        return False
    if not s_code and not s_codes:
        return False
    if len(s_codes) > 1:
        return False
    try:
        target_y = int(s_year)
    except (TypeError, ValueError):
        return False
    if q_s:
        q_years = set(re.findall(r"(?<!\d)(20\d{2})(?!\d)", q_s))
        if q_years and str(target_y) not in q_years:
            return False
    for r in rows[:24]:
        if not isinstance(r, dict):
            return False
        if str(r.get("school") or "").strip() != s_school:
            return False
        rc = str(r.get("major_code") or "").strip()
        if s_code and rc != s_code:
            return False
        if s_codes and not s_code and rc not in s_codes:
            return False
        ry = r.get("year")
        if ry is None:
            return False
        try:
            if int(ry) != target_y:
                return False
        except (TypeError, ValueError):
            return False
    return True


def audit_verify(llm, question: str, slots: dict, rows: list[dict] | None,
                 effort: str = "low") -> dict:
    """返回 {"verdict": match|mismatch|insufficient|skip,
             "fixed_slots": {...}, "reason": str, "stage": llm|rule_fastpath|skipped|no_rows|error|bad_json}"""
    if not enabled():
        bump("verify", "skipped")
        return {"verdict": "skip", "stage": "skipped"}
    data = _row_digest(rows)
    if not data:
        bump("verify", "skipped")
        return {"verdict": "skip", "stage": "no_rows"}
    if _deterministic_match(slots or {}, rows, question=question):
        bump("verify", "rule_fastpath")
        return {"verdict": "match", "fixed_slots": {}, "reason": "确定性单校单年精确匹配快路径", "stage": "rule_fastpath"}
    system = (
        "你是考研问答系统的查询结果审核员。对照用户问题与查询槽位，判断结果行"
        "是否回答了问题。只输出一行 JSON："
        '{"verdict":"match|mismatch|insufficient","fixed_slots":{},"reason":"不超过40字"}。'
        "mismatch 仅在槽位明显错时给出（如问 A 校返回 B 校、问 2027 返回 2023、"
        "问 408 相关返回无关专业）；fixed_slots 只含修正后的槽位键（school/"
        "major_code/major_codes/year/year_from/year_to）。insufficient=结果与"
        "问题相关但明显不完整。不要编造数据，不确定就 match。")
    user = (f"问题：{question}\n槽位：{json.dumps(slots, ensure_ascii=False)}\n"
            f"结果行（school|major_code|major_name|year|yuanxian|combo）：\n{data}")
    try:
        # LLMSTREAM-FIX-20261124-01：stream() 产出 (kind, text) 二元组，
        # 必须经 collect_text 取 content——此前按裸元素 join 元组抛
        # TypeError 被下方吞成 bad_json，真实通道下审核从未成功过。
        from .llm import cache_call_kind, collect_text
        with cache_call_kind("verify"):
            raw = collect_text(
                llm, [{"role": "system", "content": system},
                      {"role": "user", "content": user}], effort=effort)
    except Exception:
        bump("verify", "error")
        return {"verdict": "skip", "stage": "error"}
    try:
        dec = json.JSONDecoder()
        obj = {}
        start = raw.find("{")
        while start != -1:
            try:
                parsed, _ = dec.raw_decode(raw, start)
                if isinstance(parsed, dict) and "verdict" in parsed:
                    obj = parsed
                    break
            except Exception:
                pass
            start = raw.find("{", start + 1)
        verdict = obj.get("verdict")
        if verdict not in ("match", "mismatch", "insufficient"):
            bump("verify", "bad_json")
            return {"verdict": "skip", "stage": "bad_json"}
        bump("verify", "llm")
        return {"verdict": verdict,
                "fixed_slots": _fixed_slots(obj.get("fixed_slots") or {}),
                "reason": str(obj.get("reason") or "")[:80],
                "stage": "llm"}
    except Exception:
        bump("verify", "bad_json")
        return {"verdict": "skip", "stage": "bad_json"}
