"""R49: 引用/脚注/链接净化（原 graph.py 纯后处理块，行为不变）。

不依赖 LLM 运行时；graph.py 负责 re-export，api.py 的导入路径不变。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

_ENGINE_META = Path(__file__).resolve().parents[2] / "data" / "engine_meta.json"
# R51：按 mtime 缓存，避免每次判定都重读/解析整份 JSON（审计 D4 可缓存项）
_META_CACHE: dict = {"mtime": None, "data": {}}

# ============================================================
# R63c：LLM 输出净化——3065 网关的 v4.1-flash 会把思考独白写进正文
# （英文独白 "The user asks…" / 中文独白复述 system 指令）。
# 主防线是 <answer> 标记协议（DEFAULT_SYSTEM 约定，流式层与出口解析）；
# 本块是无标记时的兜底净化链。
# ============================================================
_ANSWER_MARK = "<answer>"
# 句段切分（无句读符串 + 尾随句读/换行）——独白剥离按 offset 截断用
_SEG_RE = re.compile(r"[^。！？.!?\n]+[。！？.!?\n]*")
# 中文元话语特征（模型复述 system 指令再回答——"根据系统提示，我应该…"）
_META_TALK_RE = re.compile(
    r"根据系统提示|系统提示里|我应该|我需要|我应基于|我要做|我要区分|我应答|"
    "用户问|用户让我|用户希望|简洁回答即可|回答要简洁|保持简洁|"
    "可以邀请用户|不要输出思考|不要声称|标注为未核验|标注未核验|"
    "直接答，|口语化。|口语化，|寒暄、关于")


def _strip_monologue(text: str) -> str:
    """模型把英文思考独白写进正文时，截掉首个中文句之前的英文独白。

    按句段 offset 截断，保留原文内部结构；独白末句可能无句号直接接中文
    （"…Keep有的，"）——截到段内首个中文字符；全文无中文则原样返回。"""
    if not text or not re.search(r"[\u4e00-\u9fff]", text):
        return text
    for m in _SEG_RE.finditer(text):
        cm = re.search(r"[\u4e00-\u9fff]", m.group(0))
        if cm:
            return text if (m.start() == 0 and cm.start() == 0) \
                else text[m.start() + cm.start():].lstrip()
    return text


def _strip_meta_talk(text: str) -> str:
    """剥掉正文头部的中文元话语独白。只截**开头连续**命中特征的句段——
    第一个不命中的句段即视为正文起点（offset 截断，保留原文结构）。"""
    if not text:
        return text
    for m in _SEG_RE.finditer(text):
        if not _META_TALK_RE.search(m.group(0)):
            return text if m.start() == 0 else text[m.start():].lstrip()
    return text


def _polish_answer(text: str) -> str:
    """R63c 出口净化兜底：先剥英文独白（至首个中文句），再剥头部中文元话语。"""
    return _strip_meta_talk(_strip_monologue(text))


def _take_answer(text: str) -> str:
    """<answer> 标记协议：有标记取标记后正文；无标记回落净化链。
    模型偶发输出闭合标记 `</answer>`——正文尾部一律剥掉。"""
    if not text:
        return text
    i = text.find(_ANSWER_MARK)
    if i >= 0:
        text = text[i + len(_ANSWER_MARK):].lstrip()
    else:
        text = _polish_answer(text)
    return text.replace("</answer>", "").rstrip()


def _citation_of(r: dict) -> dict:
    # A2FIX-A2（20261130）：dept_line 三制式标签（常规/300分制单科/199管理类
    # 联考）不含科目明细码；行级 plan_subjects（2027 计划科目码并集，
    # LINEAGE-20261122-04 的行级核验源）是正文科目码（832/682/881 等）的
    # 唯一行内来源。并入 subject_combo 使这类科目码在引用卡内可溯源
    # （断言 B 与 verifier 对 subject_combo 同字段扫数字）；
    # 行无 plan_subjects 时卡片与原语义逐字节一致。
    _sc = str(r.get("subject_combo") or "")
    _ps = str(r.get("plan_subjects") or "")
    if _ps:
        _have = set(re.findall(r"\d+", _sc))
        _add = [x for x in re.findall(r"\d+", _ps) if x not in _have]
        if _add:
            _sc = f"{_sc}（{','.join(_add)}）" if _sc.strip() else ",".join(_add)
    c = {
        "url": r["citation"]["url"],
        "quote": (r.get("citation") or {}).get("quote"),
        "evidence_ref": r["citation"]["evidence_ref"],
        "grade": r["citation"]["grade"],
        "checked_at": r["citation"]["checked_at"],
        "school": r.get("school"),
        "year": r["year"],
        "major_code": r["major_code"],
        "score_facts": {k: r[k] for k in (
            "yuanxian", "natline", "yuanxian_derived", "multi_line",
            "department_name", "department", "dept_name",
        ) if k in r},
        "subject_combo": _sc or None,
        "values": [v for v in (r.get("yuanxian"), r.get("score_w"),
                               r.get("natline")) if v is not None],
    }
    # GOLDTRACE：招生人数是数据区直接暴露给 LLM 的行内数字，正文一旦引用
    # 就必须在引用卡可复核（VPS 真实 LLM 口径 16/27 红案的主因）。
    _quota = r.get("quota")
    if isinstance(_quota, int) and not isinstance(_quota, bool):
        c["values"].append(_quota)
    _nrec = r.get("n_raw_rows")
    if isinstance(_nrec, int) and not isinstance(_nrec, bool):
        c["n_records"] = _nrec
    # DATA-MULTI：引用卡带出多院系/方向线范围，避免正文 340 与 quote 330 并列时
    # 看起来像矛盾（两者都是同一专业的官方原值）。
    if r.get("multi_line"):
        c["line_range"] = [r.get("dept_line_min"), r.get("dept_line_max")]
        c["n_dept_lines"] = r.get("n_dept_lines")
        c["line_note"] = (f"同专业多个院系/方向线：{r.get('dept_line_min')}–"
                          f"{r.get('dept_line_max')} 分，库内按最高分展示")
    # 聚合行只能证明对应的校×年×专业口径，不能代替具体院系。
    # 多线行的引用可能来自低值公告，不能直接给最高值附上该来源。
    score = r.get("yuanxian")
    if (c["url"] and isinstance(score, int) and not isinstance(score, bool)
            and not r.get("multi_line") and not r.get("yuanxian_derived")
            and not c["evidence_ref"] == "school_line_only"
            and re.search(rf"(?<![\d.]){score}\s*分", str(c["quote"] or ""))):
        c["fields"] = [{"key": "retest_score", "value": score,
                        "scope": "专业汇总"}]
    return c


def plan_citation(row: dict, school: str | None, *, quote: str | None = None) -> dict:
    """保留原 values 契约，同时为有来源的名额提供结构化口径。"""
    scope = row.get("plan_scope")
    dept = row.get("department_name")
    direction = row.get("direction_name") or row.get("direction_code")
    value = row.get("plan_count")
    total = row.get("total_plan_count")
    kept = value if value is not None else total
    values = [kept] if kept is not None else []
    duration = row.get("duration_years")
    if duration is not None:
        values.append(duration)
    values.extend(re.findall(r"\d{3}", str(row.get("exam_subject_codes") or "")))
    status = row.get("value_status")
    cite = {
        "url": row.get("source_url") or None, "quote": quote,
        "quote_verified": False, "evidence_ref": "fact_plan_2027",
        "grade": "【库·2027计划】", "value_status": status, "checked_at": row.get("checked_at"),
        "school": school, "year": 2027, "major_code": row.get("major_code"),
        "values": values,
    }
    if not cite["url"] or status != "observed":
        return cite
    fields = []
    scope_label = " · ".join(x for x in (scope, row.get("study_mode")) if isinstance(x, str) and x)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0 and scope in ("专业", "方向", "一级学科"):
        if scope != "方向" or direction:
            key = "exam_quota" if row.get("plan_excludes_exempt") == 1 else "plan_quota"
            fields.append({"key": key, "value": value, "scope": scope_label,
                           "department": dept, "direction": direction if scope == "方向" else None})
    # 总计划口径并非每行都明确为院系总额，保留原字段语义。
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0 and scope in ("专业", "一级学科"):
        fields.append({"key": "total_plan_quota", "value": total,
                       "scope": scope_label, "department": dept})
    if fields:
        cite["fields"] = fields
    return cite


def _load_engine_meta(raw_key: str) -> dict:
    try:
        mtime = _ENGINE_META.stat().st_mtime
        if _META_CACHE["mtime"] != mtime:
            _META_CACHE["data"] = json.loads(_ENGINE_META.read_text(encoding="utf-8"))
            _META_CACHE["mtime"] = mtime
        return (_META_CACHE["data"] or {}).get(raw_key, {})
    except (OSError, ValueError):
        return {}


def multi_line_note(rows: list[dict]) -> str:
    """DATA-MULTI：同专业多院系/多方向线时的确定性口径说明。

    视图按 dept_line_max 展示单一值，会把「计算机学院 330 / 测绘国重 340」
    折叠成 340。这里不改原始行，只把范围与展示口径说清楚。"""
    mv = [r for r in rows if r.get("multi_line")]
    if not mv:
        return ""
    parts = []
    for r in mv[:6]:
        lo, hi = r.get("dept_line_min"), r.get("dept_line_max")
        parts.append(f"{r['school']} {r['major_code']} {r['year']} 年："
                     f"{lo}–{hi} 分（多个院系/方向线，库内按最高分 {hi} 展示）")
    more = f" 等 {len(mv)} 条" if len(mv) > 6 else ""
    return ("口径提示：同专业存在多个院系或方向线——" + "；".join(parts) + more
            + "。具体院系/方向以学校官方公布为准。")


def _audit_footnotes(answer: str, rows: list[dict]) -> str:
    """R40：确定性口径脚注（R39 findings F1/F2）。

    提示词约束已被实测证伪（同一问题两次回答，一次标"推算值"一次不标），
    所以口径必须由代码兜底：命中行里有复算值 / 未分级行，而答案正文完全
    没提时追加脚注；正文已有表述则不动（避免重复）。"""
    notes: list[str] = []
    if any(r.get("yuanxian_derived") for r in rows) and not any(
            w in answer for w in ("校线", "资格线", "复算", "推算", "推导", "派生", "derived")):
        notes.append("口径提示：标注「校线」的条目为学校基本复试资格线（与国家线及公开差额口径对齐），"
                     "与官方复试门槛口径一致。")
    if any(not ((r.get("citation") or {}).get("grade")) for r in rows) and not any(
            w in answer for w in ("未分级", "历史面板", "无分级")):
        notes.append("口径提示：来源分级为空的条目来自未分级历史面板，未经官方核验，"
                     "请以学校研招网为准。")
    if any(r.get("multi_line") for r in rows) and not any(
            w in answer for w in ("多个院系", "多院系", "方向线", "院线范围")):
        note = multi_line_note(rows)
        if note:
            notes.append(note)
    return answer + ("\n\n" + "\n".join(notes) if notes else "")


# URL 终止边界：ASCII 括号/引号/反斜杠 + 中文句读、全角括号、各类引号，
# 以及 CJK 字符本身。CJK 终止确保 ASCII 逗号/分号/句点后接正文时，URL
# 词法也在首个汉字处停下，不会把「,院线999分」一起吞掉。
_URL_STOP = (r"\s<>()\[\]{}\"'`\\，。；：、！？（）【】「」『』《》〈〉“”‘’"
             r"\u3400-\u4dbf\u4e00-\u9fff")
_URL_MD_RE = re.compile(
    r"!?\[([^\]]*)\]\(\s*(https?://[^" + _URL_STOP + r"]+?)"
    r"(?:\s+\"[^\"]*\")?\s*\)")
_URL_ANGLE_RE = re.compile(r"<(https?://[^" + _URL_STOP + r"]+)>")
_URL_BARE_RE = re.compile(r"(?<![\[(<\w])(https?://[^" + _URL_STOP + r"]+)")


def strip_answer_urls(text: str) -> str:
    """移除 URL 但保留链接文字，供数字对账复用同一词法边界。"""
    text = _URL_MD_RE.sub(lambda m: m.group(1), text)
    text = _URL_ANGLE_RE.sub("", text)
    return _URL_BARE_RE.sub("", text)


_CITE_NUM_RE = re.compile(r"\[(\d{1,2})\]")


def sync_web_citations(answer: str, citations: list[dict]) -> list[dict]:
    """R41d（红队实测）：正文 `[n]` 与引用卡必须一致，不能靠裸子串清空。

    三类线上断链：
    1. 模型正文仍写着「330 分 [1]」，只因为复述了「没有可靠来源」就清空引用卡
       → 数字在、来源卡与链接全没（可被不可信网页 snippet 诱发）；
    2. 否定/转折句「不能说没有找到相关信息，但 [1] 与问题无关」被误伤；
    3. 引用卡给满 4 条、正文只引 [1][2]，卡片数与正文对不上。

    规则：**正文有 [n] 就以正文为准**（按最大编号前缀裁剪，编号语义不变）；
    只有正文没引用任何 [n] 且自述零来源时才清空。"""
    cited = {int(n) for n in _CITE_NUM_RE.findall(answer or "")}
    if not citations:
        return citations
    if cited:
        return citations[:max(cited)]
    if any(w in (answer or "") for w in ("没有找到相关", "没有可靠来源", "暂无相关",
                                         "未检索到相关", "没有找到与该问题")):
        return []
    return citations


def sanitize_answer_links(answer: str, citations: list[dict]) -> tuple[str, bool]:
    """R40（R39 F4）：答案里的 URL 必须逐字来自本次 citations。

    R39 实测：`_WEB_SYSTEM` 明写「url 只能用结果列表里出现过的」，模型仍按记忆
    补出 gszs.hust.edu.cn / cs.hust.edu.cn / yz.chsi.com.cn——提示词约束已证伪，
    必须输出后处理。不在引用白名单的 markdown 链接**降级为纯文本**、裸 URL 删除；
    返回（新答案, 是否发生剥离）。
    R40b（红队实测）：原正则漏 `[t](url "title")` 带标题与 `<url>` 尖括号两种写法
    → 已补；Phase 1A 起按完整归一化 URL（scheme+host+path+query）精确匹配，
    同 host 不同路径不再放行。"""
    from urllib.parse import urlsplit, urlunsplit

    def _norm_url(raw: str) -> str:
        try:
            p = urlsplit((raw or "").strip())
            scheme = p.scheme.lower()
            host = (p.hostname or "").lower()
            port = p.port
            if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
                host = f"{host}:{port}"
            return urlunsplit((scheme, host, p.path or "/", p.query, ""))
        except ValueError:
            return ""

    allowed = {_norm_url(c.get("url") or "") for c in citations if c.get("url")}
    allowed.discard("")
    stripped = False
    # 先精确遮罩已批准 URL（含中文路径），再做通用剥离：否则 CJK 终止边界
    # 会把合法中文路径截断成「招生/999.htm」。遮罩只在 URL 后接空白/中文/
    # 句读或文本末尾时生效，避免把更长未授权 URL 的前缀误当白名单。
    masked = answer
    placeholders: dict[str, str] = {}
    for i, raw in enumerate(sorted(
            {str(c.get("url") or "").strip() for c in citations if c.get("url")},
            key=len, reverse=True)):
        if not raw:
            continue
        token = f"\ue000KYURL{i}\ue000"
        # 边界：空白/CJK/中文句读/右括号，或后接空白/CJK 的 ASCII 标点。
        # 句点后接 ASCII 时视为 URL 内部字符，避免把白名单前缀误用于更长链接。
        _tail = r"$|[\s，。；：、！？（）【】「」『』《》〈〉“”‘’)\]}]"
        _ascii_tail = (r"[,;:.!?](?=$|[\s\u3400-\u4dbf\u4e00-\u9fff"
                       r"，。；：、！？（）【】「」『』《》〈〉“”‘’])")
        pat = re.compile(re.escape(raw) + r"(?=" + _tail + "|" + _ascii_tail + ")")
        masked, n = pat.subn(lambda _m, t=token: t, masked)
        if n:
            placeholders[token] = raw

    def _md(m: re.Match) -> str:
        nonlocal stripped
        if _norm_url(m.group(2)) not in allowed:
            stripped = True
            return m.group(1) or ""
        return m.group(0)

    def _angle(m: re.Match) -> str:
        nonlocal stripped
        if _norm_url(m.group(1)) not in allowed:
            stripped = True
            return ""
        return m.group(0)

    def _bare(m: re.Match) -> str:
        nonlocal stripped
        if _norm_url(m.group(1)) not in allowed:
            stripped = True
            return ""
        return m.group(0)

    out = _URL_MD_RE.sub(_md, masked)
    out = _URL_ANGLE_RE.sub(_angle, out)
    out = _URL_BARE_RE.sub(_bare, out)
    for token, raw in placeholders.items():
        out = out.replace(token, raw)
    return out, stripped
