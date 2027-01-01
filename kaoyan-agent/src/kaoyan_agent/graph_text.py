"""R49: 校名/机构名抽取与地域对齐（原 graph.py 文本抽取块，行为不变）。

拆分动机：这段是纯函数（只依赖 re/regions），独立后 graph.py 只保留路由与节点。
外部契约不变：`kaoyan_agent.graph` 继续 re-export 全部同名符号。
"""
from __future__ import annotations

import re

from .regions import REGION_SCHOOLS as _REGION_SCHOOLS_MAP

_REGION_KEYS = frozenset(_REGION_SCHOOLS_MAP)


def _norm_question(q: str) -> str:
    """护栏判定前的归一化（**白名单式**，R27 引入、R29 收紧）。

    攻击者可在机构名中插任意不可见字符把「…大学/…学院」切开，从而绕过库外
    机构名护栏、拿库内他校数据错答（实测：`\u200b \u00ad \u2009 \u200a
    \u00a0 \u180e \u2063 \u3000 \u3164` 与普通空格都能触发）。黑名单永远
    补不全，故判定副本只保留 **CJK + 字母数字**，其余（空白/标点/不可见/控制）
    一律丢弃——「信息工程 大学」→「信息工程大学」。"""
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5]", "", q or "")


def _norm_with_clauses(q: str) -> str:
    """库外机构窗口判定的归一化：保留真实句读边界（转为 `|`），仅剥离空白与不可见字符。

    避免「…差异：北京理工大学(0752S2)」跨冒号把前句汉字拼进校名窗口，同时保持对
    「信息工程\u200b大学」等不可见插字的 100% 拦截。"""
    s = re.sub(r"[：:，,。.;；！!？?、()（）【】\[\]\n]+", "|", q or "")
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5|]", "", s)


def _norm_keep_parens(q: str) -> str:
    """保留括号（统一为全角）并剥离空白/标点/不可见字符，用于精确匹配带括号双校区校名。"""
    s = (q or "").replace("(", "（").replace(")", "）")
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fa5（）]", "", s)


# 后缀词直接找出现处即可。此前用 `CJK{2,12}(?:大学|学院|学校)` 会**贪婪跨名吞串**：
# 「华中科技和北京大学学校」被吞成一个 match，窗口只贴着串尾取候选 → 「北京大学」
# 不在窗口里 → 整句误判库外（对抗复核证伪，线上答成「只有北大，华科库里没数据」）。
_SUFFIX_RE = re.compile(r"大学|学院|学校")
# 泛称/疑问词：出现在机构名区域里 → 这是「北京有哪几所大学」这类泛指问句，不是具体校名
_GENERIC = ("哪些", "什么", "哪所", "哪几", "哪家", "哪间", "几家", "几所",
            "多少", "所有", "的", "这", "那")
# R40b：把上面拆成两类——疑问/量化词出现即跳过（泛指问句，不是具体机构名）；
# 虚词（的/这/那）只剥离、不跳过整段（红队实测：虚词让整段跳过库外判定，
# 「清华大学和这东华理工大学哪个好」被答成清华+东华大学——R29 语序绕过复活）。
_GENERIC_Q = ("哪些", "什么", "哪所", "哪几", "哪家", "哪间", "几家", "几所",
              "多少", "所有", "这些", "那几", "这几", "上面")
