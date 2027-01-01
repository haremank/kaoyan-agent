# -*- coding: utf-8 -*-
"""W5f/V2：统一对话后推荐追问引擎（规则先行 + 决策维度 + 库证可答性 + 去重重排）。

核心原则：
1. 严禁把后台运维/工单通知（kind='data_fix' 或纠错已核实标题）作为追问推荐；
2. 有明确院校上下文时，严禁跨校串入无关 feed 或全站无关 unanswered 热点；
3. 按已覆盖意图（covered_intents）与问句语义抑制原地重复推荐（刚问完复试线不推复试线，
   刚画完历年曲线不推近三年变化）；
4. 结合轻量库证可答性提示（catalog_hints），优先推荐库内确实有数据且能推进志愿决策的问题；
5. 统一输出 {text, intent_hint, category, label, reason, score}，JSON 与 SSE 共享唯一管道；
   默认 limit=3（保持旧调用契约），ask 链路可显式传 limit=4。
"""
from __future__ import annotations

import os
import re

from . import years as _years

FLAG = "KY_SUGGEST_FOLLOWUP"
MAX_PER_ROUTE = 1
MAX_TOTAL = 3
JACCARD_THRESHOLD = 0.68

POLISH_FLAG = "KY_SUGGEST_POLISH"
POLISH_BUDGET_S = 0.75
_POLISH_TIMEOUT = object()

_ADMIN_FEED_NOISE = (
    "纠错已核实",
    "已核实处理",
    "已核实修复",
    "工单",
    "系统数据",
    "反馈#",
)

_CAT_META = {
    "verify": ("核查", 1.00),
    "feed": ("动态", 0.96),
    "deepen": ("深挖", 0.90),
    "compare": ("对比", 0.84),
    "risk": ("风险", 0.82),
    "strategy": ("策略", 0.78),
    "trend": ("趋势", 0.68),
    "hot": ("热问", 0.55),
}


def enabled() -> bool:
    return os.environ.get(FLAG, "1").strip().lower() not in ("", "0", "false", "off")


def polish_enabled() -> bool:
    return os.environ.get(POLISH_FLAG, "0").strip().lower() in ("1", "true", "on")


def _bigrams(s: str) -> set[str]:
    t = "".join((s or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)} or ({t} if t else set())


