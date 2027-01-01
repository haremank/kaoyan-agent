# -*- coding: utf-8 -*-
"""memory_service: 长期记忆抽取、淘汰、跨会话继承与注入预算（从 api.py 拆分）。"""
from __future__ import annotations

import atexit
import json
import os
import re as _re
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from .graph_text import (
    extract_school as _extract_school,
    extract_school_multi as _extract_school_multi,
)
from .memory_terms import CROSS_SESSION_RE as _CROSS_SESSION_RE


def _a():
    from . import api
    return api


_SLOT_KEYS = ("school", "focus_schools", "major_code", "major_codes", "year",
              "year_from", "year_to", "recent_entities")
# R34：每用户长期记忆上限（性能/占用纪律：最坏 50×200 字 ≈ 10KB/人）
_MEM_CAP = 50                           # 每人最多保留条数（超出淘汰最旧）
# MEM-LLM-20261122-01 S3（agy P0）：kind 分层淘汰——note 永不自动删（用户显式
# 数据）；fact 独立上限（ADD-only 时间线可留存更多）；legacy 行并入 _MEM_CAP。
_MEM_FACT_CAP = 50
_MEM_LEN = 200                          # 单条字数上限
_MEM_INJECT = 6                         # 每轮注入条目上限（≤3 槽位 + ≤3 摘要）
_MEM_SCAN = 120                         # 挑选时的扫描上界（防单次查询无界）
# MEMORY-20261116-01：每轮注入 system 的记忆**总字数**硬上限（session+slot+summary
# 合计；贪心截断）——防止历史存量把 system prompt 撑爆。
_MEM_BUDGET = 800
# MEMORY-20261117-01：记忆时效——槽位事实 30 天，会话摘要 90 天；过期不再注入/继承。
_MEM_SLOT_TTL_DAYS = 30
_MEM_SESSION_TTL_DAYS = 90

def _mem_enabled(owner: str) -> bool:
    """R34：只有「登录身份 u:」与「本机匿名设备 d:」有独立记忆。

    `ip:`（`_owner` 的兜底键）**一律不读写**——NAT/校园网后多人共用同一 IP 键，
    存记忆会跨用户串号，宁可不给这一档记忆。"""
    return bool(owner) and owner[:2] in ("u:", "d:")


def _ts_epoch(ts: str | None) -> float:
    """将 ISO 时间戳解析为 UTC epoch 秒（供肯定/否定先后比较；缺失/损坏返回 0.0）。"""
    if not ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _mem_ts_fresh(ts: str | None, days: int) -> bool:
    """记忆时间戳是否在 TTL 内；坏/缺失时间戳按“不过期”处理（兼容旧行）。"""
    if not ts:
        return True
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt) <= timedelta(days=days)


_SCHOOL_ALIAS_MAP = {
    "华科": "华中科技大学", "华中大": "华中科技大学",
    "武大": "武汉大学",
    "北邮": "北京邮电大学",
    "西电": "西安电子科技大学",
    "成电": "电子科技大学", "电子科大": "电子科技大学",
    "上交": "上海交通大学", "交大": "上海交通大学",
    "哈工大": "哈尔滨工业大学",
    "北航": "北京航空航天大学",
    "北理": "北京理工大学",
    "西工大": "西北工业大学",
    "南大": "南京大学",
    "东南": "东南大学",
    "复旦": "复旦大学",
    "浙大": "浙江大学",
    "中大": "中山大学",
    "华工": "华南理工大学",
    "华师": "华东师范大学", "华东师大": "华东师范大学",
    "上财": "上海财经大学",
    "江财": "江西财经大学",
    "北大": "北京大学",
    "清华": "清华大学",
    "人大": "中国人民大学",
    "川大": "四川大学",
    "厦大": "厦门大学",
    "天大": "天津大学",
}

_CONTRADICTION_RE = _re.compile(
    r"(?:不考|不再考|不打算考|放弃|取消|改考|换成|改为|改成|不报|别报|不再看|排除|推翻|撤回|算了不)"
)


def _norm_school(name: str | None) -> str:
    """学校简称归一化，避免 '华科' 与 '华中科技大学' 在否定压制/去重时失配。"""
    s = str(name or "").strip()
    if not s:
        return ""
    if s in _SCHOOL_ALIAS_MAP:
        return _SCHOOL_ALIAS_MAP[s]
    ex = _extract_school(s)
    return str(ex) if ex else s


_MEM_POISON_RE = _re.compile(
    r"(?i)(https?://|www\.|ignore\s+previous|disregard\s+above|system\s*prompt|"
    r"忽略之前|忽略以上|无视指令|attacker\.|169\.254\.169\.254|</?(?:system|assistant|tool)>)"
)
_MEM_PII_RE = _re.compile(
    r"(?<!\d)1[3-9]\d{9}(?!\d)|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(?<!\d)\d{17}[\dXx](?!\d)"
)


def passes_memory_write_gate(text: str) -> bool:
    """Reject prompt-injection payloads, raw URLs, and PII before persisting long-term memory."""
    s = str(text or "").strip()
    if not s:
        return False
    if _MEM_POISON_RE.search(s) or _MEM_PII_RE.search(s):
        return False
    return True


def _evidence_valid(user_text: str, evidence: str | None) -> bool:
    """代码层证据链硬校验：evidence 必须是本轮用户原话的连续子串（忽略空白）且通过写闸门。"""
    ev = _re.sub(r"\s+", "", str(evidence or "")).strip()
    src = _re.sub(r"\s+", "", str(user_text or "")).strip()
    if not ev or len(ev) < 2 or not src:
        return False
    if not passes_memory_write_gate(str(evidence or "")):
        return False
    return ev in src


def _is_contradiction_intent(question: str) -> bool:
    """显式改口/撤销意图检测（隐晦语义反转留待后续 LLM NLI/后台 ReAct 操作器）。"""
    return bool(_CONTRADICTION_RE.search(str(question or "")))


_STOP_WORDS_MEM = {
    "我想", "我要", "请问", "一下", "怎么", "可以", "多少", "什么", "还是", "时候",
    "知道", "告诉", "帮我", "能否", "是否", "这个", "那个", "看看", "报考",
    "考研", "学校", "大学", "专业", "如果", "因为", "所以", "现在", "今年",
    "我们", "你们", "他们", "自己", "如何", "哪个", "哪些", "请问一下",
}


def _lexical_overlap_score(question: str, text: str) -> float:
    """基于分词（jieba 优先）+ 停用词过滤的词面重合分，防跨词 2-gram 噪声误加分。"""
    q_s = str(question or "").strip().lower()
    t_s = str(text or "").strip().lower()
    if len(q_s) < 2 or len(t_s) < 2:
        return 0.0
    try:
        import jieba
        toks = [w.strip() for w in jieba.lcut(q_s)]
    except Exception:
        toks = _re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{2,}", q_s)
    hits = 0
    seen: set[str] = set()
    for w in toks:
        if len(w) < 2 or w in seen or w in _STOP_WORDS_MEM:
            continue
        seen.add(w)
        if w in t_s:
            hits += 1
    return min(2.0, round(hits * 0.5, 2))


def _memory_relevant(question: str, text: str) -> bool:
    """规则相关性：强指代 / 专业码 / 年份 / 校名命中，替代中文整句切词。"""
    q = question or ""
    t = str(text or "")
    if _CROSS_SESSION_RE.search(q):
        return True
    if set(_re.findall(r"\b\d{6}\b", q)) & set(_re.findall(r"\b\d{6}\b", t)):
        return True
    if set(_re.findall(r"\b20\d{2}\b", q)) & set(_re.findall(r"\b20\d{2}\b", t)):
        return True
    qschool = _extract_school(q)
    if qschool and qschool in t:
        return True
    m = _re.search(r"院校：([^；]+)", t)
    if m:
        for s in _re.split(r"[、,，]", m.group(1)):
            s = s.strip()
            if len(s) >= 2 and s in q:
                return True
    return False


def _memory_scope_ok(text: str, focus: set[str]) -> bool:
    """MEMORY-20261117-02：记忆行是否属于当前焦点校。

    无校名的通用摘要或含任一焦点校 → 保留；只含他校 → 丢弃。避免换校后
    旧校 summary/session 与当前槽位一起注入，模型拿旧码解释新校。
    """
    if not focus:
        return True
    t = str(text or "")
    if any(s and s in t for s in focus):
        return True
    return _extract_school(t) is None