_GENERIC_SCHOOL_PHRASE_RE = re.compile(
    r"不指定|指定|之间|以上|以下|以内|超过|低于|高于|最低|最高|最弱|最强|"
    r"筛选|符合|满足|前[一二三四五六七八九十\d]|第[一二两三四五六七八九十\d]|"
    r"[一二两三四五六七八九十\d]+所|院线|分数线|复试线|国家线|复录比|"
    r"学费|学制|名额|计划|统考|推免|自命题|调剂"
)
_PARTICLES = ("的", "这", "那")
# MEMORY-20261117-02：话语/回指前缀只剥离**明确的指代**，不剥离「这江苏」这类
# 疑似真校名前缀——「这」后没有量词时不匹配（红队要求「这江苏大学」仍按区域判定）。
_ANAPHORA_LEAD_RE = re.compile(
    r"^(?:继续|接着|再看|然后|刚才|上次|上回|前面|上面|上述|它们|说的|提到的|"
    r"(?:这|那|该)(?:几所|几个|两个|两所|一所|一个|个|所|些|几)|"
    r"两个(?:学校|院校|大学)?|几所(?:学校|院校|大学)?|"
    r"(?:这|那|该)$)"
)


def _strip_anaphora(region: str) -> str:
    """剥离 region 开头的回指/话语词；剥空表示这是纯指代，不是机构名。"""
    s = region
    # MEMORY-20261117-05：「把/将/对/和/跟/与 + 刚才/两个」也是回指连接词；
    # 只在后接回指词时剥离，避免误伤「对外经济贸易大学」这类真校名。
    if s[:1] in "把将对和跟与" and _ANAPHORA_LEAD_RE.match(s[1:]):
        s = s[1:]
    for _ in range(4):
        m = _ANAPHORA_LEAD_RE.match(s)
        if not m:
            break
        s = s[m.end():]
    return s


# R40b：「换成X」修复只允许**口语动词前缀**被丢弃——红队实测：无约束的"任意后缀
# 对齐"会把「桂林电子科技大学」判成库内「电子科技大学」（12 条他校引用 + 模板
# 直接输出他校院线）。白名单式：region[:i] 必须恰好是下列之一。
_LEAD_IN = ("把", "将", "换成", "换到", "换为", "换", "改成", "改为", "改到", "改",
            # R63：联网引导语（实测「联网查一下上海财经」因前缀剥不掉被误判库外
            # 机构、清空校名槽位）——补入词表后「联网+查一下」可整词切分。
            # R64：「联网搜索」组合与「搜索/搜」单词补全（实测「联网搜索印证一下
            # 华中科技大学…」仍清槽——「联网」+「搜索」两段切分缺「搜索」）。
            "联网搜索", "联网查一下", "联网查", "联网搜", "联网",
            "网上搜索", "网上查", "网上找", "网上搜", "网上", "上网查", "上网搜", "上网",
            "网络搜索", "网络检索", "搜索一下", "搜一下", "搜索", "搜搜", "搜",
            "帮我搜", "帮我查",
            "查一下", "查查", "查询", "查", "看看", "看下", "看", "了解一下", "了解",
            "问一下", "问问", "问", "对比", "比较", "推荐", "介绍", "说说",
            # R64：核对类动词（用户实测「联网搜索印证一下华中科技大学…」——
            # 「印证」剥不掉仍清槽）。
            "印证一下", "印证", "验证一下", "验证", "核实一下", "核实", "确认一下",
            "确认", "查证一下", "查证",
            "关于", "针对", "分析", "评估", "预测", "预估", "预计", "估算", "测算",
            "我想", "想去", "想看", "想查", "想考", "帮我", "麻烦", "请",
            "要", "要考", "考", "报考", "读", "读研", "上", "去", "到", "报")
# 口语字符集（通道②）：只收常见虚词/动词/指代字，**刻意不含**地名与校名用字
# （大/学/中/华/东/南/北/京/师/理/工/科/技/交/通/电/子…都不在内）。
# R63：加「联/网」——「联网查一下」这类组合口语兜底（二字非校名用字）。
# R64：加「索」——「联网搜索」通道②字符级兜底。
_LEAD_CHARS = frozenset("我想知道问下查看找搜告诉给说讲介绍了解有没有是能可以请帮麻烦和跟与及对比较换个改来做去上到要听往一哪些点个位再来你询不谁求用联网索")


