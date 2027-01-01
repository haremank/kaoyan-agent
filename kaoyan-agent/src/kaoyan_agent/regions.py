# -*- coding: utf-8 -*-
"""R40：地域 → 库内院校映射（P1-1）。

背景（R39b 复盘实证）：「江苏的院校分数线」被反问「想查哪所学校？」——因为泛称
层只认「校名以地域名开头」（上海X / 北京X 可并列），而江苏/成都/武汉等地域
没有前缀校名（南京大学、电子科技大学、武汉大学都不以地域名开头）。

本表是**静态白名单**：只收录当前库内（75 校）确有数据的院校，保持确定性、
零模型调用。`tests/test_region_r40.py` 会断言每个登记校都在库内、且每个地域
键至少命中一所——库扩容后若映射漏更，判据会红而不是静默降级。

使用约束（router 侧保证）：
- 只在问题**没有显式校名**时使用；
- 只在问题带"列表/数据"类词时使用（「我在江苏读书」不触发）；
- 返回顺序稳定（按表内顺序），便于测试与答案可复现。
"""
from __future__ import annotations

# 7 大区 → 省份（dim_school.province 为短名形态：北京/内蒙古/黑龙江）。
# 单源定义：tools/subject.py、tools/db.py 与 graph.py 共用，消除多处重复表。
REGION_PROVINCES: dict[str, tuple[str, ...]] = {
    "华北": ("北京", "天津", "河北", "山西", "内蒙古"),
    "东北": ("辽宁", "吉林", "黑龙江"),
    "华东": ("上海", "江苏", "浙江", "安徽", "福建", "江西", "山东"),
    "华中": ("河南", "湖北", "湖南"),
    "华南": ("广东", "广西", "海南"),
    "西南": ("重庆", "四川", "贵州", "云南", "西藏"),
    "西北": ("陕西", "甘肃", "青海", "宁夏", "新疆"),
}
PROVINCES: tuple[str, ...] = tuple(
    sorted({p for ps in REGION_PROVINCES.values() for p in ps})
)
PROVINCE_KEYS: frozenset[str] = frozenset(PROVINCES)
SCHOOL_TYPES: tuple[str, ...] = (
    "综合类", "理工类", "师范类", "财经类", "医药类", "政法类",
    "农林类", "民族类", "语言类", "艺术类", "体育类", "军事类", "其他",
)
TIER_COLS: dict[str, str] = {"985": "is_985", "211": "is_211", "双一流": "is_dycl"}
STUDY_MODES: tuple[str, ...] = ("全日制", "非全日制")


def parse_multi_values(val: str | list[str] | tuple[str, ...] | set[str] | None) -> list[str]:
    """解析单选或多选字符串/序列（支持逗号/顿号/分号分隔），保序去重。"""
    if val is None or val == "":
        return []
    raw_items = list(val) if isinstance(val, (list, tuple, set)) else [val]
    out: list[str] = []
    for item in raw_items:
        s = str(item or "").strip()
        if not s:
            continue
        for sep in ("，", "、", ";", "；"):
            s = s.replace(sep, ",")
        for part in s.split(","):
            p = part.strip()
            if p and p not in out:
                out.append(p)
    return out


