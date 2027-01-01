# -*- coding: utf-8 -*-
"""Epoch 分块冻结历史窗口（替换每轮右移的滑动窗口，保护多轮 KV Cache 前缀）。

核心数学契约（trigger = 2*(k+m), keep = 2*k, step = trigger - keep = 2*m）：
- 传入线程累计消息数 total_msgs (N) 时，按固定步长 step 计算冻结起点：
    start = 0                                 if N <= trigger
    start = ((N - keep - 1) // step) * step   if N > trigger
  在连续 m 轮追加期间 start 恒定不变（messages[1..] 只追加不位移），每满 m 轮仅跳变 1 次。
- 回滚开关：KAUYAN_EPOCH_TRIM=0 回退旧滑动截断逻辑。
"""
from __future__ import annotations

import os


def epoch_trim_enabled() -> bool:
    return (os.environ.get("KAUYAN_EPOCH_TRIM", "1").strip().lower()
            not in ("0", "false", "no", "off"))


def epoch_start_offset(total_msgs: int, trigger: int = 20, keep: int = 12) -> int:
    """返回当前 Epoch 窗口在完整线程历史中的起始偏移量（偶数对齐完整 QA 轮次）。"""
    n = max(0, int(total_msgs))
    trig = max(2, int(trigger))
    kp = max(2, min(int(keep), trig))
    if n <= trig:
        return 0
    step = max(2, ((trig - kp) // 2) * 2)
    return max(0, ((n - kp - 1) // step) * step)


def epoch_slice_history(
    hist: list[dict],
    *,
    total_msgs: int | None = None,
    trigger: int = 20,
    keep: int = 12,
) -> list[dict]:
    """按 Epoch 分块冻结返回应送入 LLM 的历史切片。

    - 若 total_msgs 为 None（无累计计数调用方/单测），保持旧块截断语义：
      len(hist) <= trigger 原样返回，否则返回最近偶数对齐 keep 条。
    - 若 total_msgs 提供真实累计消息数 N，则计算冻结偏移 start 并相对于
      当前缓冲区起点 buf_base = max(0, N - len(hist)) 切片，确保 m 轮内严格只追加。
    """
    items = list(hist or [])
    if not items:
        return []
    kp = keep if keep % 2 == 0 else keep + 1
    if not epoch_trim_enabled():
        return items[-kp:] if len(items) > trigger else items
    if total_msgs is None:
        return items[-kp:] if len(items) > trigger else items
    n = max(len(items), int(total_msgs))
    start = epoch_start_offset(n, trigger=trigger, keep=kp)
    buf_base = n - len(items)
    rel_start = max(0, start - buf_base)
    # F-03：奇偶失步兜底，确保历史切片从 role=='user' 开始，避免破坏严格交替
    while rel_start < len(items) and items[rel_start].get("role") not in (None, "user"):
        rel_start += 1
    return items[rel_start:]
