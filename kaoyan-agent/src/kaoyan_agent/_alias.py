"""校名字典（从 DB/别名表加载；T004 骨架期由 DB 读取，失败退化为空表）。"""
from __future__ import annotations

import sqlite3
import threading

from .config import DEFAULT_DB as _DB, connect_catalog_ro, resolve_catalog_db  # A1 + 三库分离
_CACHE: list[str] | None = None
_CACHE_STAMP: float | None = None
# CAPABILITY-P1：并发重载时 A 线程的失败写回会覆盖 B 线程刚建好的缓存；
# 整段重建用 RLock 串行（sorted 缓存复用同一把锁，避免两处状态撕裂）。
_CACHE_LOCK = threading.RLock()

# R26：代码内简称覆盖表（**不改生产库**）。DB 的 school_abbr 偶有缺口或语义
# 偏移，例如北京大学的 abbr 只有专业昵称「软微/软微金融科技」，没有通用简称
# 「北大」→ 问「北大和清华」只答清华。
_EXTRA: tuple[tuple[str, str], ...] = (
    ("北大", "北京大学"),
    ("上交大", "上海交通大学"),
    ("中科大", "中国科学技术大学"),
    # R58E（审核 E2）：2 字通用简称不在派生规则覆盖内（派生只删「大学」后缀且
    # 长度 ≥3）——「上财083500」此前解析不出校名，planner 判 unknown 走 web
    # 兜底，而库内明明有该数据。只收无歧义的通行简称；「东大」（东北/东南两义）、
    # 「中南」（中南大学/中南财经两义）、「东南」（方位词）不收。匹配按长度降序，
    # 全名（如「四川大学」）先于 2 字简称命中，无子串误配。
    ("上财", "上海财经大学"),
    ("复旦", "复旦大学"),
    ("同济", "同济大学"),
    ("人大", "中国人民大学"),
    ("南大", "南京大学"),
    ("武大", "武汉大学"),
    ("浙大", "浙江大学"),
    ("天大", "天津大学"),
    ("川大", "四川大学"),
    ("湖大", "湖南大学"),
    ("吉大", "吉林大学"),
    ("厦大", "厦门大学"),
    ("兰大", "兰州大学"),
    ("山大", "山东大学"),
    ("华科", "华中科技大学"),
    ("北航", "北京航空航天大学"),
    ("北邮", "北京邮电大学"),
    ("西电", "西安电子科技大学"),
    # AGENT-CORE：dim_school.short_name 全空——旧 panel school_abbr 的 72 条
    # 生产简称整体迁移至此（R26 明确不收的「东南/中南/东大」仍排除；
    # 「东华」保留，最长匹配下不截胡全名「东华理工大学」）。
    # 「清华」原来自 catalog 简称，派生规则（≥3 字）覆盖不到，单列补回。
    ("清华", "清华大学"),
    ("上交", "上海交通大学"),
    ("上大", "上海大学"),
    ("中南财", "中南财经政法大学"),
    ("中海大", "中国海洋大学"),
    ("央财", "中央财经大学"),
    ("中大", "中山大学"),
    ("北交大", "北京交通大学"),
    ("北工大", "北京工业大学"),
    ("北师大", "北京师范大学"),
    ("北理", "北京理工大学"),
    ("北科大", "北京科技大学"),
    ("华东师大", "华东师范大学"),
    ("华理", "华东理工大学"),
    ("华电", "华北电力大学"),
    ("华南师大", "华南师范大学"),
    ("华工", "华南理工大学"),
    ("南理工", "南京理工大学"),
    ("南航", "南京航空航天大学"),
    ("南邮", "南京邮电大学"),
    ("南开", "南开大学"),
    ("合工大", "合肥工业大学"),
    ("哈工大", "哈尔滨工业大学"),
    ("哈工程", "哈尔滨工程大学"),
    ("大连海事", "大连海事大学"),
    ("大工", "大连理工大学"),
    ("太原理工", "太原理工大学"),
    ("贸大", "对外经济贸易大学"),
    ("新疆农大", "新疆农业大学"),
    ("暨大", "暨南大学"),
    ("杭电", "杭州电子科技大学"),
    ("软微", "北京大学"),
    ("软微金融科技", "北京大学"),
    ("上财金融科技", "上海财经大学"),
)


_SORTED_CACHE: list[tuple[str, str]] | None = None
_SORTED_ID: int | None = None