def _is_lead_in(prefix: str) -> bool:
    """口语前缀判定（两通道，任一成立即可）：

    ① 整串能被 `_LEAD_IN` 词表**完全切分**（「我想换成」=我想+换成、「帮我查一下」）；
    ② 每个字符都属常见虚词/动词字符集 `_LEAD_CHARS`——兜住「我想知道」「有没有」
       「我听说」这类组合式口语（词表永远枚举不全）。

    两条都刻意**排除地名/校名用字**（桂林、南方、南京…）：红队实测
    「桂林电子科技大学」曾被判成库内「电子科技大学」——因为前缀「桂林」被当噪声
    丢掉了。桂/林 不在字符集里 → 前缀不被承认 → 仍判库外（诚实答"未收录"）。
    地域键前缀（「上海的复旦大学」）由调用方用 `_REGION_KEYS` 单独放行。"""
    if not prefix:
        return False
    words = sorted(_LEAD_IN, key=len, reverse=True)
    i = 0
    while i < len(prefix):
        for w in words:
            if prefix.startswith(w, i):
                i += len(w)
                break
        else:
            break
    else:
        return True
    return all(ch in _LEAD_CHARS for ch in prefix)


def _known_names(pairs) -> set[str]:
    return {name for name, _ in pairs}


def _name_region(question: str, pos: int, width: int = 12) -> str:
    """后缀词之前紧邻的中文串（≤width 字）。

    归一化后文本只剩 CJK/字母数字，按 CJK 截取即可：
    「清华大学计算机学院」在「学院」前取到「清华大学计算机」。"""
    m = re.search(r"[\u4e00-\u9fa5]{0,%d}$" % width, question[:pos])
    return m.group(0) if m else ""


def _region_candidates(region: str):
    """区域本身 + 按连接词切出的尾段。

    R29i：多校并列句里前一个校名会污染后一个的区域（「华中科技和北京工业」——规则 B
    会以「华中科技」为前缀、把「和北京工业」里的「工业」当成在拼新校名）。但连接词也
    会出现在**院系名**里（「航空科学与技术学院」的「与」），所以不能无条件切：两种
    解读都作为候选，任一能与库内校名对齐即可。切开后不足 2 字的尾段丢弃（否则「同济」
    会被「同」吃掉）。"""
    yield region
    cut = -1
    for sep in ("还是", "以及", "和", "与", "跟", "同", "vs", "VS"):
        i = region.rfind(sep)
        if i >= 0 and len(region) - i - len(sep) >= 2:
            cut = max(cut, i + len(sep))
    if cut >= 0:
        yield region[cut:]


# 校名标记词：出现在「库内名之后的剩余部分」里，说明后面还在拼另一个机构名
# （「东华理工」的「理工」、「中南民族」的「民族」），不是在接院系。
_SCHOOL_WORDS = ("大学", "学院", "学校", "理工", "科技", "师范", "医科", "医学",
                 "财经", "农业", "农林", "工业", "交通", "民族", "林业", "建筑",
                 "航空", "航天", "海洋", "电力", "石油", "化工", "矿业", "地质",
                 "邮电", "政法", "外国语", "经贸", "工商", "传媒", "美术", "音乐",
                 "体育", "警察", "公安", "高等", "职业")


# 独立学院专名：以本部 2 字简称开头、但实为库外独立学院（R58E agy R4）——
# 「浙大城市学院」「厦大嘉庚学院」「南大金陵学院」「川大锦城学院」「武大珞珈学院」
# 等都不在本部 42 校库内，不得按规则 B 判成库内本部。
_INDEP_COLLEGE_WORDS = ("城市", "嘉庚", "金陵", "锦城", "锦江", "珞珈",
                        "现代科技", "世纪", "仁济", "宁波理工", "中山",
                        "科院", "应用技术")

