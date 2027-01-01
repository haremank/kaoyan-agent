# -*- coding: utf-8 -*-
"""双轨受限顶层 Agentic Planner（仅服务 `lane == "deep"` 复合多工具决策题）。

设计纪律：
- 快轨（80% 单跳查分/单校直答）继续走既有确定性图，零延迟增加；
- 本模块默认灰度关闭（`KY_AGENTIC_DEEP=0`），显式开启后才对复合题放行；
- 最多 `MAX_STEPS=3`、墙钟预算 `15.0s`、5 个只读白名单工具；
- 严禁自由文本工具调用、严禁写工具；异常/解析失败/超时 fail-closed 回退确定性图。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable

MAX_STEPS = 3
WALL_BUDGET_S = 15.0
OBS_MAX_CHARS = 500

ALLOWED_TOOLS: tuple[str, ...] = (
    "query_score_panel",
    "search_official_docs",
    "grep_official_rules",
    "forecast_risk_ranking",
    "web_verify",
)

_PLANNER_SYS = (
    "你是考研数据问答的深轨规划控制器。每步只输出严格 JSON：\n"
    '{"action":"<tool>|finish","args":{...}}\n'
    f"可选只读工具仅限：{', '.join(ALLOWED_TOOLS)}。\n"
    "要求：最多 3 步；信息够回答时立即输出 {\"action\":\"finish\",\"args\":{}}；"
    "禁止输出任何自由文本解释或白名单外工具名。"
)


def enabled() -> bool:
    return os.environ.get("KY_AGENTIC_DEEP", "0").strip().lower() in ("1", "true", "on", "yes")


def parse_step(raw: str) -> dict[str, Any] | None:
    """严格 JSON 白名单动作解析，自由文本/非法工具/非 dict args 一律 fail-closed。"""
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
    if not isinstance(obj, dict) or set(obj.keys()) - {"action", "args"}:
        return None
    action = obj.get("action")
    if not isinstance(action, str) or action not in (*ALLOWED_TOOLS, "finish"):
        return None
    args = obj.get("args", {})
    if not isinstance(args, dict) or len(args) > 12:
        return None
    # 浅层体积/嵌套护栏：避免恶意/失控参数消耗工具与序列化资源
    try:
        if len(json.dumps(args, ensure_ascii=False)) > 1000:
            return None
    except (TypeError, ValueError):
        return None
    return {"action": action, "args": args}


def _call_llm_step(llm: Any, messages: list[dict], timeout_s: float,
                   should_stop: Callable[[], bool] | None = None) -> str:
    from .llm import run_with_cancel_deadline

    def _run(step_cancel: threading.Event) -> str:
        out: list[str] = []
        for item in llm.stream(messages, effort="low"):
            if step_cancel.is_set() or (should_stop is not None and should_stop()):
                step_cancel.set()
                break
            if isinstance(item, tuple) and len(item) == 2 and item[0] == "content" and item[1]:
                out.append(str(item[1]))
        return "".join(out)

    return str(run_with_cancel_deadline(
        _run,
        timeout_s,
        should_stop=should_stop,
        thread_name="agentic-llm-step",
        cancelled_msg="agentic step cancelled",
        timeout_msg="agentic step timeout" if timeout_s > 0 else "agentic step deadline",
    ) or "")


def run_deep_plan(
    *,
    question: str,
    tools: dict[str, Callable[[dict[str, Any]], Any]],
    llm: Any,
    web_safe: Callable[[str], str] = lambda s: s,
    max_steps: int = MAX_STEPS,
    wall_s: float = WALL_BUDGET_S,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """执行受限多工具只读规划环，返回轨迹、汇总观察与停步原因（永不抛错打断答案）。"""
    t0 = time.monotonic()
    allowed = {k: v for k, v in tools.items() if k in ALLOWED_TOOLS and callable(v)}
    if not allowed or llm is None:
        return {"steps": [], "observations": [], "stop_reason": "disabled_or_no_tool", "fallback": True, "wall_ms": 0.0}

    steps: list[dict[str, Any]] = []
    observations: list[str] = []
    raw_results: list[dict[str, Any]] = []
    seen_calls: set[str] = set()
    stop_reason = "budget_exhausted"
    fallback = False

    for step_idx in range(1, max(1, min(max_steps, MAX_STEPS)) + 1):
        rem = wall_s - (time.monotonic() - t0)
        if rem <= 0.05:
            stop_reason = "wall_timeout"
            break
        traj = [
            f"第{i + 1}步 {s['action']}({json.dumps(s['args'], ensure_ascii=False)}) -> {observations[i]}"
            for i, s in enumerate(steps)
        ]
        user_msg = f"问题：{question}\n可用工具：{', '.join(sorted(allowed))}"
        if traj:
            user_msg += "\n已执行轨迹：\n" + "\n".join(traj)
        try:
            raw = _call_llm_step(
                llm,
                [{"role": "system", "content": _PLANNER_SYS}, {"role": "user", "content": user_msg}],
                rem,
                should_stop=should_stop,
            )
        except InterruptedError:
            stop_reason = "cancelled"
            fallback = step_idx == 1
            break
        except TimeoutError:
            stop_reason = "wall_timeout"
            fallback = step_idx == 1
            break
        except Exception:
            stop_reason = "llm_error"
            fallback = step_idx == 1
            break

        parsed = parse_step(raw)
        if parsed is None:
            stop_reason = "parse_fail_closed"
            fallback = step_idx == 1
            break
        action = parsed["action"]
        if action == "finish":
            stop_reason = "finish"
            break
        fn = allowed.get(action)
        if fn is None:
            stop_reason = "tool_not_allowed"
            fallback = step_idx == 1
            break
        call_key = f"{action}:{json.dumps(parsed['args'], ensure_ascii=False, sort_keys=True)}"
        if call_key in seen_calls:
            stop_reason = "duplicate_call"
            break
        seen_calls.add(call_key)
        try:
            res = fn(parsed["args"])
        except Exception as e:
            observations.append(f"[tool_error:{type(e).__name__}]")
            steps.append(parsed)
            continue
        txt = json.dumps(res, ensure_ascii=False) if isinstance(res, (dict, list)) else str(res or "")
        safe_obs = web_safe(txt)[:OBS_MAX_CHARS]
        steps.append(parsed)
        observations.append(safe_obs)
        raw_results.append({"tool": action, "args": parsed["args"], "result": res})

    return {
        "steps": steps,
        "observations": observations,
        "raw_results": raw_results,
        "steps_used": len(steps),
        "stop_reason": stop_reason,
        "fallback": fallback,
        "wall_ms": round((time.monotonic() - t0) * 1000, 1),
    }