def iter_school_names_sorted() -> list[tuple[str, str]]:
    # 名字长度降序版（长名优先扫描用）。进程内一次排序；_CACHE 被整体替换
    # （测试注入/重建）时按对象 id 自动重排。
    global _SORTED_CACHE, _SORTED_ID
    with _CACHE_LOCK:
        pairs = iter_school_names()
        if _SORTED_CACHE is None or _SORTED_ID != id(pairs):
            _SORTED_CACHE = sorted(pairs, key=lambda p: -len(p[0]))
            _SORTED_ID = id(pairs)
        return _SORTED_CACHE


def iter_school_names() -> list[tuple[str, str]]:
    with _CACHE_LOCK:
        return _iter_school_names_unlocked()


def _iter_school_names_unlocked() -> list[tuple[str, str]]:
    """(匹配名, 归一全名) 列表，长名优先匹配（防「中南」截胡「中南财经政法大学」）。

    R65d：唯一无 mtime 失效的缓存补齐——底座换库（mtime 变化）后重建，不再
    停在旧库别名表直到重启。_CACHE 被外部直接注入（测试）时 _CACHE_STAMP
    保持 None，不触发失效。"""
    global _CACHE, _CACHE_STAMP
    cat_db = resolve_catalog_db(_DB)
    if _CACHE is not None:
        try:
            stamp = cat_db.stat().st_mtime
        except OSError:
            stamp = None
        if _CACHE_STAMP is not None and _CACHE_STAMP != stamp:
            _CACHE = None            # 底座换库 → 重建
            global _SORTED_CACHE     # 同步清降序缓存：仅靠 id(pairs) 判据在
            _SORTED_CACHE = None     # CPython 内存复用下可能碰巧漏判
        else:
            return _CACHE
    pairs: list[tuple[str, str]] = []
    try:
        try:
            _CACHE_STAMP = cat_db.stat().st_mtime
        except OSError:
            return []            # 库文件缺失：docstring 语义——失败退化空表
        con = connect_catalog_ro(cat_db)
        # AGENT-CORE：dim_school(name, short_name) 全量 1,108 校（含简称），
        # 覆盖原 panel+catalog 两源——catalog 的 1,000+ 无院线校已并入 dim_school。
        rows = con.execute(
            "SELECT name, short_name FROM dim_school WHERE name IS NOT NULL"
        ).fetchall()
        con.close()
        seen = set()
        for full, abbr in rows:
            if full and full not in seen:
                seen.add(full)
                pairs.append((full, full))
            if abbr and abbr not in seen and abbr != full:
                seen.add(abbr)
                pairs.append((abbr, full))
        for alias, full in _EXTRA:              # R26：覆盖表并入
            if alias not in seen:
                seen.add(alias)
                pairs.append((alias, full))
        # R29：派生「去掉 大学/学院 后缀」的常见短写法（华南理工/华中科技/上海交通/
        # 北京理工…）。DB 的 school_abbr 只收了一部分，缺的会连带两类错误：
        # ①并列多校时只认出一校（「华中科技和北京大学哪个好」只答北大）；
        # ②未登记的短写里含他校已登记别名造成子串误命中（「华南理工」含「南理工」
        #   → 把南京理工大学答进来）。派生名与原名同源，长度 ≥3 才收（「北京」这类
        #   2 字截断一律不要）。
        for full, _ in list(pairs):
            cands = []
            for suf in ("大学", "学院"):
                if full.endswith(suf) and len(full) - 2 >= 3:
                    cands.append(full[:-2])              # 华南理工 / 华中科技 / 北京理工
            if full.endswith("交通大学") and len(full) >= 6:
                cands.append(full[:2] + "交大")           # 上海交大 / 西安交大 / 西南交大
            for short in cands:
                # 「中国人民」「中国科学」这类国家级泛称前缀不派生：它们会出现在
                # 大量非本校语境里（实测「中国人民解放军信息工程大学」曾被判成人大）
                if short.startswith("中国") or short in seen:
                    continue
                seen.add(short)
                pairs.append((short, full))
    except sqlite3.Error:
        # 查询失败：本次返回空但**不写 _CACHE**（否则空别名表被 stamp 固化，
        # 库恢复后仍持续空直到 mtime 变化——agy 深审对源核实）。
        _CACHE_STAMP = None
        return pairs
    pairs.sort(key=lambda p: len(p[0]), reverse=True)
    _CACHE = pairs
    return pairs