# 并列连接词（R58E agy R4）：「…大学」后缀的剩余部分含它时，连接词后的尾段
# 在拼**另一**机构名（「山大好还是燕山大学」），不是本部的院系。只作用于
# 「…大学」后缀——院系名里的连接词（「航空科学与技术学院」的「与」）是合法
# 成分，R29h 保护用例明确不得切开。
_CONJ_WORDS = ("还是", "以及", "和", "与", "跟", "同", "对比", "相比")


def _tail_after_conj(rest: str) -> str | None:
    """rest 中最后一个并列连接词之后的尾段；无连接词返回 None（非并列结构）。"""
    cut = -1
    for w in sorted(_CONJ_WORDS, key=len, reverse=True):
        i = rest.rfind(w)
        if i >= 0:
            cut = max(cut, i + len(w))
    if cut < 0:
        return None
    return rest[cut:]


def _region_aligned(region: str, suffix_word: str, known: set[str]) -> bool:
    """机构名区域是否指向库内校名（R29f：补全精确 + 名后接院系）。

    A 补全精确：`region + 后缀词` 恰是库内校名——「清华」+「大学」=清华大学、
      「中国人民」+「大学」=中国人民大学（这条挡不住「东华理工」+「大学」）。
    A2 R40 口语前缀（换成/改成/查一下…）：丢弃的**前缀必须是口语动词白名单**
      （`_LEAD_IN`）里的一项，剩余部分 + 后缀词补全为库内名——「换成上海交通」
      +「大学」=「上海交通大学」。R39b 复盘实测：「换成上海交通大学」被 A 判不对齐
      → 整句判库外 → 清槽 → 答"未收录"，而上海交大就在库内（051 用例可复现）。
      R40b 收紧：红队实测无约束的后缀对齐会把「桂林电子科技大学」判成库内
      「电子科技大学」（他校数据错答）——故前缀必须来自白名单，不能任意丢字。
    B 名后接院系：区域以库内名 k 开头，且**剩余部分**不含校名标记词——「华科计算机」
      （剩「计算机」）、「清华大学计算机」都在此列；「东华理工」（剩「理工」）、
      「中南民族」（剩「民族」）、「中南林业科技」（剩「林业科技」）被挡。
    注意标记词只看剩余部分，不看 k 自身：否则「华科」+空剩余也会被误挡。"""
    if region + suffix_word in known:
        return True
    for i in range(1, len(region)):
        if (region[:i] in _REGION_KEYS or _is_lead_in(region[:i])) \
                and region[i:] + suffix_word in known:
            return True
    for k in known:
        if len(k) < 2 or not region.startswith(k):
            continue
        rest = region[len(k):]
        # R58E（agy R4）：简称 + 「学院」后缀防库外独立学院误配——
        # 「浙大城市学院」（rest=城市）不得判成本部「浙大」。连接词不在此限：
        # 院系名里的「与/和」（航空科学与技术学院）是合法成分（R29h 用例）。
        if suffix_word == "学院":
            if any(w in rest for w in _INDEP_COLLEGE_WORDS):
                continue
            return True
        # 校名标记词只在「…大学」后缀上判断：那里剩余部分在拼另一个完整机构名才可疑
        # （「东华理工」+大学、「中南民族」+大学）。「…学院」后缀上做同样判断会误杀
        # 「华科建筑学院」「哈工大航空学院」——建筑/工业/电力/交通/航空既是校名用字
        # 也是常见院系名用字（对抗复核实测，生产丢库内答案）。
        if any(w in rest for w in _SCHOOL_WORDS):
            continue
        # R58E（agy R4）：并列句「山大好还是燕山大学好」——rest 含连接词且尾段
        # 拼不成库内校名（燕山+大学≠库内）时，后半是另一机构名，不得按本部放行；
        # 「哈工大和北京理工大学」尾段拼得成（北京理工大学∈库内）则照常对齐。
        tail = _tail_after_conj(rest)
        if tail and tail + suffix_word not in known:
            continue
        return True
    return False