def _jaccard(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    if not x or not y:
        return 0.0
    return len(x & y) / len(x | y)


def _norm_text(text: str) -> str:
    return re.sub(r"[\s？?！!。.,，、]+", "", (text or "").lower())


def _key(text: str, slots: dict) -> tuple:
    return (
        slots.get("school") or "",
        slots.get("major_code") or "",
        slots.get("year") or 0,
        _norm_text(text),
    )


def _is_noise_feed(item: dict) -> bool:
    kind = str(item.get("kind") or "").strip().lower()
    if kind in ("data_fix", "audit", "system", "admin"):
        return True
    topic = str(item.get("topic") or "").strip()
    title = str(item.get("title") or "").strip()
    blob = f"{topic} {title}"
    return any(tok in blob for tok in _ADMIN_FEED_NOISE)


def _infer_covered_intents(q: str, history: list[str] | None, extra: set[str] | None) -> set[str]:
    """识别本轮问句/已回答内容已覆盖的维度，防止原地重复推荐。"""
    cov = set(extra or ())
    q_s = (q or "").strip()
    if any(k in q_s for k in ("预测", "区间", "置信", "2027", "明年")):
        cov.add("forecast")
    if any(k in q_s for k in ("复试线", "院线", "校线", "分数线", "多少分")):
        cov.add("score_line")
    if any(k in q_s for k in ("近三年", "近3年", "近五年", "近几年", "历年", "变化", "趋势")):
        cov.add("trend")
    if any(k in q_s for k in ("复试占比", "复试比例", "考察形式", "笔试", "面试", "复试内容")):
        cov.add("retest")
    if any(k in q_s for k in ("拟录取", "录取平均", "录取最低", "平均分", "最低分", "复录比", "报录比")):
        cov.add("admitted")
    if any(k in q_s for k in ("招生名额", "招生计划", "名额", "人数", "扩招", "缩招", "推免")):
        cov.add("plan")
    if any(k in q_s for k in ("学费", "学制", "奖学金")):
        cov.add("tuition")
    if any(k in q_s for k in ("改考", "换课", "科目变更", "考408", "自命题")):
        cov.add("subject_change")
    if any(k in q_s for k in ("对比", "比较", "哪个好", "哪所好", "vs", "VS")):
        cov.add("compare")
    if any(k in q_s for k in ("冲稳保", "稳妥", "替代", "推荐")):
        cov.add("strategy")
    # 对历史最后一问也仅做轻度同句 Jaccard 去重，不过度封杀跨轮下钻
    return cov


def _dedup(cands: list[dict], asked: list[str], *, thr: float = JACCARD_THRESHOLD) -> list[dict]:
    """精确槽位键去重 + 历史问题 Jaccard 过滤。"""
    out: list[dict] = []
    seen: set[tuple] = set()
    for c in cands:
        text = (c.get("text") or "").strip()
        if not text:
            continue
        k = _key(text, c.get("slots") or {})
        if k in seen:
            continue
        if any(_jaccard(text, q) >= thr for q in asked if q):
            continue
        seen.add(k)
        cat = str(c.get("category") or "deepen")
        lbl, base_sc = _CAT_META.get(cat, ("推荐", 0.70))
        out.append({
            "text": text,
            "intent_hint": c.get("intent_hint") or "info",
            "category": cat,
            "label": str(c.get("label") or lbl),
            "reason": str(c.get("reason") or "").strip(),
            "score": round(float(c.get("score", base_sc)), 4),
            "_slots": c.get("slots") or {},
        })
    return out


def _call_with_budget(fn, budget_s: float):
    """预算内执行 fn：超时立刻触发连接级取消并返回 _POLISH_TIMEOUT；异常原样抛出。"""
    from .llm import run_with_cancel_deadline

    try:
        return run_with_cancel_deadline(
            lambda _ev: fn(),
            budget_s,
            thread_name="suggest-polish",
            timeout_msg="suggest polish timeout",
        )
    except TimeoutError:
        return _POLISH_TIMEOUT


def polish(suggestions: list[dict], *, lane: str | None = None,
           llm_call=None, budget_s: float = POLISH_BUDGET_S) -> list[dict]:
    """LLM 润色（默认关）：仅 deep lane 尝试，超时/异常回退规则结果。"""
    if not suggestions:
        return suggestions
    if not polish_enabled() or (lane or "").strip().lower() != "deep" \
            or not callable(llm_call):
        return suggestions
    rule = [dict(s) for s in suggestions]
    try:
        res = _call_with_budget(lambda: llm_call([r["text"] for r in rule]), budget_s)
    except Exception:
        return rule
    if res is _POLISH_TIMEOUT or not isinstance(res, (list, tuple)) or len(res) != len(rule):
        return rule
    out = []
    for base, new in zip(rule, res):
        t = new.strip() if isinstance(new, str) else ""
        item = dict(base)
        item["text"] = t or base["text"]
        out.append(item)
    return out


def suggest(q: str, *, slots: dict | None = None,
            history: list[str] | None = None,
            subscriptions: list[dict] | None = None,
            feed_items: list[dict] | None = None,
            unanswered: list[dict] | None = None,
            covered_intents: set[str] | list[str] | None = None,
            catalog_hints: dict | None = None,
            limit: int = MAX_TOTAL,
            lane: str | None = None, llm_polish=None) -> list[dict]:
    """统一多路候选 → 硬卫生过滤 → 已覆盖抑制 → 打分与多样性重排（每 category cap1，总 limit）。"""
    if not enabled():
        return []
    slots = slots or {}
    hints = catalog_hints or {}
    asked = list(history or []) + [q]
    school = (slots.get("school") or "").strip()
    major = (slots.get("major_code") or "").strip()
    year = int(slots.get("year") or 0)
    prefix = f"{school} {major}".strip()
    cov = _infer_covered_intents(q, history, set(covered_intents or ()))

    cands: list[dict] = []

    # ① 核查缺口（verify）：检测计划口径跳变或异常风险驱动时优先提示
    if school and hints.get("plan_caliber_suspect"):
        cands.append({
            "text": f"核实 {prefix} 2026与2027招生计划及推免口径差异",
            "intent_hint": "info",
            "category": "verify",
            "label": "核查",
            "reason": "计划数值变动较大",
            "score": 1.00,
            "slots": slots,
        })

    # ② 订阅动态（feed）：硬过滤 data_fix 运维通知；若带 school 字段且与当前校不同则拦截跨校串扰
    for f in (feed_items or [])[:5]:
        if not isinstance(f, dict) or _is_noise_feed(f):
            continue
        f_sch = (f.get("school") or "").strip()
        f_mc = (f.get("major_code") or "").strip()
        if school and f_sch and f_sch != school and not (major and f_mc == major):
            continue
        title = (f.get("title") or "").strip()
        if title:
            cands.append({
                "text": title,
                "intent_hint": "info",
                "category": "feed",
                "label": "动态",
                "reason": "订阅考情更新",
                "score": 0.96,
                "slots": {"school": f_sch, "major_code": f_mc, "year": f.get("year") or 0},
            })
            break

    # ③ 决策深挖（deepen）：按库证可答性优先排序，避开已覆盖维度
    if school and major:
        has_retest = hints.get("has_retest_diff")
        has_tuition = hints.get("has_tuition")
        if "retest" not in cov and (has_retest is not False):
            cands.append({
                "text": f"{prefix} 复试占比和考察形式是什么？",
                "intent_hint": "info",
                "category": "deepen",
                "label": "深挖",
                "reason": "补充复试考核权重" if has_retest is None else "库内有复试统计",
                "score": 0.91 if has_retest else 0.87,
                "slots": slots,
            })
        if "admitted" not in cov and has_retest:
            cands.append({
                "text": f"{prefix} 近3年拟录取平均分和复录比是多少？",
                "intent_hint": "info",
                "category": "deepen",
                "label": "深挖",
                "reason": "库内含拟录难度",
                "score": 0.92,
                "slots": slots,
            })
        if "plan" not in cov:
            cands.append({
                "text": f"{prefix} 招生名额与推免情况怎么样？",
                "intent_hint": "info",
                "category": "deepen",
                "label": "深挖",
                "reason": "核对统考竞争盘子",
                "score": 0.85,
                "slots": slots,
            })
        if "tuition" not in cov and has_tuition:
            cands.append({
                "text": f"{prefix} 学费和学制是多少？",
                "intent_hint": "info",
                "category": "deepen",
                "label": "深挖",
                "reason": "库内含学费学制",
                "score": 0.83,
                "slots": slots,
            })
        # 旧路径兼容兜底：当用户未问复试线且未展示预测/分数线时补复试线
        if "score_line" not in cov and "forecast" not in cov:
            cands.append({
                "text": f"{prefix} 复试线",
                "intent_hint": "info",
                "category": "deepen",
                "label": "深挖",
                "reason": "查看历年院线",
                "score": 0.90,
                "slots": slots,
            })
        elif year and year - 1 >= _years.HISTORY_FLOOR and "trend" not in cov:
            cands.append({
                "text": f"{prefix} {year - 1} 院线",
                "intent_hint": "info",
                "category": "trend",
                "label": "趋势",
                "reason": "回看上一年院线",
                "score": 0.72,
                "slots": {**slots, "year": year - 1},
            })
    elif school:
        # 库内最新招生年由 runtime_ctx 经 catalog_hints 注入（无库时回退默认值），
        # 不再写死 2026——否则 2027 数据落库后追问卡片仍推荐旧年份。
        _latest = int(hints.get("hist_latest_year") or _years.HIST_LATEST_FALLBACK)
        if "score_line" not in cov:
            cands.append({
                "text": f"{school} {_latest} 院线",
                "intent_hint": "info",
                "category": "deepen",
                "label": "深挖",
                "reason": "查询最新复试线",
                "score": 0.88,
                "slots": {**slots, "year": _latest},
            })
        if "retest" not in cov:
            cands.append({
                "text": f"{school} 复试占比和考察形式是什么？",
                "intent_hint": "info",
                "category": "deepen",
                "label": "深挖",
                "reason": "了解复试权重",
                "score": 0.84,
                "slots": slots,
            })

    # ④ 横向对比（compare）：同层次同专业对标院校
    peers = [str(p).strip() for p in (hints.get("peer_schools") or []) if str(p).strip() and str(p).strip() != school]
    if school and major and peers and "compare" not in cov:
        peer = peers[0]
        cands.append({
            "text": f"对比 {school} 和 {peer} 的 {major} 难度",
            "intent_hint": "judgment",
            "category": "compare",
            "label": "对比",
            "reason": f"同层次对标 · {peer}",
            "score": 0.86,
            "slots": {**slots, "peer": peer},
        })

    # ⑤ 风险预警（risk）：改考记录优先浮现
    if school and major and "subject_change" not in cov and hints.get("has_subj_change"):
        chg_note = str(hints.get("subj_change_note") or "近几年有科目调整")
        cands.append({
            "text": f"{prefix} 初试科目是否改考408或换课？",
            "intent_hint": "info",
            "category": "risk",
            "label": "风险",
            "reason": chg_note[:14],
            "score": 0.85,
            "slots": slots,
        })

    # ⑥ 策略定位（strategy）：查完预测后顺滑衔接冲稳保
    q50_ref = hints.get("forecast_q50")
    if school and major and "strategy" not in cov and (isinstance(q50_ref, (int, float)) or "forecast" in cov):
        if isinstance(q50_ref, (int, float)):
            est = int(round(float(q50_ref) / 5.0) * 5)
            txt = f"预估 {est} 分左右，{major} 有哪些更稳妥的同层次替代？"
            rsn = f"围绕中位 {int(round(float(q50_ref)))} 分"
        else:
            txt = f"{prefix} 同层次有哪些波动更低的稳妥替代？"
            rsn = "冲稳保横向筛选"
        cands.append({
            "text": txt,
            "intent_hint": "recommend",
            "category": "strategy",
            "label": "策略",
            "reason": rsn,
            "score": 0.80,
            "slots": slots,
        })

    # ⑦ 趋势（trend）：仅在有明确学校/专业且尚未展示历史折线图/趋势时补位（绝不吐「它 该专业 近三年变化」）
    if (school or major) and "trend" not in cov:
        cands.append({
            "text": f"{school or ''} {major or ''}".strip() + " 近三年变化",
            "intent_hint": "info",
            "category": "trend",
            "label": "趋势",
            "reason": "查看历年波动",
            "score": 0.69,
            "slots": slots,
        })

    # ⑧ 热点缺口（hot）：过滤 PII 脱敏痕迹与运维词；线上 runtime_ctx 仅在无学校上下文时传 unanswered
    for e in (unanswered or [])[:5]:
        head = (e.get("q_head") or "").strip()
        if (
            head
            and len(head) >= 5
            and "■■■" not in head
            and "[已隐去]" not in head
            and not any(tok in head for tok in _ADMIN_FEED_NOISE)
        ):
            cands.append({
                "text": head,
                "intent_hint": "info",
                "category": "hot",
                "label": "热问",
                "reason": "近期考生关注",
                "score": 0.89 if not hints else 0.60,
                "slots": {},
            })
            break

    deduped = _dedup(cands, asked)
    deduped.sort(key=lambda x: x["score"], reverse=True)

    # 多样性重排：每个 category 最多 1 条（除非总数不够且还有高分 deep 项）
    out: list[dict] = []
    used_cats: set[str] = set()
    seen_text: set[str] = set()
    overflow: list[dict] = []
    for c in deduped:
        norm = _norm_text(c["text"])
        if norm in seen_text:
            continue
        if any(_jaccard(c["text"], ex["text"]) >= JACCARD_THRESHOLD for ex in out):
            continue
        item = {k: v for k, v in c.items() if k != "_slots"}
        if c["category"] in used_cats:
            overflow.append(item)
            continue
        used_cats.add(c["category"])
        seen_text.add(norm)
        out.append(item)
        if len(out) >= limit:
            break
    if len(out) < limit:
        for item in overflow:
            norm = _norm_text(item["text"])
            if norm in seen_text:
                continue
            if any(_jaccard(item["text"], ex["text"]) >= JACCARD_THRESHOLD for ex in out):
                continue
            seen_text.add(norm)
            out.append(item)
            if len(out) >= limit:
                break

    return polish(out, lane=lane, llm_call=llm_polish)
