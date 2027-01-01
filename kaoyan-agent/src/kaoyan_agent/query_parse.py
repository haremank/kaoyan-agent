# -*- coding: utf-8 -*-
"""QUERY-PARSE-P1-20261117-01：时间表达与指代的**单一解析器**。

router 与 planner 都从这里取年份槽位/指代标志，杜绝两处手写正则漂移。
只做确定性解析，不查库、不生成 SQL、不依赖 LLM。
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from datetime import date
from pathlib import Path

_YEAR4 = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
# 四位显式区间：2021-2026 / 2021—2026 / 2021至2026 / 2021到2026
_RANGE4 = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*[-—–~至到]\s*((?:19|20)\d{2})(?!\d)")
# 两位显式区间：21-25 / 21到25 / 21—25（按本世纪）。
# OPT-20261120 D1：命中后须过数量区间守卫——「招30-40人」类量词区间不是年份。
_RANGE2 = re.compile(r"(?<!\d)(\d{2})\s*[-—–~至到]\s*(\d{2})(?!\d)")
# 数量量词：区间后紧跟（「分」需排除「分数线/分数段」名词用法）；或区间前是
# 招生/费用/分数类语境。C4 修复：不含裸「招/招生/报考」——「招生21-25年分数线」
# 是合法年份区间，此前被裸「招生」误杀成 kind=none。
_QUANT_AFTER = re.compile(
    r"\s*(?:人|名|元|个|所|次|页|篇|门|道|位|岁|倍|%|％|万|张|条|项|间|台|套|字)|"
    r"\s*分(?![线数])")
_NUM_CTX = re.compile(
    r"(?:招生人数|拟招生|计划招生|报考人数|学费|排名|人数|名额|规模|"
    r"分数线|分数|批次线|复试线|"
    # C3（最终审核）：裸「招/招生/录取/报考」+ 区间后无「年」→ 数量语境；
    # 「招生21-25年」由 tail_starts_year 守卫放行，不误杀合法年份区间。
    r"招生|录取|报考|招)")
_NEAR = re.compile(
    # OPT-20261120 D2：「前N年」（N≥1 且有「年」字）与「近N年」同为 near 语义——
    # 此前「前两年院线」被序数指代劫持，时间侧 kind=none。
    r"近([一二两三四五六七八九十\d]{1,3})年|最近([一二两三四五六七八九十\d]{1,3})年"
    r"|前([一二两三四五六七八九十\d]{1,3})年")
# OPT-20261120 P2-1：多单年并列（「2023和2025」）——此前只解析首年，静默丢掉第二年。
# R3 F2：并列连接词扩到「,」「,」「空白」——「2024,2026」「2024 2026」此前
# 静默取首年查库；空格版要求两串四位数相邻（防「华科 2026 院线」误配）。
_CONJ_YEARS = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*年?\s*(?:和|与|跟|同|、|,|，)\s*(?:那?年?)?"
    r"\s*(?<!\d)((?:19|20)\d{2})(?!\d)"
    r"|(?<!\d)((?:19|20)\d{2})\s*年?\s+(?<!\d)((?:19|20)\d{2})(?!\d)"
    # T2：相邻「2023年2025年」（无连接词/无空格）同样是并列，不得静默取首年。
    # C4（最终审核）：第二个年份的「年」可省——「2023年2025哪个高」此前
    # 静默取首年；末尾 (?!\d) 防长数字串误切。
    r"|(?<!\d)((?:19|20)\d{2})\s*年\s*((?:19|20)\d{2})(?!\d)")


def conj_years(q: str) -> tuple[int, int] | None:
    """多单年并列 → (年1, 年2)；无则 None。入口统一 NFKC（T4 全角年份）。"""
    s = unicodedata.normalize("NFKC", q or "")
    m = _CONJ_YEARS.search(s)
    if not m:
        return None
    a = m.group(1) or m.group(3) or m.group(5)
    b = m.group(2) or m.group(4) or m.group(6)
    return int(a), int(b)


def multi_year_pair(q: str, today: int | None = None) -> tuple[int, int] | None:
    """并列多年（含「2025 和 2024」与「2025……前年」）→ (年1, 年2)。"""
    cy = conj_years(q)
    if cy:
        return cy
    t = today or date.today().year
    s = unicodedata.normalize("NFKC", q or "")
    y4s = [int(x) for x in _YEAR4.findall(s) if YEAR_MIN <= int(x) <= YEAR_MAX]
    if y4s and any(w in s for w in ("去年", "前年")) and not any(w in s for w in _HISTORY):
        y_rel = (t - 1) if "去年" in s else (t - 2)
        if y_rel != y4s[0]:
            return y4s[0], y_rel
    return None
_CN = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
       "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
YEAR_MIN, YEAR_MAX = 1900, 2100
_OUT_OF_BOUNDS_YEAR = re.compile(r"(?<![\d.])(?:21\d{2}|\d{4}(?=\s*年))(?![\d.])")


def out_of_bounds_year(question: str) -> int | None:
    """检查全部明确年份，跳过带金额、人数等单位的同形数字。"""
    text = unicodedata.normalize("NFKC", question or "")
    for match in _OUT_OF_BOUNDS_YEAR.finditer(text):
        year = int(match.group())
        tail = text[match.end():]
        tail = re.sub(r"^\s*[-—–~至到]\s*\d{4}(?!\d)", "", tail)
        if not YEAR_MIN <= year <= YEAR_MAX and not _QUANT_AFTER.match(tail):
            return year
    return None

# QUERY-PARSE-P1：序数/复数指代（学校或专业）——对象类型 + 索引
# P1-AUDIT：补「上面第二个」「上面第2个」「第2个/第两所」（裸第N，默认学校）。
# OPT-20261120 D2：「前N」必须跟（个|所|位）或校/专业名词才落序数分支——
# 否则「前两年院线」被劫持成「前两所学校」（量词名词可选是真 bug）。
# 裸「前N年」由 _NEAR 的时间分支接住（本正则不再匹配）。
_ORDINAL_RE = re.compile(
    r"第([一二两三四五六七八九十\d]+)\s*(?:个)?\s*(学校|院校|专业|大学|所)|"
    r"(前|上面(?:的)?(?:第)?)([一二两三四五六七八九十\d]+)\s*(?:个|所|位)?\s*(学校|院校|专业|大学|学院)|"
    r"(前|上面(?:的)?(?:第)?)([一二两三四五六七八九十\d]+)(?:个|所|位)|"
    r"第([一二两三四五六七八九十\d]+)个|"
    r"(它们|这些学校|上面几所|那几所)")
# 话题词（与 graph._MAJOR_TERMS 同族；这里只做话题识别，不做 DB 收窄）
_TOPIC_TERMS = {
    "金融": ("金融", "金融学", "金融专硕", "公司金融", "金融工程"),
    "计算机": ("计算机", "软件", "计算机技术", "计科", "软工", "cs"),
    "电子": ("电子", "通信", "集成电路"),
}
# 专业话题标签（供 api._topic_switch 判断焦点是否与话题冲突）
MAJOR_TOPIC_LABELS = tuple(_TOPIC_TERMS)


def parse_topic(q: str) -> str | None:
    """返回问句里显式的话题标签（金融/计算机/电子），无则 None。"""
    s = (q or "").lower()
    for label, terms in _TOPIC_TERMS.items():
        if any(t in s for t in terms):
            return label
    return None


# 短年份跨会话追问：「那2025呢」「2025年呢」不带实体名，但属于明确回指。
_SHORT_YEAR_FOLLOW_RE = re.compile(
    r"^\s*(?:那|那么)?\s*((?:19|20)\d{2})\s*年?\s*(?:呢|吗|\?)?\s*$")


def is_short_year_followup(q: str) -> bool:
    """是否为「那2025呢」这类**仅年份**的跨会话/跨轮追问。"""
    return bool(_SHORT_YEAR_FOLLOW_RE.match(q or ""))


def resolve_ordinal_items(entities: dict | None, ordinal: dict | None,
                          current_turn: int | None = None) -> list[str] | None:
    """从保序实体列表取序数子集；api 与 planner 共用，防两处口径漂移。

    `entities["expires_turn"]` 是落库时写下的最后可用轮次；router 传入
    `current_turn` 后即可拦截跨多轮的旧列表（防话题污染）。
    """
    if not entities or not ordinal or ordinal.get("scope") != "recent":
        return None
    if current_turn is not None and entities.get("expires_turn") is not None:
        try:
            if int(current_turn) > int(entities["expires_turn"]):
                return None
        except (TypeError, ValueError):
            return None
    if (entities.get("kind") and ordinal.get("kind")
            and entities["kind"] != ordinal["kind"]):
        return None                 # 专业列表不能被「第一个学校」当成校名
    items = entities.get("items") or []
    if not isinstance(items, list):
        return None
    ids = [str(x.get("id") or x.get("alias") or "").strip() for x in items
           if isinstance(x, dict)]
    ids = [x for x in ids if x]
    idx = ordinal.get("indices")
    if idx == "all":
        return ids or None
    out: list[str] = []
    for i in idx or []:
        if isinstance(i, int) and 0 <= i < len(ids) and ids[i] not in out:
            out.append(ids[i])
    return out or None


def parse_ordinal(q: str) -> dict | None:
    """序数/复数指代 → {kind: schools|majors, indices: [0,..]|"all", scope}。

    只解析，不查数据；`indices` 为 0-based，配合 api 的保序 recent_entities 取值。
    """
    q = unicodedata.normalize("NFKC", q or "")
    m = _ORDINAL_RE.search(q)
    if not m:
        return None
    kind = "schools"
    indices: list[int] | str = [0, 1]        # 前两个/它们 默认前二
    scope = "recent"
    if m.group(1):                            # 第N个学校/专业
        raw = m.group(1)
        n = _cn_num(raw)
        if n is None:
            return None
        indices = [n - 1]
        kind = "majors" if "专业" in (m.group(2) or "") else "schools"
    elif m.group(3):                          # 前N个(学校|专业)——名词可省但需量词（D2）
        raw = m.group(4)
        n = _cn_num(raw) if raw else 2
        if n is None:
            return None
        if m.group(3).startswith("上面"):
            indices = [n - 1]                 # 「上面第二个」= 第 N 个，不是前 N 个
        else:
            indices = list(range(min(n, 8)))
        if "专业" in (m.group(5) or ""):
            kind = "majors"
    elif m.group(6):                          # 前N个/所/位（无名词，量词必选——D2）
        raw = m.group(7)
        n = _cn_num(raw) if raw else None
        if n is None:
            return None
        if m.group(6).startswith("上面"):
            indices = [n - 1]
        else:
            indices = list(range(min(n, 8)))
    elif m.group(8):                          # 裸「第2个/第两所」：默认学校
        n = _cn_num(m.group(8))
        if n is None:
            return None
        indices = [n - 1]
    else:                                     # 它们/这些学校/上面几所
        indices = "all"
    return {"kind": kind, "indices": indices, "scope": scope}


# 核心指代（专业码继承 / 焦点延续）——与 memory_terms 的同族但这里更宽
_FOLLOW_MAJOR = re.compile(
    r"这两个|这俩|那两个|那俩|这些专业|上述专业|它们|该专业|这个专业|这几个|"
    r"前两个|前俩|上面第[一二三四\d]个|第[一二三四\d]个专业")
_STRONG_TIME = ("去年", "前年", "历年", "逐年", "每年", "年年")
# P1-AUDIT：全部年份语义（与 _STRONG_TIME 分开，避免「去年」子串吞掉「历年」）
_HISTORY = ("历年", "逐年", "每年", "年年", "各年")


def _cn_num(t: str) -> int | None:
    if not t:
        return None
    if t.isdigit():
        return int(t)
    if t in _CN:
        return _CN[t]
    if "十" in t:
        a, _, b = t.partition("十")
        return (_CN.get(a, 1) if a else 1) * 10 + (_CN.get(b, 0) if b else 0)
    return None


def parse_time(q: str, today: int | None = None) -> dict:
    """返回 {year, year_from, year_to, kind}；单年与区间互斥，区间优先。

    kind: range4 | range2 | near | relative | single | multi-years | none
    """
    today = today or date.today().year
    q = unicodedata.normalize("NFKC", q or "")   # T4：全角数字/标点归一
    out = {"year": None, "year_from": None, "year_to": None, "kind": "none"}
    m = _RANGE4.search(q)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if a > b:
            a, b = b, a
        out.update(year_from=a, year_to=b, kind="range4")
        return out
    m = _RANGE2.search(q)
    if m:
        # OPT-20261120 D1：数量区间守卫——区间后紧跟量词（「招30-40人」「30-40分」）
        # 或区间前是招生/费用/分数语境 → 不是年份，不注入区间。
        tail = q[m.end():m.end() + 4]
        head = q[max(0, m.start() - 6):m.start()]
        # C4：「招生21-25年」的「年」在区间后，属年份表达；不能因 head 含
        # 招生类词就误杀（此前 kind=none，静默丢区间）。
        tail_starts_year = bool(re.match(r"\s*年", tail))
        if not (_QUANT_AFTER.match(tail)
                or (not tail_starts_year and _NUM_CTX.search(head))):
            a, b = 2000 + int(m.group(1)), 2000 + int(m.group(2))
            if a > b:
                a, b = b, a
            out.update(year_from=a, year_to=b, kind="range2")
            return out
    m = _NEAR.search(q)
    if m:
        n = _cn_num(m.group(1) or m.group(2) or m.group(3))
        if n and 1 <= n <= 20:
            out.update(year_from=today - n + 1, year_to=today, kind="near")
            return out
    # OPT-20261120 P2-1：多单年并列（「2023和2025」）——不再只取首年静默查库，
    # 标 kind=multi-years 让 router 转确定澄清（一次查一个年份更准）。
    cy = conj_years(q)
    if cy:
        out.update(year=cy[0], kind="multi-years")
        return out
    # O2：显式年份与相对年份（去年/前年）同现且指向不同年份（如「2025 院线是多少，前年是多少」），
    # 不能让相对词静默吞掉显式年份；标为 multi-years 交澄清口径。
    _y4_all = [int(x) for x in _YEAR4.findall(q) if YEAR_MIN <= int(x) <= YEAR_MAX]
    if (_y4_all and any(w in q for w in ("去年", "前年"))
            and not any(w in q for w in _HISTORY)):
        _y_rel = (today - 1) if "去年" in q else (today - 2)
        if _y_rel != _y4_all[0]:
            out.update(year=_y4_all[0], kind="multi-years")
            return out
    # P1-AUDIT：「历年/逐年/每年/年年/各年」是**全部可得年份**，不是「去年」。
    # 此前被 _STRONG_TIME 的「去年」子串吞掉，静默变成 today-1 单年（错年）。
    # 解析层不查库，只给 kind；实际区间由 resolve_time_slots(supported=…) 展开。
    if any(w in q for w in _HISTORY):
        out.update(kind="history")
        return out
    # P1-AUDIT：「去年」与「前年」同现 = 明确两年区间，不是去年单年。
    if "去年" in q and "前年" in q:
        out.update(year_from=today - 2, year_to=today - 1,
                   kind="relative-range")
        return out
    if any(w in q for w in _STRONG_TIME):
        y = today - 1 if ("去年" in q or "前年" not in q) else today - 2
        out.update(year=y, kind="relative")
        return out
    m = _YEAR4.search(q)
    if m:
        y = int(m.group(1))
        if YEAR_MIN <= y <= YEAR_MAX:
            out.update(year=y, kind="single")
        else:
            out.update(year=None, kind="none")
    return out


_PLAN_CMP_KWS = ("计划", "招生", "推免", "名额", "人数", "扩招", "缩招", "统考指标")
_SCORE_CMP_BLOCK_RE = re.compile(r"(?:院线|复试线|分数线)\s*对比")


def is_plan_compare_pair(
    q: str,
    pair: tuple[int, int] | None,
    *,
    max_plan_year: int | None = None,
) -> bool:
    """共享判定：双年并列问句是否属于招生计划/名额对比（可直转区间查库）。

    保留 NEG-T2（「东南2023和2025院线对比」）及显式分数线对比的澄清契约；
    移除硬编码 2027 与过于宽泛的单独「口径」，补「扩招/缩招/统考指标」。
    """
    if not pair or len(pair) != 2:
        return False
    text = str(q or "")
    if _SCORE_CMP_BLOCK_RE.search(text):
        return False
    if not any(k in text for k in _PLAN_CMP_KWS):
        return False
    y1, y2 = int(pair[0]), int(pair[1])
    if max_plan_year is not None and max_plan_year in (y1, y2):
        return True
    return abs(y2 - y1) <= 1


def follows_major(q: str) -> bool:
    return bool(_FOLLOW_MAJOR.search(q or ""))


_TIME_KINDS = {"single", "range4", "range2", "near", "relative",
               "relative-range", "history", "multi-years"}


def resolve_time_slots(q: str, supported: tuple[int, int] | None = None,
                       today: int | None = None) -> dict:
    """把 parse_time 的结果收口成可执行年份槽位（router/planner 共用）。

    history（历年/逐年）需要 supported（库内实际年份范围）才能展开；解析层
    不查库，由调用方注入。supported 缺失时 history 返回空槽位——宁可只按
    焦点查最新年，也不猜一个错区间。
    """
    t = parse_time(q, today=today)
    kind = t.get("kind") or "none"
    year, yf, yt = t.get("year"), t.get("year_from"), t.get("year_to")
    if kind == "history":
        if supported and supported[0] and supported[1]:
            yf, yt = int(supported[0]), int(supported[1])
        else:
            yf = yt = None
        year = None
    elif kind == "relative-range":
        year = None
    return {"year": year, "year_from": yf, "year_to": yt, "kind": kind}


# ==== OPT-ALGO-S1：确定性同义词（agy P2-12：拒 HyDE 生成式改写）==========
# 用途：统考科目代码/领域词的确定性展开（如 408 → 计算机），供检索层
# weak LIKE 兜底扩召回。纪律：缺文件/坏文件一律静默 no-op——同义词是
# 增强，不是依赖；键值 NFKC 归一；子串互含不展开（防 MATCH/LIKE 冗余）。
_SYN_CACHE: dict = {"path": None, "mtime": None, "data": None}


def _synonyms_path() -> Path:
    env = os.environ.get("KAUYAN_SYNONYMS", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "data" / "synonyms.json"


def load_synonyms(path=None) -> dict:
    """读 synonyms.json（KAUYAN_SYNONYMS 可覆盖路径）；mtime 缓存；
    缺失/损坏 → {}（no-op，不抛不拖垮问答链路）。"""
    p = Path(path) if path else _synonyms_path()
    try:
        st = p.stat()
        if (_SYN_CACHE["data"] is not None and _SYN_CACHE["path"] == str(p)
                and _SYN_CACHE["mtime"] == st.st_mtime):
            return _SYN_CACHE["data"]
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
        out: dict[str, list[str]] = {}
        for k, vs in (raw or {}).items():
            ks = unicodedata.normalize("NFKC", str(k)).strip()
            vals = []
            for v in (vs or []):
                v = unicodedata.normalize("NFKC", str(v)).strip()
                if v and v != ks:
                    vals.append(v)
            if ks and vals:
                out[ks] = vals
        _SYN_CACHE.update(path=str(p), mtime=st.st_mtime, data=out)
        return out
    except (OSError, ValueError):
        return {}


def synonym_expand(tokens, syn: dict | None = None, cap: int = 4) -> list[str]:
    """确定性同义词展开：tokens → 额外候选词（去重、与原词互为子串不展开、
    封顶 cap）。调用方（fts.keywords_from_query）只把它放进 LIKE 兜底候选。"""
    if syn is None:
        syn = load_synonyms()
    seen = {unicodedata.normalize("NFKC", str(t)).strip() for t in (tokens or ())}
    seen.discard("")
    out: list[str] = []
    for t in sorted(seen):
        for v in syn.get(t, ()):
            if any(v == s or v in s or s in v for s in seen):
                continue
            if v not in out:
                out.append(v)
    return out[:cap]