def _list_aligned(region: str, suffix: str, known: set[str]) -> bool:
    """R41a：多校列举连写（用户用顿号/逗号，归一化把标点删了）时逐名剥离再判。

    取「区域里最后一个库内全名」之后的剩余部分再判对齐：
    「…上海大学武汉大学清华」→ 武汉大学之后的「清华」→ 对齐；
    「…上海大学中国科学院」→ 上海大学之后的「中国科学院」→ 不对齐（判库外）。
    只认**完整校名**，所以「东华理工」剥不出「东华大学」，仍判库外。
    """
    for n in sorted((x for x in known if x.endswith(("大学", "学院", "学校"))),
                    key=len, reverse=True):
        i = region.rfind(n)
        if i < 0:
            continue
        rest = region[i + len(n):]
        if not rest:
            return True
        if any(_region_aligned(c, suffix, known)
               for c in _region_candidates(rest)):
            return True
    return False


def _unknown_inst(question: str, known: set[str]) -> bool:
    """问题里是否出现**库外机构名**（R29d：按后缀词出现处逐段判定）。

    逐个「大学/学院/学校」出现处取前面的机构名区域；区域含泛称/疑问词的跳过
    （「北京有哪几所大学」是泛指问句，不是具体机构名）。**纯回指**（「那个学校」
    「继续刚才那两个学校」）先剥离话语/指代词，剥空即跳过；真库外机构名仍拦下
    （「中国科学院大学」「上海纽约大学」）。只要有**任一**具体区域与库内校名对齐
    （「清华大学计算机学院」的「清华大学计算机」），整句就不判库外；全是具体区域
    且无一对齐才算库外。
    """
    for m in _SUFFIX_RE.finditer(question):
        region = _name_region(question, m.start())
        if not region or any(w in region for w in _GENERIC_Q):
            continue
        raw = region                            # R40b：保留剥虚词前的形态做地域指代判定
        region = _strip_anaphora(region)        # MEMORY-20261117-02：纯回指不是校名
        if not region:
            continue
        for pt in _PARTICLES:                   # R40b：虚词剥离后再判定（不跳过整段）
            region = region.replace(pt, "")
        if not region:
            continue
        # R40b：**「地域 + 的」是地域指代**（「成都的大学」「上海的学校」问的是该地院校），
        # 不是机构名——否则它会被判库外，把地域多校列表清空（实测：「成都的大学计算机
        # 分数线」答成"未收录"）。只认「的」：这/那是指示代词的**真校名**前缀
        # （「这江苏大学」「这中国科学院大学」必须仍判库外，红队用例）。
        if raw.endswith("的") and region in _REGION_KEYS:
            continue
        if m.group(0) == "学校" and _GENERIC_SCHOOL_PHRASE_RE.search(region):
            continue
        # 政策/身份固定词里的「大学生」（如「退役大学生士兵」「大学生志愿服务西部计划」）不是高校名；
        # 严格限定后续政策词或前置身份词，避免误放行「XX大学生物医学」等库外校名。
        if m.group(0) == "大学" and question[m.end():m.end() + 1] == "生":
            _tail_s = question[m.end():m.end() + 8]
            if (region.endswith(("退役", "退伍", "在校", "应届", "往届"))
                    or _tail_s.startswith(("生士兵", "生志愿", "生村官", "生入伍", "生服役"))):
                continue
        # R29g：**任一处**具体机构名区域不对齐即判库外——此前是「任一处对齐即不算库外」，
        # 于是语序可绕过（「清华大学和东华理工大学哪个好」里清华先对齐 → 整句判库内 →
        # 东华理工大学被答成东华大学）。
        if not any(_region_aligned(c, m.group(0), known)
                   for c in _region_candidates(region)) \
                and not _list_aligned(region, m.group(0), known):
            if m.group(0) == "学院":
                _cp = question[:m.start()].rsplit("|", 1)[-1]
                _br = re.search(
                    r"([\u4e00-\u9fa5]{2,12})(?:20[12]\d|\d{4,6})([\u4e00-\u9fa5]{1,10})$",
                    _cp,
                )
                _dept_stem = (
                    "计算", "软件", "电子", "信息", "人工", "网络", "网安", "数据",
                    "数学", "统计", "金融", "经济", "管理", "工商", "机械", "建筑",
                    "电力", "电气", "能源", "航空", "航天", "自动", "控制", "通信",
                    "光电", "材料", "物理", "化学", "生物", "医学", "药学", "法学",
                    "外语", "外国语", "人文", "新闻", "传播", "马克思", "研究生", "机电",
                )
                if (_br and not any(c in _br.group(1) for c in _CONJ_WORDS)
                        and not any(rk in _br.group(2) for rk in _REGION_KEYS)
                        and any(ds in _br.group(2) for ds in _dept_stem)
                        and any(_region_aligned(c, "学院", known)
                                for c in _region_candidates(_br.group(1) + _br.group(2)))):
                    continue
            return True
    return False


