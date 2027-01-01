# -*- coding: utf-8 -*-
"""W5c：受限 ReAct 内层（PLAN-KAOYAN-W5C-20261129-01）。

外层 planner/router/verifier/audit 管权限/路由/兜底不变；本模块只给 L2
官方索引检索 / L3 联网检索提供一个**局部**循环控制器：
- MAX_STEPS=4（含首搜），步数写 meta `react_steps_used`；
- 工具白名单 = 注入的 callable 字典（默认 official_search/web_search/query_*），
  白名单外 action 一律拒绝；
- 控制器输出严格 JSON `{action:"search"|"stop", query:str}`（stop 可缺 query），
  非法/自由文本 fail-closed 停步走兜底（禁自由文本工具调用，收敛间接提示注入面）；
- 每步观察过 `_web_safe` 围栏 + ≤450 字截断后再回喂；
- 步间墙钟预算 L2≤6s / L3≤15s（每步开始前查累计耗时），超时停步走兜底；
- 循环耗尽 → 返回已观察结果 + `missing`/`budget_exhausted`，由既有节点兜底
  （ReAct 是增强不是依赖，永不抛错打断答案）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

from . import years as _years

MAX_STEPS = 4
OBS_MAX_CHARS = 450
WALL_L2_S = 6.0
WALL_L3_S = 15.0


def enabled(stage: str) -> bool:
    """flags 默认 0（灰度关）——秒级回退等价旧路径。"""
    key = "KY_REACT_L2" if stage == "l2" else "KY_REACT_L3"
    return os.environ.get(key, "0").strip().lower() in ("1", "true", "on")


def write_ledger(*, stage: str, steps_used: int, writer,
                 channel: str | None = None,
                 prompt_tokens: int = 0,
                 completion_tokens: int = 0,
                 usage_source: str | None = None) -> bool:
    """C1：把 ReAct 步数及可选 LLM 通道/Token 记入 cost_ledger_daily(stage=react_l2/react_l3)。

    writer(stage, steps_used, ...) -> bool 由调用方注入（解耦 DB/owner）。
    兼容旧 2 参 writer(stage, steps_used) 签名；无真实 token 时诚实标 unpriced。
    fail-open：writer 异常不影响答案。
    """
    if steps_used <= 0:
        return False
    try:
        try:
            return bool(writer(
                stage, steps_used,
                channel=channel,
                prompt_tokens=max(0, int(prompt_tokens or 0)),
                completion_tokens=max(0, int(completion_tokens or 0)),
                usage_source=usage_source,
            ))
        except TypeError:
            return bool(writer(stage, steps_used))
    except Exception:
        return False


def safe_observe(text: str, web_safe) -> str:
    """每步观察先过注入围栏再截断（P2-1）。"""
    return web_safe(str(text or ""))[:OBS_MAX_CHARS]


def parse_action(raw: str) -> dict | None:
    """严格 JSON 白名单动作解析（支持任意键顺序）；允许剥离 ```json 代码围栏，自由文本 fail-closed。"""
    if not raw:
        return None
    txt = raw.strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.I | re.S).strip()
    if not (txt.startswith("{") and txt.endswith("}")):
        return None
    try:
        obj = json.loads(txt)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    keys = list(obj.keys())
    # 严格字段白名单（支持任意 JSON 键顺序，与 docstring 语义一致）
    if not keys or "action" not in obj or not set(keys).issubset({"action", "query"}):
        return None
    action = obj.get("action")
    if action not in ("search", "grep", "recall_user_memory", "stop") or not isinstance(action, str):
        return None
    if "query" not in obj:
        if action != "stop":
            return None
        query = ""
    else:
        raw_q = obj.get("query")
        if not isinstance(raw_q, str):
            return None
        query = raw_q
    if len(query) > 200:
        return None
    if action in ("grep", "recall_user_memory") and not query:
        return None
    return {"action": action, "query": query}


def _call_llm_with_deadline(llm, msg: list[dict], timeout_s: float,
                            should_stop=None, meta_out: dict | None = None) -> str:
    """受剩余墙钟预算约束的可取消单步 LLM 调用，超时/取消立即断开在途 HTTP 流连接。"""
    from .llm import run_with_cancel_deadline

    def _run(step_cancel: threading.Event) -> dict:
        parts: list[str] = []
        channel_name: str | None = None
        usage_acc: dict = {}
        for item in llm.stream(msg):
            if step_cancel.is_set() or (should_stop is not None and should_stop()):
                step_cancel.set()
                break
            if isinstance(item, tuple) and len(item) == 2:
                kind, chunk = item
                if kind == "content" and chunk:
                    parts.append(str(chunk))
                elif kind == "channel" and chunk:
                    channel_name = str(chunk)
                elif kind == "usage" and isinstance(chunk, dict):
                    usage_acc.update(chunk)
        return {"text": "".join(parts), "channel": channel_name, "usage": usage_acc}

    result_box = run_with_cancel_deadline(
        _run,
        timeout_s,
        should_stop=should_stop,
        thread_name="react-llm-step",
        cancelled_msg="react step cancelled",
        timeout_msg="react step timeout" if timeout_s > 0 else "react step budget exhausted",
    )
    if meta_out is not None:
        if result_box.get("channel"):
            meta_out["channel"] = result_box["channel"]
        u = result_box.get("usage") or {}
        if u:
            meta_out["usage"] = u
    return str(result_box.get("text") or "")


def run_loop(*, stage: str, question: str, initial_query: str, tools: dict,
             web_safe, llm=None, max_steps: int = MAX_STEPS,
             wall_s: float | None = None,
             stop_on_parse_fail: bool = False,
             should_stop=None) -> dict:
    """受限循环：返回 {observations:[str], steps_used, stop_reason, queries:[str]}。

    tools: {name: callable(query)->dict|str}——只调白名单内的键；
    llm: 可选，有 .stream(messages) 产控制器 JSON；无则退化为「首搜 + 观察词
    改写再搜」的确定性循环（零 LLM 成本，等价既有 L2 骨架）。
    """
    # C2 墙钟语义 = 步间预算：每步**开始前**累计耗时超 wall 即停步降级；
    # 单步内 fn(q) 阻塞不可中断（工具自身超时归 tools/web.py 管，_post_json 30s
    # 属外部依赖最坏路径）。flags 默认 0，灰度期以实际工具延迟评估是否需硬中断。
    wall = wall_s if wall_s is not None else (WALL_L2_S if stage == "l2" else WALL_L3_S)
    t0 = time.monotonic()
    observations: list[str] = []
    queries: list[str] = []
    raw_rows: list[dict] = []          # 保留原始结构化结果（含 url，供引用卡）
    q = initial_query
    cur_action = "search"
    stop_reason = "budget_exhausted"
    seen_queries: set[str] = set()
    llm_channel: str | None = None
    llm_prompt_tokens = 0
    llm_completion_tokens = 0
    exact_steps = 0
    estimated_steps = 0
    llm_calls = 0
    for step in range(1, max_steps + 1):
        if should_stop is not None and should_stop():
            stop_reason = "cancelled"
            break
        if time.monotonic() - t0 > wall:
            stop_reason = "wall_timeout"
            break
        q_key = f"{cur_action}:{q}"
        if q_key in seen_queries:
            stop_reason = "duplicate_query"
            break
        seen_queries.add(q_key)
        if cur_action == "grep":
            fn = tools.get("grep_official_chunks")
        elif cur_action == "recall_user_memory":
            fn = tools.get("recall_user_memory")
        else:
            fn = tools.get("official_search" if stage == "l2" else "web_search")
        if fn is None or not callable(fn):
            stop_reason = "no_tool"
            break
        try:
            raw = fn(q)
        except Exception:
            stop_reason = "tool_error"
            break
        if should_stop is not None and should_stop():
            stop_reason = "cancelled"
            break
        # 归一观察：dict 取 rows/text/snippets，str 直接用（透传 top_rerank_score 便于感知置信度）
        top_rr = None
        if isinstance(raw, dict):
            rows = raw.get("rows") or raw.get("results") or []
            for r in rows:
                if isinstance(r, dict) and r.get("url"):
                    if "text" not in r and r.get("matched_line"):
                        r = {**r, "text": r["matched_line"]}
                    raw_rows.append(r)
            for r in rows[:3]:
                if isinstance(r, dict) and r.get("rerank_score") is not None:
                    top_rr = r.get("rerank_score")
                    break
            blob = " ".join(str(r.get("text") or r.get("matched_line") or r.get("snippet") or r.get("title") or "")
                            for r in rows[:8]) if rows else str(raw.get("text") or "")
        else:
            blob = str(raw)
        observations.append(safe_observe(blob, web_safe))
        queries.append(q)
        if len(observations) >= max_steps:
            break
        # 下一步动作：LLM 控制器（严格 JSON + 完整轨迹 + 单步硬超时）或确定性改写
        nxt = None
        llm_attempted = False
        if llm is not None:
            remaining_s = wall - (time.monotonic() - t0)
            if remaining_s <= 0.05:
                stop_reason = "wall_timeout"
                break
            llm_attempted = True
            try:
                rr_hint = f"\n最高精排分：{top_rr}" if top_rr is not None else ""
                has_grep = callable(tools.get("grep_official_chunks"))
                has_mem = callable(tools.get("recall_user_memory"))
                _acts = ['"search"']
                if has_grep:
                    _acts.append('"grep"')
                if has_mem:
                    _acts.append('"recall_user_memory"')
                _acts.append('"stop"')
                _extra_desc = ""
                if has_grep:
                    _extra_desc += " grep 仅用于精确正则抽提规则/数字行。"
                if has_mem:
                    _extra_desc += " recall_user_memory 仅用于回溯该用户本人历史偏好/改口记录。"
                sys_prompt = f'只输出 {{"action":{"|".join(_acts)},"query":"..."}}，不要自由文本。{_extra_desc}'
                traj_lines = [
                    f"第{i + 1}步查询：{queries[i]}\n观察：{observations[i][:240]}"
                    for i in range(len(observations))
                ]
                msg = [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": f"问题：{question}{rr_hint}\n已执行轨迹：\n" + "\n---\n".join(traj_lines)},
                ]
                step_meta: dict = {}
                llm_calls += 1
                out = _call_llm_with_deadline(
                    llm, msg, remaining_s,
                    should_stop=should_stop, meta_out=step_meta,
                )
                if step_meta.get("channel"):
                    llm_channel = str(step_meta["channel"])
                su = step_meta.get("usage") or {}
                pt = su.get("prompt_tokens") if su.get("prompt_tokens") is not None else su.get("input_tokens")
                ct = su.get("completion_tokens") if su.get("completion_tokens") is not None else su.get("output_tokens")
                if pt is not None or ct is not None:
                    exact_steps += 1
                    llm_prompt_tokens += max(0, int(pt or 0))
                    llm_completion_tokens += max(0, int(ct or 0))
                else:
                    # 无上游 usage 块时按消息与输出长度做诚实估算
                    estimated_steps += 1
                    llm_prompt_tokens += max(1, sum(len(str(m.get("content") or "")) for m in msg))
                    llm_completion_tokens += max(1, len(out or ""))
                nxt = parse_action(out)
                if nxt and nxt["action"] == "grep" and not has_grep:
                    nxt = None
                if nxt and nxt["action"] == "recall_user_memory" and not has_mem:
                    nxt = None
            except InterruptedError:
                stop_reason = "cancelled"
                break
            except TimeoutError:
                stop_reason = "wall_timeout"
                break
            except Exception:
                nxt = None
        if nxt is None:
            if llm_attempted and stop_on_parse_fail:
                stop_reason = "llm_parse_stop"
                break
            if not observations[-1]:
                stop_reason = "no_observation"
                break
            cur_action = "search"
            q = _rewrite(q, question)
            continue
        if nxt["action"] == "stop":
            stop_reason = "stop"
            break
        cur_action = nxt["action"]
        q = nxt["query"] or _rewrite(q, question)
    if llm_calls <= 0 or (exact_steps == 0 and estimated_steps == 0):
        llm_usage_source = "unpriced"
    elif exact_steps > 0 and estimated_steps > 0:
        llm_usage_source = "mixed"
    elif exact_steps > 0:
        llm_usage_source = "exact"
    else:
        llm_usage_source = "estimated"
    return {"observations": observations, "steps_used": len(observations),
            "stop_reason": stop_reason, "queries": queries,
            "raw_rows": raw_rows,
            "llm_channel": llm_channel,
            "llm_calls": llm_calls,
            "llm_prompt_tokens": llm_prompt_tokens,
            "llm_completion_tokens": llm_completion_tokens,
            "llm_usage_source": llm_usage_source,
            "wall_ms": round((time.monotonic() - t0) * 1000, 1)}


_ANY_YEAR_RE = re.compile(r"(?<!\d)(?:199\d|20[1-3]\d)(?!\d)(?![元人分名万千亿条个所])")


def _rewrite(q: str, question: str, latest_year: int | None = None) -> str:
    """确定性 query 改写（零 LLM）——加年份/分数线线索，不引入新实体。

    年份只在问题本身不含任何年份时才追加（S0-c）。此前写死「不含 2026 且不含
    2025 才追加 2026」，问 2027 或 2024 时会把搜索词污染成 2026。"""
    parts = [q]
    if "院线" not in q and "分数线" not in q:
        parts.append("复试线 录取名单")
    if not _ANY_YEAR_RE.search(q):
        parts.append(str(int(latest_year or _years.HIST_LATEST_FALLBACK)))
    return " ".join(dict.fromkeys(parts))[:200]