def parse_province_areas(val: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """解析 A/B 区（支持单选或多选 'A,B'）。"""
    out: list[str] = []
    for p in parse_multi_values(val):
        area = p.upper().rstrip("区")
        if area not in ("A", "B"):
            raise ValueError(f"国家线分区只能是 A 或 B: {p}")
        if area not in out:
            out.append(area)
    return out


def parse_study_modes(val: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """解析培养方式（支持 '全日制'/'非全日制'/'全日制,非全日制' 或简称 '全'/'非全'）。"""
    _MAP = {
        "全日制": "全日制", "全": "全日制",
        "非全日制": "非全日制", "非全": "非全日制",
    }
    out: list[str] = []
    for raw in parse_multi_values(val):
        for sub in raw.replace("或", ",").replace("/", ",").split(","):
            tok = sub.strip()
            if not tok:
                continue
            canon = _MAP.get(tok)
            if not canon:
                raise ValueError(f"未知培养方式: {tok}")
            if canon not in out:
                out.append(canon)
    return out


def parse_duration_years(
    val: str | float | int | list[float | int | str] | tuple[float | int | str, ...] | None,
) -> list[float]:
    """解析单选或多选学制年数（支持 '2,2.5,3' / '2年,3年' / [2, 3]）。"""
    if val is None or val == "":
        return []
    items = list(val) if isinstance(val, (list, tuple, set)) else parse_multi_values(str(val))
    out: list[float] = []
    for item in items:
        s = str(item).strip().rstrip("年制").strip()
        if not s:
            continue
        try:
            y = float(s)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"年制格式非法: {item}") from exc
        if not 1.0 <= y <= 6.0:
            raise ValueError(f"年制超出合理范围 (1–6年): {item}")
        y_clean = round(y, 1)
        if y_clean not in out:
            out.append(y_clean)
    return out


def parse_tiers(tier: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """解析单选或多选院校层级（支持 '985,211' / '985、211' / ['985','211']），保序去重。"""
    if not tier:
        return []
    if isinstance(tier, (list, tuple, set)):
        raw_parts = [str(x).strip() for x in tier]
    else:
        s = str(tier).strip()
        for sep in ("、", "/", "|", " ", "+"):
            s = s.replace(sep, ",")
        raw_parts = [p.strip() for p in s.split(",")]
    out: list[str] = []
    for p in raw_parts:
        if not p:
            continue
        if p not in TIER_COLS:
            raise ValueError(f"未知院校层级: {p}")
        if p not in out:
            out.append(p)
    return out

# 地域键 → 库内院校。键含省名与主要城市名；城市键只列该市院校，
# 省键列全省（含所有地级市）。
REGION_SCHOOLS: dict[str, list[str]] = {
    "北京": ["北京大学", "清华大学", "中国人民大学", "北京交通大学",
             "北京工业大学", "北京航空航天大学", "北京理工大学", "北京科技大学",
             "北京邮电大学", "北京师范大学", "中央财经大学",
             "华北电力大学"],
    "上海": ["复旦大学", "同济大学", "上海交通大学", "华东师范大学",
             "华东理工大学", "东华大学", "上海大学", "上海财经大学"],
    "天津": ["南开大学", "天津大学"],
    "重庆": ["重庆大学", "重庆邮电大学"],
    "江苏": ["南京大学", "东南大学", "南京航空航天大学", "南京理工大学",
             "南京邮电大学", "河海大学", "江南大学", "苏州大学"],
    "南京": ["南京大学", "东南大学", "南京航空航天大学", "南京理工大学",
             "南京邮电大学", "河海大学"],
    "苏州": ["苏州大学"],
    "无锡": ["江南大学"],
    "浙江": ["浙江大学", "杭州电子科技大学"],
    "杭州": ["浙江大学", "杭州电子科技大学"],
    "安徽": ["中国科学技术大学", "合肥工业大学", "安徽大学"],
    "合肥": ["中国科学技术大学", "合肥工业大学"],
    "福建": ["厦门大学", "福州大学"],
    "厦门": ["厦门大学"],
    "福州": ["福州大学"],
    "湖北": ["武汉大学", "华中科技大学", "武汉理工大学", "中南财经政法大学"],
    "武汉": ["武汉大学", "华中科技大学", "武汉理工大学", "中南财经政法大学"],
    "湖南": ["中南大学", "湖南大学"],
    "长沙": ["中南大学", "湖南大学"],
    "广东": ["中山大学", "华南理工大学", "华南师范大学", "暨南大学", "深圳大学"],
    "广州": ["中山大学", "华南理工大学", "华南师范大学", "暨南大学"],
    "深圳": ["深圳大学"],
    "四川": ["四川大学", "电子科技大学", "西南交通大学", "西南财经大学"],
    "成都": ["四川大学", "电子科技大学", "西南交通大学", "西南财经大学"],
    "陕西": ["西安交通大学", "西北工业大学", "西北大学",
             "西安电子科技大学", "西安邮电大学"],
    "西安": ["西安交通大学", "西北工业大学", "西北大学",
             "西安电子科技大学", "西安邮电大学"],
    "山东": ["山东大学", "中国海洋大学"],
    "济南": ["山东大学"],
    "青岛": ["中国海洋大学"],
    "辽宁": ["东北大学", "大连理工大学", "大连海事大学", "辽宁大学"],
    "沈阳": ["东北大学", "辽宁大学"],
    "大连": ["大连理工大学", "大连海事大学"],
    "黑龙江": ["哈尔滨工业大学", "哈尔滨工程大学"],
    "哈尔滨": ["哈尔滨工业大学", "哈尔滨工程大学"],
    "吉林": ["吉林大学"],
    "长春": ["吉林大学"],
    "山西": ["太原理工大学", "山西大学"],
    "太原": ["太原理工大学", "山西大学"],
    "河南": ["郑州大学"],
    "郑州": ["郑州大学"],
    "甘肃": ["兰州大学"],
    "兰州": ["兰州大学"],
    "新疆": ["新疆农业大学"],
}

# 列表/数据类词：带着这些词的地域问句才按"多校并列查询"处理，
# 否则「我在江苏读书」仍走自由对话。
# R40b（红队实测）：「怎么」「情况」太宽——「江苏的天气怎么样」被判成 8 校聚合
# （22 条引用挂在问天气的话上）；故移除这两个词，并加话题负向词兜底。
_DATA_WORDS = ("院校", "学校", "分数线", "院线", "复试线", "国家线", "招生",
               "名额", "报录比", "好考", "难考", "排名", "哪些",
               "对比", "推荐", "哪个好", "考情")
# 明显与"院校数据"无关的话题词：出现在句子里就不按地域聚合处理。
_NEG_TOPIC = ("天气", "气候", "气温", "旅游", "美食", "好吃", "好玩", "景点",
              "风景", "特产", "房价", "租房", "生活成本", "地铁", "快递")
# R40d（红队复测 C2）：「我想考北京的大学」只列出 4 所——「大学」不在 _DATA_WORDS。
# 但「大学」单独太宽（「我在江苏读大学」会误聚合 8 所），故要求同时带择校/列表意图。
_LIST_INTENT = ("哪些", "哪几", "哪个好", "怎么样", "好不好", "好考", "难考",
                "排名", "择校", "报考", "考研", "考", "推荐", "对比")


def _wants_data(q: str) -> bool:
    if any(w in q for w in _DATA_WORDS):
        return True
    # 「上海的大学」这类“地域+的大学”本身就是列表诉求（老前缀规则只命中 3 所）
    if "的大学" in q:
        return True
    return "大学" in q and any(w in q for w in _LIST_INTENT)


def region_schools(question: str) -> list[str]:
    """问题命中地域 + 数据类词 → 该地域的库内院校列表（顺序稳定）。

    地域键按长度降序匹配（「哈尔滨」先于「黑龙江」这类无关项无影响，但
    长度优先保证「苏州」不会被更短的键抢先命中——当前表里没有前缀冲突键，
    仍按降序处理以防未来加键时引入歧义）。
    """
    q = question or ""
    if any(w in q for w in _NEG_TOPIC):
        return []
    if not _wants_data(q):
        return []
    keys = sorted(REGION_SCHOOLS, key=len, reverse=True)
    hits: list[str] = []
    for k in keys:
        if k in q and k not in hits:
            hits.append(k)
    # 省份键会包含城市键（「江苏」与「南京」同时出现时取并集去重）
    out: list[str] = []
    for k in hits:
        for s in REGION_SCHOOLS[k]:
            if s not in out:
                out.append(s)
    return out