def _alias_hits(question: str, pairs) -> list[str]:
    """别名/全名命中（长名优先 + 命中即掩码）。

    单向的 `name in question` 会把短简称当成独立校名：DB 里「南理工」是南京
    理工大学的简称，而「华南理工大学」正含「南理工」→ 问华南理工却把南京
    理工大学也答进来（对抗审核实测）。故按名字长度降序扫描，命中后把该片段
    从工作串里挖掉，短名不再重复命中同一段文字。
    pairs 必须已按名字长度降序（iter_school_names_sorted()）——原先每次调用
    重排 1,769 对，每请求 3-6 次。"""
    work = question
    hits: list[str] = []
    for name, full in pairs:
        if name and name in work:
            if full not in hits:
                hits.append(full)
            work = work.replace(name, "\u3000" * len(name))
    return hits


def extract_school(question: str) -> str | None:
    from ._alias import iter_school_names_sorted

    hits = _alias_hits(question, iter_school_names_sorted())
    return hits[0] if hits else None


def _prepare_school_guard(raw_q: str, raw_norm_pairs, known: set[str]) -> tuple[str, set[str], list[str], str]:
    """统一预处理「华北电力大学保定校区」及 20 所带括号双校区/合署校名，供
    `extract_school_multi` 与 `_mentions_unknown_inst` 共享，防止两处判定口径漂移。"""
    clause_q = _norm_with_clauses(raw_q)
    paren_q = _norm_keep_parens(raw_q)
    q_norm = _norm_question(raw_q)
    q_check_src = clause_q
    known_check = set(known)
    paren_hits: list[str] = []
    hits_work = q_norm
    paren_work = paren_q
    campus_marker = "本校" if "本校" not in q_check_src else "匋校"
    marker_used = False
    for pf in sorted({f for _, f in raw_norm_pairs if f and "（" in f and "）" in f}, key=len, reverse=True):
        pm = re.fullmatch(r"([^（）]+)（([^（）]+)）([^（）]*)", pf)
        if not pm:
            continue
        pre, inn, suf = pm.group(1), pm.group(2), pm.group(3)
        pf_flat = pre + inn + suf
        matched_paren = pf in paren_work
        matched_flat = (not matched_paren) and (pf_flat in q_check_src)
        if not (matched_paren or matched_flat):
            continue
        if pf not in paren_hits:
            paren_hits.append(pf)
        marker_used = True
        if matched_paren:
            paren_work = paren_work.replace(pf, "\u3000" * len(pf))
            pat = re.escape(pre) + r"\|" + re.escape(inn) + (r"\|" + re.escape(suf) if suf else "")
            q_check_src = re.sub(pat + r"\|(?=[\u4e00-\u9fa5]{1,8}学院)", campus_marker, q_check_src)
            q_check_src = re.sub(pat, campus_marker + "|", q_check_src)
        else:
            q_check_src = re.sub(re.escape(pf_flat) + r"(?=[\u4e00-\u9fa5]{1,8}学院)", campus_marker, q_check_src)
            q_check_src = q_check_src.replace(pf_flat, campus_marker + "|")
        hits_work = hits_work.replace(pf_flat, "\u3000" * len(pf_flat))
    if marker_used:
        known_check.add(campus_marker)
    for cf in sorted({f for _, f in raw_norm_pairs if f and f.endswith("校区")}, key=len, reverse=True):
        if cf in q_check_src:
            q_check_src = q_check_src.replace(cf, " ")
    return q_check_src, known_check, paren_hits, hits_work