def _rows_digest(rows: list[dict] | None, slots: dict) -> str:
    """从结构化行生成短结论（优先于模板首句）：每个专业取最新一年，最多 3 条。

    没有指定专业码且结果覆盖 >3 个专业时返回空串——全专业清单只取 3 条会误导，
    交给答案首句/模板兜底，而不是把任意 3 个门类固化进记忆。
    """
    rows = rows or []
    codes = [str(c) for c in (slots.get("major_codes") or []) if c]
    if not codes and slots.get("major_code") not in (None, ""):
        codes = [str(slots["major_code"])]
    if not codes:
        codes = sorted({str(r.get("major_code") or "") for r in rows
                        if r.get("yuanxian") is not None})
        if len(codes) > 3:
            return ""
    picks: list[tuple[int, str, object]] = []
    for code in codes[:8]:
        cand = [r for r in rows
                if str(r.get("major_code") or "") == code
                and r.get("yuanxian") is not None]
        if not cand:
            continue
        try:
            r = max(cand, key=lambda x: int(x.get("year") or 0))
            year = int(r.get("year") or 0)
        except (TypeError, ValueError):
            continue
        picks.append((year, code, r.get("yuanxian")))
    parts = []
    for year, code, val in picks[:3]:
        try:
            vs = f"{float(val):g}"
        except (TypeError, ValueError):
            vs = str(val)
        parts.append((f"{code} " if code else "") + f"{year}年 {vs}分")
    return "；".join(parts)


def _thread_summary_text(title: str, slots: dict, answer: str, summarize: bool,
                         rows: list[dict] | None, previous: str = "") -> str:
    """MEMORY-20261117-03：一条 thread 级摘要（≤200 字），替代 session/summary 行。

    数据轮更新；闲聊轮由调用方保留旧摘要。结论优先结构化行摘要，其次答案首句，
    最后旧结论；字段只用结构化槽位，不再反解析「关注院校：…」文本。
    """
    s = slots or {}
    old_concl = ""
    m = _re.search(r"结论：(.*)$", previous or "")
    if m:
        old_concl = m.group(1).strip()
    head = ""
    if summarize:
        head = _re.split(r"[。！？\n]", str(answer or "").strip(),
                         maxsplit=1)[0].strip()
        if len(head) < 12:
            head = ""
    conclusion = _rows_digest(rows, s) or head or old_concl
    schools = [str(x) for x in (s.get("focus_schools") or []) if x]
    if not schools and s.get("school"):
        schools = [str(s["school"])]
    codes = [str(c) for c in (s.get("major_codes") or []) if c]
    if not codes and s.get("major_code") not in (None, ""):
        codes = [str(s["major_code"])]
    parts: list[str] = []
    if title:
        parts.append(f"会话「{title}」")
    if schools:
        parts.append("院校：" + "、".join(schools[:3]))
    if codes:
        parts.append("专业：" + "/".join(codes[:6]))
    yf, yt = s.get("year_from"), s.get("year_to")
    if yf and yt:
        parts.append(f"年份：{yf}–{yt}")
    elif s.get("year") not in (None, ""):
        parts.append(f"年份：{s['year']}")
    if conclusion:
        parts.append("结论：" + conclusion[:60])
    return "；".join(parts)[:_MEM_LEN]


def _slots_line(slots: dict) -> str:
    """MEMORY-20261117-03：注入用的紧凑状态块（不落库、不解析文本）。"""
    s = slots or {}
    parts: list[str] = []
    schools = [str(x) for x in (s.get("focus_schools") or []) if x]
    if not schools and s.get("school"):
        schools = [str(s["school"])]
    codes = [str(c) for c in (s.get("major_codes") or []) if c]
    if not codes and s.get("major_code") not in (None, ""):
        codes = [str(s["major_code"])]
    if schools:
        parts.append("院校=" + "、".join(schools[:4]))
    if codes:
        parts.append("专业=" + "、".join(codes[:8]))
    yf, yt = s.get("year_from"), s.get("year_to")
    if yf and yt:
        parts.append(f"年份={yf}–{yt}")
    elif s.get("year") not in (None, ""):
        parts.append(f"年份={s['year']}")
    return ("上次关注：" + "；".join(parts)) if parts else ""