def extract_school_multi(question: str, cap: int = 4) -> list[str]:
    """模糊命中多校（R22 最长匹配修订）。

    ① 别名/全名精确包含（「华科」「上海财经大学」）→ 直接命中；
    ② 机构名护栏：问题里出现「…大学/…学院」而该名称与库内任何校名无前缀关系
       （如「中国科学院大学」库外）→ 返回空，交给未收录/联网，**不得错答他校**；
    ③ 前缀泛称：按最长可命中子串分层（≤8 字）。该层命中多校时，仅当子串
       ≤3 字（「上海」「北京」这类真泛称）才并列；≥4 字（「北京理工」）必须
       唯一命中（北京理工大学），否则视为无法确定。
    """
    from ._alias import iter_school_names, iter_school_names_sorted

    raw_q = question
    question = _norm_question(raw_q)           # R29：白名单归一化（丢空白/标点/不可见）
    pairs = iter_school_names()
    known = _known_names(pairs)
    raw_norm_pairs = iter_school_names_sorted()
    q_check_src, known_check, paren_hits, hits_work = _prepare_school_guard(raw_q, raw_norm_pairs, known)
    # R29j：库外机构名判定**前置**。R29g/h/i 之后判据已是精确的（「清华大学计算机学院」
    # 「华科建筑学院」都判库内），前置不再误伤正常问法；但能保证本函数**绝不返回库内他校**。
    if _unknown_inst(q_check_src, known_check):
        return []
    hits = _alias_hits(hits_work, raw_norm_pairs)
    if paren_hits or hits:
        return list(dict.fromkeys(paren_hits + hits))[:cap]
    if not re.search(r"院校|大学|学校|分数线|院线|名额|复试线|录取", question):
        return []
    fulls = list(dict.fromkeys(full for _, full in pairs))
    # ③ 前置：地域白名单优先（R40c）。AGENT-CORE 后底座 1,108 校——「上海院校
    # 分数线」的前缀泛称层会命中 20+ 所任意校（含研究院），cap=4 取序不稳定；
    # 地域键命中时直接返回 regions.py 精选清单（∩ 库内），保持确定性。
    from .regions import region_schools
    region_hits = [s for s in region_schools(question) if s in known]
    if region_hits:
        return region_hits[:cap]
    # ④ 最长可命中子串分层
    q = question
    for L in range(min(8, len(q)), 1, -1):
        layer: list[str] = []
        for i in range(0, len(q) - L + 1):
            tok = q[i:i + L]
            for full in fulls:
                if full.startswith(tok) and full not in layer:
                    layer.append(full)
        if not layer:
            continue
        if L <= 3:                       # 真泛称：允许并列（「上海」→ 3 校）
            return layer[:cap]
        if len(layer) == 1:              # 具体指向且唯一：北京理工 → 北京理工大学
            return layer
        layer.sort(key=len)              # 多命中取全名最短（最贴合）
        return [layer[0]]
    return []


def _mentions_unknown_inst(question: str) -> bool:
    """问题里出现库外机构名（与 extract_school_multi 同口径，R29b 窗口判定）。"""
    from ._alias import iter_school_names, iter_school_names_sorted

    pairs = iter_school_names()
    known = _known_names(pairs)
    q_check_src, known_check, _, _ = _prepare_school_guard(question, iter_school_names_sorted(), known)
    return _unknown_inst(q_check_src, known_check)