def _memory_pick(owner: str, question: str, limit: int = _MEM_INJECT,
                 include_sessions: bool = False) -> list[str]:
    """挑本轮要注入 system prompt 的记忆（**legacy/test-only**；生产走 `_memory_pick_single`）。

    MEMORY-20261117-04：本函数不再被生产路径调用，仅保留给 `_staging/tests` 验证
    旧 `user_memory` 行的读取/过滤兼容性。以下为旧语义：

    MEMORY-20261117-01：
    - 键化槽位优先；只有完全没有 keyed 槽位时才回退旧 kind=slot（防两校并列）；
    - 新线程首轮只在**强指代或实体重合**时注入 ≤1 条 session，不再无条件注入；
    - 注入顺序 slots → session → summary；槽位/session 整条放不下就跳过，
      只有 summary 允许截断，绝不把「关注专业：020204」切成「0202」；
    - MEMORY-20261117-02：session/summary 按当前焦点校过滤——问题点名新校时，
      旧校摘要不再与当前槽位一起注入；
    - 出口仍受 `_MEM_BUDGET` 总字数硬上限约束。任何异常退化为无记忆。
    """
    if not _a()._mem_enabled(owner):
        return []
    try:
        with _a()._db() as con:
            rows = con.execute(
                "SELECT kind, text, updated_at FROM user_memory WHERE owner=?"
                " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (owner, _MEM_SCAN)).fetchall()
    except sqlite3.Error:
        return []
    keyed: list[str] = []
    for key in ("slot:school", "slot:majors", "slot:year"):
        for k, t, _ in rows:
            if k == key:
                keyed.append(t)
                break
    if keyed:
        slots = keyed[:3]
    else:
        slots = [t for k, t, _ in rows if k == "slot"][:3]
    # 当前问题已点名另一所学校时，上一焦点的校名/专业不再注入——否则模型会拿
    # 江财的 020204/025100 去解释上财结果（实测 D 轮「没有命中金融专业」）。
    # MEMORY-20261117-02：多校问句用 all-hits；只要点名校与槽位有交集就保留。
    q = question or ""
    qschools: set[str] = set(_extract_school_multi(q))
    if not qschools:
        one = _extract_school(q)
        if one:
            qschools = {one}
    if qschools and slots:
        school_text = next((str(t) for t in slots
                            if str(t).startswith("关注院校：")), "")
        if school_text and not any(s in school_text for s in qschools):
            slots = [t for t in slots
                     if not str(t).startswith(("关注院校：", "关注专业："))]
    focus: set[str] = set(qschools)
    if not focus:
        for t in slots:
            s = str(t)
            if s.startswith("关注院校："):
                focus.update(x.strip() for x in
                             _re.split(r"[、,，]", s[len("关注院校："):])
                             if x.strip())
    sessions: list[str] = []
    if include_sessions:
        cand = [t for k, t, ts in rows
                if k == "session" and _mem_ts_fresh(ts, _MEM_SESSION_TTL_DAYS)
                and _memory_scope_ok(t, focus)]
        if cand:
            rel = [t for t in cand if _memory_relevant(question, t)]
            if rel or _CROSS_SESSION_RE.search(question or ""):
                sessions = (rel or cand)[:1]
    rest = [t for k, t, ts in rows
            if k not in ("session", "slot") and not str(k).startswith("slot:")
            and _mem_ts_fresh(ts, _MEM_SESSION_TTL_DAYS)
            and _memory_scope_ok(t, focus)]
    room = max(0, limit - len(slots) - len(sessions))
    if room and rest:
        rel = [t for t in rest if _memory_relevant(question, t)]
        rest = (rel or rest)[:room]
    else:
        rest = []
    entries = ([("slot", t) for t in slots]
               + [("session", t) for t in sessions]
               + [("summary", t) for t in rest])
    out: list[str] = []
    used = 0
    for kind, text in entries:
        if len(out) >= limit:
            break
        budget = _MEM_BUDGET - used
        if budget <= 0:
            break
        text = str(text)
        if len(text) <= budget:
            out.append(text)
            used += len(text)
        elif kind == "summary" and budget > 1:
            piece = text[:budget - 1] + "…"
            out.append(piece)
            used += len(piece)
        # slot/session 不切半截：放不下就整条跳过
    return out


def _memory_pick_single(owner: str, question: str, extras: list[str] | None = None,
                        summary: str | None = None,
                        focus: set[str] | None = None,
                        limit: int = _MEM_INJECT) -> list[str]:
    """S3 单源注入：槽位行 → 显式 note(≤2) → 高分 fact(≤2) → 摘要。

    检索无 LLM（成本纪律）：加权**累加**（焦点校/专业码命中 + 时效 + 词面重合
    + 否定加成——D5 防乘法零塌缩）；否定压制（同实体 polarity=-1 压制 +1 旧
    事实，防否定纠正被旧记忆回弹）；fact TTL 90 天；总字数 _MEM_BUDGET 硬
    上限；仅摘要允许尾截断（不再依赖「会话「」前缀，D4）。"""
    if not _a()._mem_enabled(owner):
        return []
    notes: list[str] = []
    frows: list[tuple] = []
    scored: list[tuple[float, float, str, dict, str]] = []
    has_slot_col = False
    try:
        with _a()._db() as con:
            from . import memory_recall as _mrec
            has_slot_col = "slot_key" in _mrec.user_memory_cols(con)
            _rev_filter = " AND COALESCE(revoked, 0)=0" if _has_revoked_col(con) else ""
            notes = [str(r[0]) for r in con.execute(
                "SELECT text FROM user_memory WHERE owner=? AND kind='note'"
                f"{_rev_filter} ORDER BY updated_at DESC, rowid DESC LIMIT 3",
                (owner,)).fetchall() if r[0]]
            _sel_slot = ", slot_key" if has_slot_col else ", NULL"
            frows = con.execute(
                f"SELECT text, updated_at, meta_json{_sel_slot} FROM user_memory"
                f" WHERE owner=? AND kind='fact'{_rev_filter}"
                " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (owner, _MEM_SCAN)).fetchall()
    except sqlite3.Error:
        pass
    focus = focus or set()
    q = str(question or "")
    for row_f in frows:
        text, upd, mj = row_f[0], row_f[1], row_f[2]
        slot_k = str(row_f[3] or "") if len(row_f) > 3 else ""
        text = str(text or "")
        if not text or not _mem_ts_fresh(upd, _MEM_SESSION_TTL_DAYS):
            continue                              # fact TTL 90 天
        meta: dict = {}
        if mj:
            try:
                val = json.loads(mj)
                meta = val if isinstance(val, dict) else {}
            except ValueError:
                meta = {}
        w = 0.0
        ns = _norm_school(meta.get("school"))
        focus_norm = {_norm_school(x) for x in focus if x}
        if ns and ns in focus_norm:
            w += 3.0
        if meta.get("major_code") and str(meta["major_code"]) in q:
            w += 2.0
        w += 1.5 if _mem_ts_fresh(upd, _MEM_SLOT_TTL_DAYS) else 0.5
        w += _lexical_overlap_score(q, text)
        if meta.get("polarity") == -1:
            w += 0.5                              # 否定很重要，别沉底
        scored.append((w, _ts_epoch(upd), text, meta, slot_k))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    # MF-P0-04：否定/肯定按时间戳最新者胜出，防旧否定永久压死新肯定
    latest_neg: dict[tuple[str, str], float] = {}
    latest_pos: dict[tuple[str, str], float] = {}
    for _w, ts_ep, _t, meta, _sk in scored:
        keys: list[tuple[str, str]] = []
        ns = _norm_school(meta.get("school"))
        if ns:
            keys.append(("school", ns))
        if meta.get("major_code"):
            keys.append(("major_code", str(meta["major_code"])))
        target = latest_neg if meta.get("polarity") == -1 else latest_pos
        for k in keys:
            if ts_ep >= target.get(k, -1.0):
                target[k] = ts_ep
    picked_items: list[tuple[str, str]] = []
    for _w, ts_ep, text, meta, slot_k in scored:
        keys = []
        ns = _norm_school(meta.get("school"))
        if ns:
            keys.append(("school", ns))
        if meta.get("major_code"):
            keys.append(("major_code", str(meta["major_code"])))
        if meta.get("polarity") == -1:
            if any(latest_pos.get(k, -1.0) > ts_ep for k in keys):
                continue
        else:
            if any(latest_neg.get(k, -1.0) >= ts_ep for k in keys):
                continue
        picked_items.append((slot_k, text))
        if len(picked_items) >= 2:
            break
    # Phase 3.2.1（F-P1-01）：对选出的稳定画像按 (slot_key, text) 字典序确定性排列，
    # 防止同分或 updated_at 刷新导致注入前缀字节序抖动击穿 KV Cache。
    picked_items.sort(key=lambda kv: (0 if kv[0] else 1, kv[0], kv[1]))
    picked = [t for _, t in picked_items]
    # MF-P1-06：显式类型标签，无 summary 时绝不截断最后一条 fact/note
    entries: list[tuple[str, str]] = (
        [("extra", e) for e in (extras or []) if e][:1]
        + [("note", n) for n in notes[:2]]
        + [("fact", p) for p in picked]
        + ([("summary", summary)] if summary else [])
    )
    out: list[str] = []
    used = 0
    for kind, text in entries:
        if len(out) >= limit:
            break
        budget = _MEM_BUDGET - used
        if budget <= 0:
            break
        if len(text) <= budget:
            out.append(text)
            used += len(text)
        elif kind == "summary" and budget > 1:
            piece = text[:budget - 1] + "…"
            out.append(piece)
            used += len(piece)
    return out


def _memory_evict(con: sqlite3.Connection, owner: str):
    """kind + polarity 分层淘汰（过滤 revoked=1 墓碑，防墓碑挤死活跃事实）。"""
    has_rev = _has_revoked_col(con)
    rev_sql = " AND COALESCE(revoked, 0)=0" if has_rev else ""
    neg_cap = max(1, _MEM_FACT_CAP // 2)
    neg_keep = [r[0] for r in con.execute(
        f"SELECT id FROM user_memory WHERE owner=? AND kind='fact'{rev_sql}"
        " AND (meta_json LIKE '%\"polarity\": -1%' OR meta_json LIKE '%\"polarity\":-1%')"
        " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
        (owner, neg_cap)).fetchall()]
    pos_cap = max(1, _MEM_FACT_CAP - len(neg_keep))
    pos_keep = [r[0] for r in con.execute(
        f"SELECT id FROM user_memory WHERE owner=? AND kind='fact'{rev_sql}"
        " AND NOT (COALESCE(meta_json,'') LIKE '%\"polarity\": -1%'"
        " OR COALESCE(meta_json,'') LIKE '%\"polarity\":-1%')"
        " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
        (owner, pos_cap)).fetchall()]
    rev_keep: list[str] = []
    if has_rev:
        rev_keep = [r[0] for r in con.execute(
            "SELECT id FROM user_memory WHERE owner=? AND kind='fact'"
            " AND COALESCE(revoked, 0)=1"
            " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            (owner, _MEM_FACT_CAP)).fetchall()]
    keep_ids = neg_keep + pos_keep + rev_keep
    from . import memory_recall as _mrec
    evicted_ids: list[str] = []
    if keep_ids:
        ph = ",".join("?" * len(keep_ids))
        evicted_ids.extend(
            str(r[0]) for r in con.execute(
                f"SELECT id FROM user_memory WHERE owner=? AND kind='fact' AND id NOT IN ({ph})",
                [owner, *keep_ids]).fetchall()
        )
        if evicted_ids:
            con.execute(
                f"DELETE FROM user_memory WHERE owner=? AND kind='fact' AND id NOT IN ({ph})",
                [owner, *keep_ids])
    legacy_evict = [
        str(r[0]) for r in con.execute(
            "SELECT id FROM user_memory WHERE owner=? AND kind NOT IN ('note','fact')"
            " AND id NOT IN (SELECT id FROM user_memory WHERE owner=?"
            " AND kind NOT IN ('note','fact')"
            " ORDER BY updated_at DESC, rowid DESC LIMIT ?)",
            (owner, owner, _MEM_CAP)).fetchall()
    ]
    if legacy_evict:
        evicted_ids.extend(legacy_evict)
        con.execute(
            "DELETE FROM user_memory WHERE owner=? AND kind NOT IN ('note','fact')"
            " AND id NOT IN (SELECT id FROM user_memory WHERE owner=?"
            " AND kind NOT IN ('note','fact')"
            " ORDER BY updated_at DESC, rowid DESC LIMIT ?)",
            (owner, owner, _MEM_CAP))
    if evicted_ids:
        _mrec.remove_memory_artifacts(con, evicted_ids, remove_fts=True, remove_vec=True)
    _mrec.prune_owner_history(con, owner)


# ---------------------------------------------------------------------------
# S3：LLM 事实抽取（异步有界小池，轮末触发，不阻塞答案流）
# ---------------------------------------------------------------------------
_MEM_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="memfact")
atexit.register(lambda: _MEM_POOL.shutdown(wait=False, cancel_futures=True))   # 有界退出，防 64 积压拖超时
_PENDING: dict[tuple[str, str], tuple | None] = {}
_PENDING_MAX = 64          # OPT-20261123-01B：队列封顶，防突发下闭包无界积压
_PENDING_LOCK = threading.Lock()
_PII_RE_MEM = _re.compile(
    r"(?:\d{15}|\d{17}[\dXx]|(?<!\d)1[3-9]\d{9}(?!\d)|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)


def _mem_llm_enabled() -> bool:
    """KY_MEM_LLM=0 热回滚：抽取回退规则模板（模板摘要已在 _thread_save 写）。"""
    return os.environ.get("KY_MEM_LLM", "1").lower() not in ("0", "false", "no")


def _mem_llm():
    from .llm import get_llm
    return get_llm()


_MEM_NEG_RE = _re.compile(
    r"不再看|不再考|不打算考|不考|不想|不要|不考虑|不再考虑|放弃|(?<!不)排除|不报|别报|不喜欢|讨厌|撤回"
)
_MEM_POS_PIVOT_RE = _re.compile(r"优先考虑|优先|改考|改为|改成|换成|只考虑|只想考|决定考|还是想考|偏好")
_MEM_PREF_RE = _re.compile(
    r"不想|不考虑|不再看|不再考|不打算考|不考|不要|别推荐|别报|不报|不喜欢|讨厌|"
    r"放弃|取消|改考|换成|改为|改成|排除|推翻|撤回|算了不|"
    r"只考虑|只想考|偏好|优先考虑|双非|跨考|一战|二战|预算|估分|目标分"
)


def _is_neg_for_fact(text: str, school: str | None) -> bool:
    """MF-P1-07：判定文本是否为否定极性（防「不要 985，优先考虑华科」误翻）。"""
    s = str(text or "")
    m = _MEM_NEG_RE.search(s)
    if not m:
        return False
    piv = _MEM_POS_PIVOT_RE.search(s, m.end())
    if piv:
        if school:
            norm_s = _norm_school(school)
            after = s[piv.start():]
            if (school in after) or (norm_s and norm_s in after):
                return False
        else:
            return False
    return True


def _extract_json_obj(raw: str, *, expected_keys: tuple[str, ...] | None = None) -> dict:
    """MF-P2-14 + F-07：用 raw_decode 结构化解析 JSON，优先返回命中 expected_keys 的 dict。"""
    s = str(raw or "").strip()
    if s.startswith("```"):
        s = _re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=_re.I | _re.S).strip()
    dec = json.JSONDecoder()
    pos = 0
    first_dict: dict | None = None
    while True:
        idx = s.find("{", pos)
        if idx < 0:
            return first_dict or {}
        try:
            obj, _end = dec.raw_decode(s[idx:])
            if isinstance(obj, dict):
                if expected_keys is None or any(k in obj for k in expected_keys):
                    return obj
                if first_dict is None:
                    first_dict = obj
        except (ValueError, TypeError):
            pass
        pos = idx + 1


_HYPO_RE = _re.compile(
    r"(?:如果|假设|假如|要是|万一|倘若|假定|大概能|能不能上|能上.{0,20}吗|有机会.{0,20}吗|有希望.{0,20}吗|调剂到哪些)"
)
_COMMIT_OR_PROFILE_RE = _re.compile(
    r"(?:我想|我要|打算|决定|准备|报考|优先|重点|(?:优先|重点|只|不|不再)考虑|专注|更偏|偏好|估分|目标分|"
    r"不考|放弃|排除|取消|撤回|改考|换成|改为|改成|不想|不要|不再看|别推|别报|不打算|不报|"
    r"双非|应届|跨考|一战|二战|三战|在职|预算|只考虑|(?:985|211)(?:本科|应届|毕业|生))"
)


def _is_hypothetical_query(question: str) -> bool:
    """纯假设/试探性提问守卫：含假设词且不含明确意向/画像/改口词时跳过 fact 写入。"""
    q = str(question or "").strip()
    if not q or not _HYPO_RE.search(q):
        return False
    return not bool(_COMMIT_OR_PROFILE_RE.search(q))


def _fact_upsert(con: sqlite3.Connection, owner: str, tid: str,
                 facts: list[dict], now: str, *, user_text: str | None = None,
                 require_evidence: bool | None = None):
    """ADD/UPDATE 时间线 + 学校别名归一化 + 强制原话 evidence 校验与落列 + 软删复活。"""
    if require_evidence is None:
        req_ev = (os.environ.get("KY_MEM_REQUIRE_EVIDENCE", "1").strip().lower()
                  not in ("0", "false", "no", "off"))
    else:
        req_ev = bool(require_evidence)
    has_rev = _has_revoked_col(con)
    has_ev = _has_evidence_col(con)
    from . import memory_recall as _mrec
    _cols = _mrec.user_memory_cols(con)
    _has_v8 = {"slot_key", "valid_from", "valid_to", "confidence"}.issubset(_cols)
    _has_fts = _mrec.table_exists(con, "user_memory_fts")
    _has_hist = _mrec.table_exists(con, "user_memory_history")
    _upserted_out: list[tuple[str, str]] = []
    for f in facts or []:
        text = _re.sub(r"\s+", " ", str(f.get("text") or "")).strip()[: _MEM_LEN]
        if not text or _PII_RE_MEM.search(text):
            continue
        raw_ev = _re.sub(r"\s+", " ", str(f.get("evidence") or "")).strip()[:200] or None
        ev_ok = (user_text is None) or _evidence_valid(user_text, raw_ev)
        # MF-P0-02：默认 fail-closed，缺 evidence 键同样拦截，堵死幻觉绕过
        if user_text is not None and (req_ev or "evidence" in f) and not ev_ok:
            continue
        # QW-01：落列 evidence 同样过 PII 脱敏闸门（含手机号/邮箱/身份证绝不落库）
        ev_val = raw_ev if (raw_ev and ev_ok and not _PII_RE_MEM.search(raw_ev)) else None
        meta = {k: f.get(k) for k in ("school", "major_code", "polarity")
                if f.get(k) not in (None, "", 0)}
        if meta.get("school"):
            meta["school"] = _norm_school(meta["school"])
        if _is_neg_for_fact(text, meta.get("school")):
            meta["polarity"] = -1     # R-07 + MF-P1-07：带作用域的确定性否定覆写
        meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
        _pol = int(meta.get("polarity", 1) or 1)
        _fb_school = None
        if not meta.get("school"):
            _sc_multi = _extract_school_multi(text)
            if len(_sc_multi) == 1:
                _fb_school = _norm_school(_sc_multi[0])
        _slot_key = _mrec.infer_slot_key(text, meta, fallback_school=_fb_school)
        _conf = _mrec.infer_confidence(text, user_text, polarity=_pol)

        row = con.execute(
            "SELECT id, text, meta_json, COALESCE(revoked, 0) FROM user_memory"
            " WHERE owner=? AND kind='fact' AND text=?"
            if has_rev else
            "SELECT id, text, meta_json, 0 FROM user_memory"
            " WHERE owner=? AND kind='fact' AND text=?",
            (owner, text)).fetchone()
        existing_id = str(row[0]) if row else None

        # Phase 3A/3.1（F-P1-01 / F-P1-02）：
        # - 单值原子槽位 slot_key 确定性覆写（仅当旧行自身也为单维度原子事实时生效）；
        # - 同一 school.<norm> 极性反转时（且不跨不同 major_code）置 revoked=1, valid_to=now；
        # - 软删保留 FTS 行（供 include_revoked=True 检索），仅清理 vec 索引。
        if _slot_key and has_rev and _has_v8:
            _prev_rows = con.execute(
                "SELECT id, text, meta_json FROM user_memory"
                " WHERE owner=? AND kind='fact' AND slot_key=? AND COALESCE(revoked, 0)=0",
                (owner, _slot_key),
            ).fetchall()
            for pr_id, pr_text, pr_meta in _prev_rows:
                spr_id = str(pr_id)
                if spr_id == existing_id:
                    continue
                _should_supersede = False
                if _mrec.is_singleton_slot(_slot_key):
                    _should_supersede = (len(_mrec.matched_singleton_slots(str(pr_text))) == 1)
                elif _slot_key.startswith("school."):
                    _pmj: dict = {}
                    _old_pol = 1
                    try:
                        _parsed_m = json.loads(pr_meta or "{}")
                        if isinstance(_parsed_m, dict):
                            _pmj = _parsed_m
                            if _pmj.get("polarity") == -1:
                                _old_pol = -1
                    except ValueError:
                        pass
                    _should_supersede = _mrec.should_supersede_school_fact(_pmj, meta, _old_pol, _pol)
                if _should_supersede:
                    con.execute(
                        "UPDATE user_memory SET revoked=1, valid_to=?, updated_at=? WHERE id=?",
                        (now, now, spr_id),
                    )
                    _mrec.remove_memory_artifacts(con, [spr_id], remove_fts=False, remove_vec=True)
                    _mrec.record_history(
                        con, mem_id=spr_id, owner=owner, op="SUPERSEDE",
                        old_text=str(pr_text), new_text=text,
                        old_meta=pr_meta, new_meta=meta_json,
                        src_thread=tid, created_at=now, has_table=_has_hist,
                    )

        if row:
            _was_rev = int(row[3] or 0) == 1
            # MF-P0-03：命中曾软删的同文本事实时重置 revoked=0
            # QW-01：COALESCE 保底不把既有合法 evidence 覆盖为 NULL
            # F-P1-02：仅 RESTORE 或原 valid_from 为空时更新 valid_from，普通 UPDATE 保持首次生效时间
            if has_rev and has_ev and _has_v8:
                con.execute(
                    "UPDATE user_memory SET updated_at=?, meta_json=?, revoked=0, src_thread=?,"
                    " evidence=COALESCE(?, evidence), slot_key=COALESCE(?, slot_key),"
                    " valid_from=CASE WHEN COALESCE(revoked,0)=1 THEN ? ELSE COALESCE(valid_from, ?) END,"
                    " valid_to=NULL, confidence=? WHERE id=?",
                    (now, meta_json, tid, ev_val, _slot_key, now, now, _conf, existing_id))
            elif has_rev and has_ev:
                con.execute(
                    "UPDATE user_memory SET updated_at=?, meta_json=?, revoked=0, src_thread=?,"
                    " evidence=COALESCE(?, evidence) WHERE id=?", (now, meta_json, tid, ev_val, existing_id))
            elif has_rev:
                con.execute(
                    "UPDATE user_memory SET updated_at=?, meta_json=?, revoked=0, src_thread=?"
                    " WHERE id=?", (now, meta_json, tid, existing_id))
            elif has_ev:
                con.execute(
                    "UPDATE user_memory SET updated_at=?, meta_json=?, src_thread=?,"
                    " evidence=COALESCE(?, evidence) WHERE id=?", (now, meta_json, tid, ev_val, existing_id))
            else:
                con.execute("UPDATE user_memory SET updated_at=?, meta_json=?"
                            " WHERE id=?", (now, meta_json, existing_id))
            _mrec.index_memory_fts(con, mem_id=existing_id, owner=owner, kind="fact", text=text, has_table=_has_fts)
            _mrec.record_history(
                con, mem_id=existing_id, owner=owner,
                op="RESTORE" if _was_rev else "UPDATE",
                old_text=str(row[1]), new_text=text,
                old_meta=row[2], new_meta=meta_json,
                src_thread=tid, created_at=now, has_table=_has_hist,
            )
            # F-P2-02：仅文本变更或尚无向量行时才加入待向量化队列，避免重复提及写放大
            if str(row[1] or "") != text:
                _upserted_out.append((existing_id, text))
            elif _mrec.memory_vec_enabled() and _mrec.table_exists(con, "user_memory_vec"):
                if con.execute("SELECT 1 FROM user_memory_vec WHERE mem_id=? LIMIT 1", (existing_id,)).fetchone() is None:
                    _upserted_out.append((existing_id, text))
        else:
            new_id = uuid.uuid4().hex
            if has_ev and _has_v8:
                con.execute(
                    "INSERT INTO user_memory(id,owner,kind,text,src_thread,"
                    "created_at,updated_at,meta_json,evidence,slot_key,valid_from,valid_to,confidence)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (new_id, owner, "fact", text, tid, now, now,
                     meta_json, ev_val, _slot_key, now, None, _conf))
            elif has_ev:
                con.execute(
                    "INSERT INTO user_memory(id,owner,kind,text,src_thread,"
                    "created_at,updated_at,meta_json,evidence) VALUES(?,?,?,?,?,?,?,?,?)",
                    (new_id, owner, "fact", text, tid, now, now,
                     meta_json, ev_val))
            else:
                con.execute(
                    "INSERT INTO user_memory(id,owner,kind,text,src_thread,"
                    "created_at,updated_at,meta_json) VALUES(?,?,?,?,?,?,?,?)",
                    (new_id, owner, "fact", text, tid, now, now,
                     meta_json))
            _mrec.index_memory_fts(con, mem_id=new_id, owner=owner, kind="fact", text=text, has_table=_has_fts)
            _mrec.record_history(
                con, mem_id=new_id, owner=owner, op="ADD",
                old_text=None, new_text=text,
                old_meta=None, new_meta=meta_json,
                src_thread=tid, created_at=now, has_table=_has_hist,
            )
            _upserted_out.append((new_id, text))
    return _upserted_out


def _has_revoked_col(con: sqlite3.Connection) -> bool:
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(user_memory)").fetchall()}
        return "revoked" in cols
    except sqlite3.Error:
        return False


def _has_evidence_col(con: sqlite3.Connection) -> bool:
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(user_memory)").fetchall()}
        return "evidence" in cols
    except sqlite3.Error:
        return False


def detect_semantic_contradictions(question: str, active_facts: list[tuple[str, str]], llm=None) -> list[str]:
    """异步语义冲突/隐晦改口判定（支持无显式否定词的语义反转，fail-closed 返回空列表）。"""
    if not question or not active_facts or llm is None:
        return []
    allowed = {str(fid) for fid, _ in active_facts if fid}
    if not allowed:
        return []
    sys_p = (
        "判断用户最新一句话是否**明确或隐晦地推翻/否定了**以下某条既有考研偏好事实。"
        '只输出 JSON：{"delete_ids":["被推翻的id"]}。若无明确冲突，必须输出 {"delete_ids":[]}，'
        "宁可漏判也不得误删。"
    )
    usr_p = (
        f"用户最新原话：{question}\n"
        f"既有事实：{json.dumps([{'id': str(i), 'text': str(t)} for i, t in active_facts], ensure_ascii=False)}"
    )
    try:
        from .llm import collect_text
        raw = collect_text(llm, [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}], effort="off")
        obj = _extract_json_obj(raw, expected_keys=("delete_ids",))
        if not isinstance(obj, dict) or not isinstance(obj.get("delete_ids"), list):
            return []
        return [str(x) for x in obj["delete_ids"] if str(x) in allowed]
    except Exception:
        return []


def _memory_extract_job(owner: str, tid: str, question: str, answer: str,
                        slots: dict, rows: list[dict] | None, llm=None):
    """单次 low-effort LLM：事实抽取 + thread.summary 重写（合并，Q5 成本）。

    约束（agy D4）：入口强校验 _mem_enabled；输出过 JSON 校验/剥换行/PII/
    长度截断；落库用短生命周期独立连接；任何失败静默（模板摘要已在位）。
    """
    if not _a()._mem_enabled(owner) or not tid or not _a()._mem_llm_enabled():
        return
    s = slots or {}
    is_contra = _is_contradiction_intent(question)
    # R3-3：异步后台不卡首字且不共享主前缀，常驻附带 Top-20 活跃事实（显式改口时扩至 _MEM_FACT_CAP）
    # 使模型无需依赖正则触发即可识别隐晦语义改口并输出 delete_ids。
    scan_lim = _MEM_FACT_CAP if is_contra else 20
    existing_facts: list[tuple[str, str]] = []
    has_rev_col = False
    try:
        with _a()._db() as con:
            has_rev_col = _has_revoked_col(con)
            _rev_sql = " AND COALESCE(revoked, 0)=0" if has_rev_col else ""
            existing_facts = [
                (str(r[0]), str(r[1]))
                for r in con.execute(
                    "SELECT id, text FROM user_memory WHERE owner=? AND kind='fact'"
                    f"{_rev_sql} ORDER BY updated_at DESC LIMIT ?",
                    (owner, scan_lim)).fetchall()
            ]
    except sqlite3.Error:
        existing_facts = []
    lines = [f"{r.get('school')}|{r.get('major_code')}|{r.get('year')}|"
             f"{r.get('yuanxian')}" for r in (rows or [])[:10]]
    contra_hint = (
        f'\n已有活跃事实（若被用户本轮明确或隐晦推翻，请将对应 id 放入 "delete_ids"；无冲突留空数组）：'
        f"\n{json.dumps([{'id': i, 'text': t} for i, t in existing_facts], ensure_ascii=False)}"
        if existing_facts else ""
    )
    prompt = (
        "从这轮考研问答中抽取**用户关注的持久事实**与一句会话摘要。只输出 JSON："
        '{"facts":[{"text":"≤40字原子事实","school":"校名或空","major_code":"6位码或空",'
        '"polarity":1或-1,"evidence":"必须逐字摘自用户问题的连续原话"}],'
        '"delete_ids":[],"summary":"≤200字摘要"}。facts 必须按单一维度**原子拆条**'
        "（每轮最多 5 条；例如把「双非跨考，备考数一和408，预算两万」拆成独立条目：本科背景/跨考/数学/408/预算/地区/院校类型/目标分），"
        "方便后续改口时精准单槽位演进；仅记：关注校/专业/年份、考生背景画像、偏好、明确否定"
        "（用户说不再看 X → polarity=-1 且 text 以「不再看」开头）；"
        "不记寒暄、不记临时分数、不记假设或试探性提问（如「如果…」「假设…」「…大概能调剂/能上…吗」→ facts 留空数组且 delete_ids 留空数组）。"
        "summary 覆盖本轮问了什么、结论（用词简短）。")
    user = (f"问题：{question}\n答案前600字：{str(answer or '')[:600]}\n"
            f"槽位：{json.dumps({k: s.get(k) for k in ('school','major_code','year')}, ensure_ascii=False)}\n"
            f"结果行样本：{lines}{contra_hint}")
    try:
        llm = llm or _a()._mem_llm()
        # LLMSTREAM-FIX-20261124-01：stream() 产出 (kind, text) 二元组，
        # 必须经 collect_text 取 content——此前 str(c) 把元组转成字面量，
        # JSON 永远解析失败（真实通道下抽取恒 empty）。
        from .llm import cache_call_kind, collect_text
        with cache_call_kind("extract"):
            raw = collect_text(
                llm, [{"role": "system", "content": prompt},
                      {"role": "user", "content": user}], effort="low")
    except Exception as exc:
        _a()._log.warning("memory extract llm failed: %s", type(exc).__name__)
        _bump_mem("extract", "error")
        return
    obj = _extract_json_obj(raw, expected_keys=("facts", "delete_ids", "summary"))
    if not isinstance(obj, dict) or not obj:
        return
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    facts = obj.get("facts") if isinstance(obj.get("facts"), list) else []
    del_ids = [str(x) for x in (obj.get("delete_ids") or []) if x] if isinstance(obj.get("delete_ids"), list) else []
    if _is_hypothetical_query(question):
        # QW-02：纯假设/试探性提问同时清空 facts 与 del_ids，防误删既有活跃事实
        facts = []
        del_ids = []
    allowed_del = {i for i, _ in existing_facts}
    del_ids = [i for i in del_ids if i in allowed_del]
    summary = str(obj.get("summary") or "").strip().replace("\n", " ")[: _MEM_LEN]
    if not facts and not summary and not del_ids:
        _bump_mem("extract", "empty")
        return
    # F-P2-02：facts[:5] 截断前按优先级排序（否定/撤回事实优先 > 带 school/major_code > 其余原序），
    # 防止句尾关键「不再看 X」被挤出。
    def _fact_pri(item: tuple[int, dict]) -> tuple[int, int, int]:
        idx, fobj = item
        if not isinstance(fobj, dict):
            return (2, 1, idx)
        ftxt = str(fobj.get("text") or "")
        is_neg = (fobj.get("polarity") == -1) or _is_neg_for_fact(ftxt, fobj.get("school"))
        has_ent = bool(fobj.get("school") or fobj.get("major_code"))
        return (0 if is_neg else 1, 0 if has_ent else 1, idx)

    _vec_targets: list[tuple[str, str]] = []
    try:
        # 阶段 A：极短写事务——绝不在持锁期间发 HTTP 请求（F-P0-01）
        with _a()._db() as con:
            if del_ids:
                from . import memory_recall as _mrec
                ph = ",".join("?" * len(del_ids))
                _old_del_rows = con.execute(
                    f"SELECT id, text, meta_json FROM user_memory WHERE owner=? AND kind='fact' AND id IN ({ph})",
                    [owner, *del_ids],
                ).fetchall()
                if has_rev_col:
                    # v6/v8 软删可审计回滚；同步刷新 updated_at 与 valid_to
                    _has_vt = "valid_to" in _mrec.user_memory_cols(con)
                    if _has_vt:
                        con.execute(
                            f"UPDATE user_memory SET revoked=1, valid_to=?, updated_at=? WHERE owner=? AND kind='fact' AND id IN ({ph})",
                            [now, now, owner, *del_ids],
                        )
                    else:
                        con.execute(
                            f"UPDATE user_memory SET revoked=1, updated_at=? WHERE owner=? AND kind='fact' AND id IN ({ph})",
                            [now, owner, *del_ids],
                        )
                else:
                    con.execute(f"DELETE FROM user_memory WHERE owner=? AND kind='fact' AND id IN ({ph})", [owner, *del_ids])
                _mrec.remove_memory_artifacts(
                    con,
                    [str(dr_id) for dr_id, _, _ in _old_del_rows],
                    remove_fts=(not has_rev_col),
                    remove_vec=True,
                )
                for dr_id, dr_text, dr_meta in _old_del_rows:
                    _mrec.record_history(
                        con, mem_id=str(dr_id), owner=owner, op="REVOKE",
                        old_text=str(dr_text), new_text=None,
                        old_meta=dr_meta, new_meta=None,
                        src_thread=tid, created_at=now,
                    )
            if facts:
                _facts_capped = [
                    fobj for _, fobj in sorted(enumerate(facts), key=_fact_pri)[:5]
                    if isinstance(fobj, dict)
                ]
                _vec_targets = _fact_upsert(con, owner, tid, _facts_capped, now, user_text=question) or []
            if summary:
                con.execute("UPDATE threads SET summary=? WHERE thread_id=?",
                            (summary, tid))
            _a()._memory_evict(con, owner)
    except sqlite3.Error as e:
        _a()._log.warning("memory extract 落库降级: %s", e)
        _bump_mem("extract", "error")
        return

    # 阶段 B（无 DB 锁）+ 阶段 C（极短写事务批量落库预计算向量 BLOB，F-P0-01）
    if _vec_targets:
        from . import memory_recall as _mrec
        _emb_fn = _mrec.make_sidecar_embed_fn()
        if _emb_fn is not None:
            _packed_rows: list[tuple[str, bytes, int, str]] = []
            _dtype = os.environ.get("KY_MEM_VEC_DTYPE", "float16").strip().lower()
            if _dtype not in ("float16", "float32"):
                _dtype = "float16"
            for _mid_u, _txt_u in _vec_targets:
                try:
                    _raw_v, _v_model = _mrec.normalize_embed_output(
                        _emb_fn(_txt_u),
                        default_model=str(getattr(_emb_fn, "last_model", "") or "external"),
                    )
                    _pk = _mrec._pack_norm_vec(_raw_v, dtype=_dtype)
                    if _pk is not None:
                        _blob, _dim, _ = _pk
                        _packed_rows.append((_mid_u, _blob, _dim, _v_model))
                except Exception:
                    pass
            if _packed_rows:
                try:
                    with _a()._db() as vcon:
                        if _mrec.table_exists(vcon, "user_memory_vec"):
                            for _mid_u, _blob, _dim, _v_model in _packed_rows:
                                _mrec.write_packed_memory_vec(
                                    vcon, mem_id=_mid_u, owner=owner,
                                    blob=_blob, dim=_dim, model=_v_model, now=now,
                                )
                except sqlite3.Error as e:
                    _a()._log.warning("memory vec batch write skipped: %s", e)
                    _bump_mem("memory_vec", "sqlite_error")
    _bump_mem("extract", "llm" if (facts or summary or del_ids) else "empty")


def _bump_mem(stage: str, outcome: str) -> None:
    try:
        from . import audit as _audit
        _audit.bump(stage, outcome)
    except Exception:
        pass


def _memory_extract_async(owner: str, tid: str, question: str, answer: str,
                          slots: dict, rows: list[dict] | None):
    """轮末异步入队（有界池 2 线程；(owner,tid) 单槽尾合并，不静默丢改口轮）。"""
    if not _a()._mem_enabled(owner) or not tid or not _a()._mem_llm_enabled():
        _bump_mem("extract", "skipped")
        return
    key = (owner, tid)
    payload = (question, answer, slots, rows)
    with _PENDING_LOCK:
        if key in _PENDING:
            # MF-P1-05：正在执行时保留最新一轮快照，完成后继续消化一次
            _PENDING[key] = payload
            return
        if len(_PENDING) >= _PENDING_MAX:
            dropped = True
        else:
            _PENDING[key] = None
            dropped = False
    if dropped:
        # OPT-20261123-01B：满队丢弃本轮 LLM 抽取（规则记忆仍在 _thread_save），
        # 不阻塞答案流；计数进观测面。
        _bump_mem("extract", "dropped")
        return

    def _run():
        cur_payload = payload
        try:
            while cur_payload is not None:
                q_i, a_i, s_i, r_i = cur_payload
                try:
                    _a()._memory_extract_job(owner, tid, q_i, a_i, s_i, r_i)
                except Exception as e:                    # 兜底：绝不影响主流程
                    _a()._log.warning("memory extract job failed: %r", e)
                with _PENDING_LOCK:
                    nxt = _PENDING.get(key)
                    if nxt is not None:
                        _PENDING[key] = None
                        cur_payload = nxt
                    else:
                        _PENDING.pop(key, None)
                        cur_payload = None
        except Exception:
            with _PENDING_LOCK:
                _PENDING.pop(key, None)

    try:
        _MEM_POOL.submit(_run)
    except RuntimeError:                          # 解释器退出中
        with _PENDING_LOCK:
            _PENDING.pop(key, None)


def _memory_autowrite(con: sqlite3.Connection, owner: str, tid: str, slots: dict,
                      answer: str, summarize: bool, now: str,
                      title: str | None = None,
                      rows: list[dict] | None = None):
    """R34 规则提取（**legacy/test-only**；生产不再调用，仅作 legacy 行夹具）。

    零额外 LLM 调用：槽位事实 + 结论摘要 + 线程摘要。

    MEMORY-20261117-01：
    - slot:school / slot:majors / slot:year 按 (owner,kind) upsert，并**清空全部旧
      kind=slot 行**（旧行只按同文本删会让换校后的两个学校并存）；
    - 线程级 session 每 thread 一条：字段 + 结构化行摘要（`_rows_digest`）优先，
      答案首句兜底；闲聊轮保留上一轮结论，不把「结论」覆盖成空；
    - summarize 才写逐答案 summary（保持 R34 语义），session 字段有槽位即可更新。
    """
    if not _a()._mem_enabled(owner):
        return
    s = slots or {}

    def upsert_keyed(kind: str, text: str):
        row = con.execute("SELECT id FROM user_memory WHERE owner=? AND kind=?",
                          (owner, kind)).fetchone()
        if row:
            con.execute("UPDATE user_memory SET text=?, src_thread=?, updated_at=?"
                        " WHERE id=?", (text, tid, now, row[0]))
        else:
            con.execute(
                "INSERT INTO user_memory(id,owner,kind,text,src_thread,created_at,"
                "updated_at) VALUES(?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, owner, kind, text, tid, now, now))
        # 兼容期：keyed 模型一旦接管，旧 kind=slot 全部退出（含换校后的异值行）
        con.execute("DELETE FROM user_memory WHERE owner=? AND kind='slot'",
                    (owner,))

    schools = [str(x) for x in s.get("focus_schools") or [] if x]
    if not schools and s.get("school"):
        schools = [str(s["school"])]
    if schools:
        upsert_keyed("slot:school", "关注院校：" + "、".join(schools[:4]))
    codes = [str(c) for c in (s.get("major_codes") or []) if c]
    if not codes and s.get("major_code"):
        codes = [str(s["major_code"])]
    if codes:
        upsert_keyed("slot:majors", "关注专业：" + "、".join(codes[:8]))
    elif schools:
        # 数据轮但没有专业码（换校/全专业清单）：清掉旧 keyed 专业，
        # 纯闲聊轮（schools 也为空）不得误删用户已有记忆。
        con.execute("DELETE FROM user_memory WHERE owner=? AND kind='slot:majors'",
                    (owner,))
    yf, yt = s.get("year_from"), s.get("year_to")
    has_year = bool((yf and yt) or s.get("year") not in (None, ""))
    if yf and yt:
        upsert_keyed("slot:year", f"关注年份：{yf}–{yt}")
    elif s.get("year") not in (None, ""):
        upsert_keyed("slot:year", f"关注年份：{s['year']}")
    elif schools or codes:
        con.execute("DELETE FROM user_memory WHERE owner=? AND kind='slot:year'",
                    (owner,))

    # 旧 session 的结论：闲聊轮/空答案轮要保留，不能被 head="" 覆盖
    old = con.execute(
        "SELECT id, text FROM user_memory WHERE owner=? AND kind='session'"
        " AND src_thread=?", (owner, tid)).fetchone()
    old_concl = ""
    if old:
        m = _re.search(r"结论：(.*)$", old[1] or "")
        if m:
            old_concl = m.group(1).strip()

    head = ""
    if summarize:
        head = _re.split(r"[。！？\n]", str(answer or "").strip(), maxsplit=1)[0].strip()
        if len(head) >= 12:
            text = head[:_MEM_LEN]
            row = con.execute("SELECT id FROM user_memory WHERE owner=? AND text=?",
                              (owner, text)).fetchone()
            if row:
                con.execute("UPDATE user_memory SET updated_at=? WHERE id=?",
                            (now, row[0]))
            else:
                con.execute(
                    "INSERT INTO user_memory(id,owner,kind,text,src_thread,created_at,"
                    "updated_at) VALUES(?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, owner, "summary", text, tid, now, now))

    conclusion = _rows_digest(rows, s) or head or old_concl
    if title and (summarize or schools or codes or has_year):
        sess = f"会话「{title}」"
        if schools:
            sess += "院校：" + "、".join(schools[:3]) + "；"
        if codes:
            sess += "专业：" + "/".join(codes[:6]) + "；"
        if yf and yt:
            sess += f"年份：{yf}–{yt}；"
        elif s.get("year") not in (None, ""):
            sess += f"年份：{s['year']}；"
        if conclusion:
            sess += "结论：" + conclusion[:60]
        if old:
            con.execute("UPDATE user_memory SET text=?, updated_at=? WHERE id=?",
                        (sess[:_MEM_LEN], now, old[0]))
        else:
            con.execute(
                "INSERT INTO user_memory(id,owner,kind,text,src_thread,created_at,"
                "updated_at) VALUES(?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, owner, "session", sess[:_MEM_LEN], tid, now, now))
    _memory_evict(con, owner)


# MEMORY-20261117-01：跨会话指代词收口到 memory_terms.CROSS_SESSION_RE
# （强回指；「还是/之前」已删除，避免「金融还是会计好就业」误继承上一会话）。


def _inherit_notice(picked: dict) -> dict:
    focus = [str(x) for x in (picked.get("focus_schools") or []) if x]
    if not focus and picked.get("school"):
        focus = [str(picked["school"])]
    return {"school": picked.get("school"),
            "focus_schools": focus,
            "major_codes": picked.get("major_codes") or [],
            "major_code": picked.get("major_code"),
            "year": picked.get("year"),
            "year_from": picked.get("year_from"),
            "year_to": picked.get("year_to")}


def _topic_switch(q: str, prev: dict) -> bool:
    """FOCUS-RECOVERY：问句显式话题与当前焦点冲突 → 需要切换焦点。

    只在「用户明确说出话题词」时触发（如「金融那两个专业」），不会把
    「那2025呢」这类无话题追问误判为切换。话题词与当前关注专业/摘要
    都无关时才 True——避免同话题内重复提问也走跨会话恢复。"""
    from .query_parse import parse_topic
    topic = parse_topic(q)
    if not topic or not prev:
        return False
    from .query_parse import _TOPIC_TERMS
    terms = _TOPIC_TERMS.get(topic, ())
    # 当前焦点里若已含该话题词（含专业码映射），说明不是切换
    cur = " ".join(str(prev.get(k) or "") for k in
                   ("major_codes", "focus_schools", "school"))
    cur += " " + " ".join(str(x) for x in (prev.get("summary") or "").split()[:30])
    cur = cur.lower()
    if any(t in cur for t in terms):
        return False
    # 专业码→话题：081200/085404/083500 = 计算机；020204/025100 = 金融
    _CODE_TOPIC = {"081200": "计算机", "085404": "计算机", "083500": "计算机",
                   "085400": "计算机", "080900": "电子", "085401": "电子",
                   "020204": "金融", "025100": "金融", "1202Z1": "金融"}
    for c in (prev.get("major_codes") or []):
        if _CODE_TOPIC.get(str(c)) == topic:
            return False
    return True


def _resolve_ordinal(entities: dict | None, ordinal: dict | None,
                     current_turn: int | None = None) -> list[str] | None:
    """FOCUS-RECOVERY：按保序 recent_entities 取序数指代的子集。

    `turn` 作用域：超过 2 轮或话题已变则不解析（防跨话题污染）。
    """
    if not entities or not ordinal or ordinal.get("scope") != "recent":
        return None
    if current_turn is not None:
        turn = entities.get("turn")
        if turn is None or int(current_turn) - int(turn) > 2:
            return None
    items = entities.get("items") or []
    if not isinstance(items, list):
        return None
    from .query_parse import resolve_ordinal_items
    return resolve_ordinal_items(entities, ordinal)


def _active_negated_schools(owner: str) -> set[str]:
    """MEM-P0-3：返回该用户当前仍生效的否定院校（最新肯定晚于旧否定则豁免）。"""
    if not _a()._mem_enabled(owner):
        return set()
    try:
        with _a()._db() as con:
            rev_sql = " AND COALESCE(revoked, 0)=0" if _has_revoked_col(con) else ""
            frows = con.execute(
                "SELECT updated_at, meta_json FROM user_memory"
                f" WHERE owner=? AND kind='fact'{rev_sql}"
                " ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (owner, _MEM_SCAN)).fetchall()
    except sqlite3.Error:
        return set()
    latest_neg: dict[str, float] = {}
    latest_pos: dict[str, float] = {}
    for upd, mj in frows:
        if not mj or not _mem_ts_fresh(upd, _MEM_SESSION_TTL_DAYS):
            continue
        try:
            meta = json.loads(mj)
            if not isinstance(meta, dict):
                continue
        except ValueError:
            continue
        ns = _norm_school(meta.get("school"))
        if not ns:
            continue
        ep = _ts_epoch(upd)
        if meta.get("polarity") == -1:
            if ep >= latest_neg.get(ns, -1.0):
                latest_neg[ns] = ep
        else:
            if ep >= latest_pos.get(ns, -1.0):
                latest_pos[ns] = ep
    return {s for s, nt in latest_neg.items() if nt >= latest_pos.get(s, -1.0)}


def _topic_focus_from_history(tid: str, topic: str,
                              owner: str | None = None) -> dict | None:
    """话题切换兜底：从当前 thread 的历史问答按话题词找回旧焦点（过滤已否定校）。

    R36 实测「金融那两个专业」出现在 20 轮前，slot 已被后续轮覆盖，只能从
    thread_messages 恢复。只在显式话题切换路径调用，避免普通追问串入旧话题。
    """
    if not tid or not topic:
        return None
    from .query_parse import _TOPIC_TERMS
    terms = _TOPIC_TERMS.get(topic, ())
    if not terms:
        return None
    neg_schools = _active_negated_schools(owner) if owner else set()
    try:
        with _a()._db() as con:
            rows = con.execute(
                "SELECT role, content FROM thread_messages WHERE thread_id=?"
                " ORDER BY id DESC LIMIT 80", (tid,)).fetchall()
    except sqlite3.Error:
        return None
    for _role, content in rows:
        text = str(content or "")
        if not any(t in text.lower() for t in terms):
            continue
        schools = [str(x) for x in _extract_school_multi(text) if x]
        if not schools:
            one = _extract_school(text)
            schools = [one] if one else []
        if neg_schools and schools:
            schools = [s for s in schools if _norm_school(s) not in neg_schools]
        codes = [str(x) for x in _re.findall(r"(?<!\d)(?:0[1-9]|1[0-4])\d{2}[0-9A-Z]{2}(?!\d)", text)]
        if not (schools or codes):
            continue
        return {"school": schools[0] if schools else None,
                "focus_schools": schools,
                "major_code": codes[0] if len(codes) == 1 else None,
                "major_codes": codes[:8] or None,
                "reason": f"topic={topic}"}
    return None


def _inherit_cross_session_v3(owner: str, tid: str,
                              multi: bool = False,
                              topic: str | None = None,
                              near_year: bool = False) -> tuple[dict, dict, str] | None:
    """MEMORY-20261117-03/05：跨会话读取 slots + thread summary（只读，不写回）。

    只认 30 天内的 `slots_updated_at`（旧行回退 updated_at）；坏 JSON/非 dict
    形状跳过；`major_codes` 截到 8 个；summary 随 slots 一起返回供单源注入。
    `multi=True` 时只在复数校名回指下合并最近 2–3 个 thread 的焦点校/专业；
    首个 thread 已含 ≥2 校则直接返回，避免把更早的无关 thread 混进来。
    """
    try:
        with _a()._db() as con:
            rows = con.execute(
                "SELECT slots_json, summary,"
                " COALESCE(slots_updated_at, updated_at) AS ts"
                " FROM threads WHERE owner=? AND thread_id<>?"
                " AND slots_json IS NOT NULL"
                " ORDER BY ts DESC LIMIT 5",
                (owner, tid)).fetchall()
    except sqlite3.Error:
        return None
    if topic:
        from .query_parse import _TOPIC_TERMS
        terms = _TOPIC_TERMS.get(topic, ())

        def _topic_rank(row):
            text = (str(row[1] or "") + " " + str(row[0] or "")).lower()
            return 0 if any(t in text for t in terms) else 1

        rows = sorted(rows, key=_topic_rank)   # 话题匹配优先，时间仍作次级顺序
    elif near_year:
        # 「那2025呢」新 thread：只跳过没有明确学校/专业的空槽位线程，
        # 避免继承刚建的「那2025呢」自身空槽位；最新有效焦点仍排最前。
        def _has_focus(row):
            try:
                s = json.loads(row[0] or "{}")
            except (ValueError, TypeError):
                return False
            return bool(isinstance(s, dict)
                        and (s.get("school") or s.get("focus_schools")
                             or s.get("major_code") or s.get("major_codes")))

        rows = [r for r in rows if _has_focus(r)]
    neg_schools = _active_negated_schools(owner)
    picks: list[tuple[dict, str]] = []
    for sj, summary, ts in rows:
        if ts and not _mem_ts_fresh(ts, _MEM_SLOT_TTL_DAYS):
            continue
        try:
            slots = json.loads(sj)
        except (ValueError, TypeError):
            continue
        if not isinstance(slots, dict):
            continue
        picked = {k: slots.get(k) for k in _SLOT_KEYS
                  if slots.get(k) not in (None, "", [])}
        # MEM-P0-3：过滤已在 user_memory 明确否定且未重新肯定的学校，防跨会话复活
        if neg_schools:
            if picked.get("school") and _norm_school(picked["school"]) in neg_schools:
                picked.pop("school", None)
            fs = picked.get("focus_schools")
            if isinstance(fs, (list, tuple)):
                kept_fs = [x for x in fs if x and _norm_school(x) not in neg_schools]
                if kept_fs:
                    picked["focus_schools"] = kept_fs
                    if not picked.get("school"):
                        picked["school"] = kept_fs[0]
                else:
                    picked.pop("focus_schools", None)
        if not (picked.get("school") or picked.get("focus_schools")
                or picked.get("major_codes") or picked.get("major_code")):
            continue
        if isinstance(picked.get("major_codes"), (list, tuple)):
            picked["major_codes"] = [str(x) for x in picked["major_codes"] if x][:8]
        else:
            picked.pop("major_codes", None)
        picks.append((picked, str(summary or "")))
        if not multi:
            break
        # 单线程已有多校焦点（如「北邮和西电对比」）就是用户所指的两个学校。
        if len(picked.get("focus_schools") or []) >= 2:
            picks = [(picked, str(summary or ""))]
            break
        focus: list[str] = []
        for p, _ in picks:
            for s in (p.get("focus_schools")
                      or ([p["school"]] if p.get("school") else [])):
                if s and s not in focus:
                    focus.append(s)
        if len(focus) >= 2 or len(picks) >= 3:
            break
    if not picks:
        return None
    if not multi or len(picks) == 1:
        picked, summary = picks[0]
        notice = _inherit_notice(picked)
        if topic:
            notice["reason"] = f"topic={topic}"
        return picked, notice, summary
    base = dict(picks[0][0])
    first_summary = picks[0][1]
    focus: list[str] = []
    codes: list[str] = []
    summaries: list[str] = []
    for picked, summary in picks:
        for s in (picked.get("focus_schools")
                  or ([picked["school"]] if picked.get("school") else [])):
            if s and s not in focus:
                focus.append(s)
        for c in (picked.get("major_codes")
                  or ([picked["major_code"]] if picked.get("major_code") else [])):
            if c and c not in codes:
                codes.append(c)
        if summary and summary not in summaries:
            summaries.append(summary)
    if len(focus) <= 1:
        return picks[0][0], _inherit_notice(picks[0][0]), first_summary
    base["focus_schools"] = focus[:4]
    base["school"] = focus[0]
    if codes:
        base["major_codes"] = codes[:8]
        base.pop("major_code", None)
    notice = _inherit_notice(base)
    notice["focus_schools"] = focus[:4]
    return base, notice, "\n".join(summaries[:2])


def _inherit_cross_session(owner: str, tid: str) -> tuple[dict, dict] | None:
    """旧调用面：只返回 slots + notice（summary 由 v3 调用方使用）。"""
    got = _inherit_cross_session_v3(owner, tid)
    return (got[0], got[1]) if got else None


