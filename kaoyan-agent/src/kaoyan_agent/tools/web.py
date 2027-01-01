"""web_search / web_images —— 联网检索工具（R16；R24 主通道换国内直连 Bing）。

分层（R24 实测，2026-11，relay-node）：
1. **主通道 cn.bing.com 国内直连**（不走代理）：0.2s 可达、结果即中文高相关；
   解析 `li.b_algo` 块取直链/标题/摘要，图片解析 `m=` 内嵌 JSON 的 murl。
2. **兜底 ddgs 多后端并发竞速**（经 sing-box 代理）；注意 ddgs 9.16 的
   **引擎名**只有 yahoo/mojeek/brave/startpage/duckduckgo…，`google`/`bing`
   只是 provider 名，传进去会静默回退 auto（实测命中率约 40%、耗时 6–50s）。
- 返回 {title, url, snippet}，LLM 引用时只能引用列表内 URL，禁止编造链接；
- 图片搜索返回真实 image URL，前端 <img> 直出。
参考：Perplexity/DeepSeek 联网模式 = 搜索工具 + 结果进 prompt + 引用真实链接。
"""
from __future__ import annotations

import base64
import html as _html
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from .base import register

# ddgs **引擎名**偏好序（不是 provider 名：google/bing 是 provider，传了会
# 静默回退 auto）。实际可用集合因 ddgs 版本/平台而异，故运行时取交集。
_PREFERRED = ("yahoo", "mojeek", "brave", "startpage", "duckduckgo", "bing")
_CACHE_LOCK = threading.RLock()
_BACKENDS_CACHE: dict[str, tuple[str, ...]] = {}


def _backends(category: str = "text") -> tuple[str, ...]:
    """按已安装 ddgs **实际注册**的该类别引擎取交集（分类别缓存）。

    R24 教训：写死 "google"/"bing" 会触发 ddgs 的「backend 不存在 → 回退 auto」
    警告并让级联退化为单后端。注册集还**按类别**不同（实测 9.16.1：text 有
    yahoo/mojeek/brave/startpage/duckduckgo，images 只有 bing/duckduckgo）。"""
    with _CACHE_LOCK:
        if category in _BACKENDS_CACHE:
            return _BACKENDS_CACHE[category]
    try:
        from ddgs.ddgs import DDGS
        names = {e.name for e in DDGS()._get_engines(category, "auto")}
    except Exception:
        names = set()
    picked = tuple(b for b in _PREFERRED if b in names) or tuple(sorted(names))
    val = picked or ("duckduckgo",)
    with _CACHE_LOCK:
        _BACKENDS_CACHE[category] = val
        return _BACKENDS_CACHE[category]
_TIMEOUT = 6.0                                 # 单后端超时（ddgs 构造参数）
_DEADLINE = 9.0                                # 单轮总预算（等首个非空结果）
_TRIES = 2                                     # 整轮重试次数
_BING = "https://cn.bing.com"                  # 主通道：国内直连
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
_DIRECT_TIMEOUT = 6.0
_MAX_HTML = 800_000                            # 结果页读取上限（防超大响应）
_BLOCK_CAP = 40                                 # 单页最多解析的结果块
_BLOCK_LEN = 8000                               # 单块切片上限（防异常页放大）
_CACHE: dict[str, tuple[float, list]] = {}    # query -> (ts, results)
_CACHE_TTL = 600.0                             # 10min：重复问题零网络开销


def _cache_get(key: str) -> list | None:
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and time.time() - hit[0] < _CACHE_TTL:
            return hit[1]
    return None


def _cache_put(key: str, rows: list):
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), rows)
        if len(_CACHE) > 64:                      # LRU 简易上限
            for k in list(_CACHE)[:len(_CACHE) - 64]:
                _CACHE.pop(k, None)


def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", "", s))).strip()


def _http_get(url: str, timeout: float = _DIRECT_TIMEOUT) -> str:
    """直连取页（显式清空代理：服务进程带 socks 代理环境变量，
    国内直连目标不应绕出去）。

    R36：按 Content-Type → meta charset 取声明编码，缺省 UTF-8，失败回退
    GB18030；仍大量替换字符则**判失败**（宁可不给来源，也不把乱码喂给模型）。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with op.open(req, timeout=timeout) as resp:
        raw = resp.read(_MAX_HTML)
        declared = resp.headers.get_content_charset() or ""
    head = raw[:2048].decode("latin-1", "ignore")
    m = re.search(r'charset=["\']?([\w-]+)', head, re.I)
    if not declared and m:
        declared = m.group(1)
    for enc in (declared, "utf-8", "gb18030"):
        if not enc:
            continue
        try:
            text = raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
        if text.count("\ufffd") <= 30:
            return text
    raise ValueError("decode-failed")


def _unwrap(href: str) -> str:
    """Bing 的 /ck/a 跳转包装 → 取真实目标 URL；解不出则空（**绝不把跟踪
    跳转链接当来源引用**）。非 bing 包装的 http(s) 直链原样返回。"""
    href = _html.unescape(href or "")
    if not href.startswith("http"):
        return ""
    if "bing.com/ck/a" not in href:
        return href
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
    u = (qs.get("u") or [""])[0]
    if u.startswith("a1"):
        try:
            pad = "=" * (-len(u[2:]) % 4)
            got = base64.urlsafe_b64decode(u[2:] + pad).decode("utf-8", "replace")
            return got if got.startswith("http") else ""
        except Exception:
            return ""
    return ""


def _bing_cn_text(query: str, max_results: int) -> list[dict]:
    """主通道：cn.bing.com 结果页解析（国内直连，实测 ~0.2s / 200）。"""
    url = (f"{_BING}/search?q={urllib.parse.quote(query)}"
           f"&setlang=zh-CN&count={max_results}")
    html = _http_get(url)
    out: list[dict] = []
    # R27：先切分再定长切片，代替 `<li class="b_algo".*?</li>` 全页正则——
    # 后者在畸形响应上呈二次退化（实测 371KB 构造页 41s，单 worker 整进程卡住）。
    for blk in html.split('<li class="b_algo"')[1:_BLOCK_CAP + 1]:
        end = blk.find("</li>")
        blk = blk[:end if 0 <= end <= _BLOCK_LEN else _BLOCK_LEN]
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        link = _unwrap(m.group(1))
        if not link:
            continue
        snip = re.search(r'<p[^>]*>(.*?)</p>', blk, re.S)
        out.append({"title": _strip_tags(m.group(2))[:100], "url": link,
                    "snippet": (_strip_tags(snip.group(1))[:300] if snip else "")})
        if len(out) >= max_results:
            break
    return out


def _bing_cn_images(query: str, max_results: int) -> list[dict]:
    """主通道：cn.bing.com 图片页解析（m= 内嵌 JSON 的 murl 即真实图片地址）。"""
    html = _http_get(f"{_BING}/images/search?q={urllib.parse.quote(query)}"
                     f"&setlang=zh-CN")
    out: list[dict] = []
    # R27：`m="{.*?}"` 同样有二次退化风险（实测 371KB 异常页 7.4s）→ 按出现位置
    # 切段，每段限长后再取 JSON。
    blobs: list[str] = []
    pos = 0
    while len(blobs) < 120:
        i2 = html.find('m="{', pos)
        if i2 < 0:
            break
        # 只在 6KB 窗口内找收尾（R29：此前对整段余串 find，畸形页上退化成二次方
        # ——实测 368KB 假页 22.3s，单 worker 会整进程卡住）；窗口内没找到就整窗跳过。
        j2 = html.find('}"', i2, i2 + 6000)
        if j2 < 0:
            pos = i2 + 6000
            continue
        blobs.append(html[i2 + 3:j2 + 1])
        pos = j2 + 2
    for blob in blobs:
        try:
            d = json.loads(_html.unescape(blob))
        except Exception:
            continue
        img = str(d.get("murl") or "")
        if img.startswith("http"):
            out.append({"title": str(d.get("t") or "")[:80], "image": img})
        if len(out) >= max_results:
            break
    return out


def _one_text(backend: str, query: str, max_results: int) -> list:
    from ddgs import DDGS
    return list(DDGS(timeout=_TIMEOUT).text(query, max_results=max_results,
                                            backend=backend))


def _one_images(backend: str, query: str, max_results: int) -> list:
    from ddgs import DDGS
    return list(DDGS(timeout=_TIMEOUT).images(query, max_results=max_results,
                                              backend=backend))


def _race(call, backends) -> list:
    """并发跑各后端，返回第一个非空结果；整轮预算内无命中则空。

    注意：`shutdown(wait=False)` 不等的线程受 ddgs 自身 timeout 约束，最多
    再活 _TIMEOUT 秒即自然结束，不会累积。"""
    if not backends:
        return []
    ex = ThreadPoolExecutor(max_workers=len(backends))
    try:
        futs = [ex.submit(call, be) for be in backends]
        try:
            for f in as_completed(futs, timeout=_DEADLINE):
                try:
                    rows = f.result()
                except Exception:
                    continue
                if rows:
                    return rows
        except TimeoutError:                  # 预算内无人命中 → 交给调用方重试
            return []
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return []


def _cascade_text(query: str, max_results: int, tries: int = _TRIES) -> list[dict]:
    """兜底通道：ddgs 多后端并发竞速 + 整轮重试，输出归一化为 {title,url,snippet}。"""
    rows: list = []
    for _ in range(max(1, tries)):
        rows = _race(lambda be: _one_text(be, query, max_results), _backends())
        if rows:
            break
    out: list[dict] = []
    for r in rows:
        url, title = r.get("href") or "", r.get("title") or ""
        if url and title:
            out.append({"title": title[:100], "url": url,
                        "snippet": (r.get("body") or "")[:300]})
    return out


_STOP = ("的", "了", "吗", "呢", "怎么", "什么", "如何", "多少", "哪些", "哪个",
         "可以", "请问", "帮", "我", "一下", "关于", "以及", "还有")
_ORG_RE = re.compile(r"[\u4e00-\u9fa5]{2,12}(?:大学|学院|研究院|研究所|学校)")


def _key_terms(query: str) -> list[str]:
    """从查询里取「关键术语」：机构名 + 年份 + 其余 2 字以上中文/字母数字片段。"""
    q = query or ""
    terms = _ORG_RE.findall(q)
    terms += re.findall(r"20[12]\d", q)
    rest = _ORG_RE.sub(" ", q)
    for tok in re.split(r"[\s，,、。？?！!；;：:（）()\[\]【】]+", rest):
        tok = tok.strip()
        if len(tok) >= 2 and tok not in _STOP and not tok.isdigit():
            terms.append(tok)
    # 去重保序，机构名权重最高
    out, seen = [], set()
    for x in terms:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out[:8]


def _rank_by_relevance(rows: list[dict], query: str) -> list[dict]:
    """按关键术语命中重排（存量）。全部零命中时保留原序——宁可给弱相关结果，
    也不给空（联网兜底的价值就在于「有真链接」）。

    R41b：同分时优先官方源（.edu.cn / 研招网 / .gov.cn）——中转站搜索实测会混入
    培训机构与公众号转载，官方细则可信度更高。"""
    if len(rows) < 2:
        return rows
    terms = _key_terms(query)
    if not terms:
        return rows
    scored = []
    for i, r in enumerate(rows):
        title = r.get("title") or ""
        snip = r.get("snippet") or ""
        s = 0
        for term in terms:
            if term in title:
                s += 3
            elif term in snip:
                s += 1
        host = (r.get("url") or "").lower()
        if ".edu.cn" in host or "chsi.com.cn" in host or ".gov.cn" in host:
            s += 2
        scored.append((s, i, r))
    if all(s == 0 for s, _, _ in scored):
        return rows
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [r for _, _, r in scored]


# ==== R36：联网闸门（查询重写 / 结果合格性 / 乱码识别）====================
# 背景：线上实测「华科计算机2026院线」→ 华中科技大学百科/华中地区/华北划分，
# 「我该复试了」→ 百度百科「我」/《我的世界》。故联网必须过闸：查询带槽位，
# 结果必须与院校/领域词对齐，垃圾域与乱码直接丢弃；0 条合格就不给来源。

_JUNK_HOSTS = ("baike.baidu.com", "wapbaike.baidu.com", "baike.sogou.com",
               "baike.so.com", "mc.163.com", "taptap.cn")
_CHAT_MARKETING_HOSTS = (
    "offcn.com", "huatu.com", "wendu.com", "kuakao.com", "koolearn.com",
    "kaoyan365.cn", "neworiental.com", "xdf.cn", "htkaoyan.com", "233.com",
    "wangxiao.cn", "kaoyanb.com", "mbacashi.com",
)


def is_marketing_host(url: str | None) -> bool:
    """识别常见考研培训机构/广告引流域名，供 chat_node 联网检索优先降噪剔除。"""
    u = str(url or "").lower()
    return any(h in u for h in (*_JUNK_HOSTS, *_CHAT_MARKETING_HOSTS))
_FILLERS = ("请问", "帮我", "帮", "一下", "什么", "多少", "哪些", "怎么", "如何",
            "的", "了", "吗", "呢", "我")
_DOMAIN_WORDS = ("院线", "复试线", "分数线", "国家线", "报录比", "招生", "专业",
                 "复试", "考试科目", "录取")
_ORG_RE_ANY = re.compile(r"[\u4e00-\u9fa5]{2,12}(?:大学|学院|研究院|研究所)")


def is_garbled(text: str) -> bool:
    """乱码识别：U+FFFD、典型 mojibake 片段、或拉丁扩展区字符占比异常。

    只用于**丢弃/告警**，不改任何解码逻辑（R36：编码改造须先复现原串）。"""
    if not text:
        return False
    if "\ufffd" in text:
        return True
    if re.search(r"(锟斤拷|пƼ|Ð|Ñ|â€|ã‚|ãƒ)", text):
        return True
    bad = len(re.findall(r"[\x80-\xff]", text))
    return bad >= 4 and bad / max(1, len(text)) > 0.15


_SCORE_WORDS = ("院线", "复试线", "分数线", "录取线", "国家线")
_ENROLL_WORDS = ("招生简章", "专业目录", "考试科目", "招生计划", "参考书",
                 "招生人数", "学费", "收费标准", "学制", "年制", "培养计划", "培养方案")


def _detect_domain_terms(q: str) -> str:
    """按查询文本判类别给领域词（SEARCH-PLAN-P0：修 web.py:343 槽位污染）。"""
    q = q or ""
    if any(w in q for w in ("学费", "收费标准", "培养费")):
        return "学费 招生简章"
    if any(w in q for w in ("培养计划", "培养方案", "课程设置", "培养目标")):
        return "培养方案 培养计划"
    if any(w in q for w in ("学制", "年制", "修业年限")):
        return "学制 招生简章"
    if any(w in q for w in _SCORE_WORDS):
        # 注意子串语义：「复试分数线」不含连续「复试线」，gate 需「分数线」本体词
        return "院线 复试线 分数线"
    if any(w in q for w in ("复录比", "报录比", "差额比")):
        return "复录比 报录比 复试"
    if any(w in q for w in ("拟录取", "录取名单", "最低录取", "录取最低分", "录取均分", "录取均线")):
        return "拟录取名单"
    if "专业目录" in q or "招生目录" in q:
        return "专业目录 招生目录"
    if any(w in q for w in _ENROLL_WORDS):
        return "招生简章"
    return ""


def rewrite_data_query(query: str, *, school: str | None = None,
                       major_code: str | None = None,
                       year: int | None = None,
                       year_from: int | None = None,
                       year_to: int | None = None,
                       domain_terms: str | None = None) -> str:
    """把口语问题改写成检索句：槽位优先，附加领域词；无槽位时清洗原句。

    「那2027呢」+ prev 槽位 → 「华中科技大学 081200 2027 院线 复试线」。
    QUERY-PARSE-P1：区间与单年可带（检索句写「2021-2026」），避免
    「近6年 + 联网」时网源年份错配（与 DB 断链同类）。

    SEARCH-PLAN-P0（评审 D8-⑥）：领域词不再无条件拼「院线 复试线」——
    政策/科目/名额类查询此前被污染。显式 `domain_terms` 优先；否则按查询
    文本类别判定；带校名槽位的裸追问查不出类别时回退「院线 复试线」
    （历史主流追问场景，保持 r36 行为）。"""
    if domain_terms is None:
        domain_terms = _detect_domain_terms(query or "")
        if not domain_terms and school:
            domain_terms = "院线 复试线"
    parts: list[str] = []
    if school:
        parts.append(school)
    if major_code:
        parts.append(str(major_code))
    if year_from is not None or year_to is not None:
        parts.append(f"{year_from or '…'}-{year_to or '…'}")
    elif year:
        parts.append(str(year))
    if domain_terms:
        parts.append(domain_terms)
    base = " ".join(parts)
    if not school:
        q = query or ""
        for f in _FILLERS:
            q = q.replace(f, " ")
        q = re.sub(r"\s+", " ", q).strip()
        if q:
            base = q + " " + base
    return base.strip()


def qualify_results(rows: list[dict], *, school: str | None = None,
                    major_code: str | None = None, year: int | None = None,
                    year_from: int | None = None, year_to: int | None = None,
                    query: str = "", strict: bool = False,
                    state_out: dict | None = None) -> tuple[list[dict], int]:
    """保留与问题真正相关的网源；返回 (kept, dropped)。

    判定：剔除垃圾域与乱码；院校名（或问题里的机构名）+ 年份/专业码/领域词
    至少命中 2 分。无任何锚点（既无校名也提不出机构名）→ 全丢（宁可不说）。

    R36 二次收紧（线上实测的假阳性）：
    - 简称匹配**只用于库外机构**（库内校名必须全名命中）——否则「华中科技大学」
      的前 2 字「华中」会把「华中农业大学」也收进来；
    - `strict=True`（库内已有答案、联网只作补充时）要求结果真的带数据词或分数，
      首页/百科页不算补充来源。

    P1-AUDIT：`year_from/year_to` 为查询区间时，文中年份**全部落在区间外**的
    来源直接丢弃、命中区间 +1 分。此前区间只进检索句、不进闸门——「近3年」
    检索里 2019 年的页面照样可作补充引用（错年来源）。"""
    anchor = school
    if not anchor:
        m = _ORG_RE_ANY.search(query or "")
        anchor = m.group(0) if m else None
    # 只有「库外机构」才允许用简称（前 4 字）兜一下；库内校名必须全名
    anchor_alt = anchor[:4] if (anchor and not school) else None
    terms = [t for t in (str(major_code) if major_code else None,
                         str(year) if year else None) if t]
    has_range = year_from is not None or year_to is not None
    data_words = ("院线", "分数线", "复试线", "录取线", "国家线", "报录比",
                  "招生简章", "招生目录", "专业目录", "复试基本分数要求", "复试基本成绩要求")
    kept: list[dict] = []
    dropped = 0
    for r in rows:
        # R41d：无链接/非 http(s) scheme 不构成"来源"（红队实测空 url 与
        # javascript: 伪协议会原样进引用卡；前端拦得住，导出/API 消费者拦不住）。
        url = _http_url(r.get("url"))
        if not url:
            dropped += 1
            continue
        text = str(r.get("title") or "") + " " + str(r.get("snippet") or "")
        if any(h in url for h in _JUNK_HOSTS) or is_garbled(text):
            dropped += 1
            continue
        # 有锚点就必须命中锚点（全名，或库外机构的 4 字简称）：
        # 否则「华中农业大学」会凭「华中」+「2026 招生简章」混进来（线上实测）。
        if anchor and anchor not in text and not (anchor_alt and anchor_alt in text):
            dropped += 1
            continue
        # R64：无锚点（校名被清空后的兜底检索、机构名抽不到）不再无条件全丢——
        # strict=True（库内已有答案、联网只作补充）维持宁缺毋滥；strict=False
        # （零行兜底/用户强制层）改评分兜底：靠专业码/年份/领域词凑 2 分，
        # 垃圾域/乱码已在上面剔过。
        score = 0 if not anchor else (2 if anchor in text else 1)
        if strict and (not anchor or not (any(w in text for w in data_words)
                                          or re.search(r"\d{3}\s*分", text))):
            dropped += 1
            continue
        range_hit = False
        if has_range:
            years = [int(y) for y in re.findall(r"(?<!\d)(20\d{2})(?!\d)", text)]
            if years:
                in_range = [y for y in years
                            if (year_from is None or y >= year_from)
                            and (year_to is None or y <= year_to)]
                if not in_range:
                    dropped += 1
                    continue
                range_hit = True
        if any(t in text for t in terms):
            score += 1
        elif range_hit:
            score += 1
        if any(w in text for w in _DOMAIN_WORDS):
            score += 1
        if score >= 2:
            kept.append(r)
        else:
            dropped += 1
    # OPT-ALGO-S1（A3 / CRAG 三态可观测，agy P1-8）：gate_state 只经 state_out
    # 出参暴露——签名兼容（graph.py 本批不动，热文件让行），kept/dropped 语义不变。
    # correct=全保留；ambiguous=部分合格（CRAG blend 分支）；incorrect=fail-closed。
    if state_out is not None:
        if not rows:
            state = "no_input"
        elif kept and not dropped:
            state = "correct"
        elif kept:
            state = "ambiguous"
        else:
            state = "incorrect"
        state_out["gate_state"] = state
        state_out["kept"] = len(kept)
        state_out["dropped"] = dropped
    return kept, dropped


def _tavily_enabled() -> bool:
    """R41d：Tavily 默认关闭（用户自用额度不足，明确要求本产品不消耗）。

    保留为**显式开关**：只有 `KAUYAN_ENABLE_TAVILY=1` 才进链路；就此一条，
    避免「环境里恰好有 TAVILY_API_KEY」悄悄把用户的额度跑光。"""
    return (os.environ.get("KAUYAN_ENABLE_TAVILY") or "").strip().lower() in (
        "1", "true", "yes", "on")


def _tavily_text(query: str, max_results: int) -> list[dict]:
    """API 主通道（可选）：配了 TAVILY_API_KEY 才启用。

    R41a 实测：cn.bing.com 对多词中文查询会**忽略查询词**（问「华中科技大学
    081200 2026 院线」返回「华中地区百科/华中农业大学」），ddgs 级联 0 条。
    没有 API 后端时联网补充实际不可用，故这里提供可插拔的真正检索源。"""
    key = (os.environ.get("TAVILY_API_KEY")
           or os.environ.get("KAUYAN_SEARCH_KEY") or "").strip()
    if not key:
        return []
    body = json.dumps({"api_key": key, "query": query,
                       "max_results": max_results, "search_depth": "basic",
                       "include_answer": False}).encode()
    req = urllib.request.Request("https://api.tavily.com/search", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode())
    return [{"title": (x.get("title") or "")[:100], "url": x.get("url") or "",
             "snippet": (x.get("content") or "")[:300]}
            for x in (data.get("results") or [])]


def _anchor_missing(rows: list[dict], query: str) -> bool:
    """结果里完全没有查询主体（≥4 字中文词）→ 判定后端降级（Bing 忽略了查询）。

    只对**带空格、且含 ≥4 字中文主体**的检索句启用：`rewrite_data_query`
    产出的句子形如「华中科技大学 081200 2026 院线 复试线」。无空格的口语短句
    （「华科计算机2026院线」）没有可靠分段，跳过判定，保持旧的宽松行为。
    """
    toks = (query or "").split()
    if len(toks) < 2:
        return False
    anchor = ""
    for tok in toks:
        if re.fullmatch(r"[\u4e00-\u9fa5]{4,}", tok):
            anchor = tok
            break
    if not anchor or not rows:
        return False
    for r in rows:
        text = (r.get("title") or "") + (r.get("snippet") or "") + (r.get("url") or "")
        if anchor in text:
            return False
    return True


# ---------- 知乎通道已按渠道黑名单移除（2026-12-16 清理死代码） ----------
# 仅保留同名空壳函数以兼容旧测试与历史调用点的 monkeypatch（永不读取
# key、永不发请求）。管理台对应设置端点见 admin.py：读写均已下线。

_SETTINGS_TTL = 60.0
_SETTINGS_CACHE: dict[str, tuple[float, str | None]] = {}


def _setting(key: str) -> str | None:
    """运行面 app_settings 单键读取（管理台「外部搜索服务」卡设置），60s 缓存。"""
    import sqlite3
    from pathlib import Path

    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _SETTINGS_CACHE.get(key)
        if hit and now - hit[0] < _SETTINGS_TTL:
            return hit[1]
    val = None
    try:
        from ..config import resolve_runtime_db
        from .db import _DB as _db_mod
        p = resolve_runtime_db(_db_mod)
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        finally:
            con.close()
        if row and row[0] is not None and str(row[0]) != "":
            val = str(row[0])
    except (sqlite3.Error, ImportError, OSError):
        val = None
    with _CACHE_LOCK:
        _SETTINGS_CACHE[key] = (now, val)
    return val


def _zhihu_enabled() -> bool:
    """黑名单渠道：zhihu 永不接入（保留函数签名仅为兼容旧测试 monkeypatch）。"""
    return False


def _zhihu_key() -> str:
    """黑名单渠道：zhihu key 读取已移除（保留空壳兼容旧测试）。"""
    return ""


def _zhihu_text(query: str, max_results: int, scope: str = "global") -> list[dict]:
    """黑名单渠道：zhihu 检索实现已移除（保留空壳兼容旧测试）。"""
    return []


def _post_json(url: str, payload: dict, key: str = "", timeout: float = 30) -> dict:
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _norm_url(u: str) -> str:
    """去重键：去 scheme/query/fragment/尾斜杠（不同跟踪参数视为同一页）。"""
    u = (u or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = u.split("#", 1)[0].split("?", 1)[0]
    return u.rstrip("/")


def _dedupe(rows: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for r in rows:
        key = _norm_url(r.get("url") or "") or (r.get("title") or "")
        if key and key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _is_official(r: dict) -> bool:
    try:
        host = (urllib.parse.urlsplit(r.get("url") or "").hostname or "").rstrip(".")
    except ValueError:
        return False
    return host == "chsi.com.cn" or host.endswith((".edu.cn", ".gov.cn", ".ac.cn", ".chsi.com.cn"))


def _supplement_query(q: str) -> str:
    """0 官方源时的补充检索句：只保留校名 + 年份（去掉专业码/泛词）。

    「华中科技大学 081200 2026 院线 复试线」→「华中科技大学 研究生院 2026
    复试分数线」——实测能把 gszs.hust.edu.cn 这类官方页拉回来。

    R41d：口语问句常无空格（「桂林电子科技大学计算机2026院线」），按空格分词
    会漏掉校名 → 再加一次全句正则兜底（后缀锚定「大学/学院/学校」，让
    「桂林电子科技大学计算机」回溯出「桂林电子科技大学」）。"""
    q = q or ""
    school = next((t for t in q.split()
                   if re.fullmatch(r"[\u4e00-\u9fa5]{2,}(?:大学|学院|学校)", t)), "")
    if not school:
        m = re.search(r"[\u4e00-\u9fa5]{2,12}?(?:大学|学院|学校)", q)
        school = m.group(0) if m else ""
    year = next((t for t in q.split() if re.fullmatch(r"20[1-3]\d", t)), "")
    if not year:
        m = re.search(r"(?<!\d)(20[1-3]\d)(?!\d)", q)
        year = m.group(1) if m else ""
    if not school:
        return ""
    return f"{school} 研究生院 {year} 复试分数线".replace("  ", " ").strip()


def _http_url(u) -> str:
    """只放行 http(s) 链接：`javascript:` / `ftp:` / 空串一律降级为空。"""
    if not isinstance(u, str):
        return ""
    u = u.strip()
    return u if u.startswith(("http://", "https://")) else ""


def _clean_rows(rows) -> list[dict]:
    """R41d：统一清洗搜索行——坏条目**单条**丢弃，不再拖垮整批。

    红队实测：relay 某条 `url=123` 抛 AttributeError，整批（含正常结果）被
    当成 relay 失败。字段非字符串、缺链接、非 http(s) scheme 都只丢该条。"""
    out: list[dict] = []
    for r in rows if isinstance(rows, (list, tuple)) else []:
        if not isinstance(r, dict):
            continue
        url = _http_url(r.get("url") or r.get("href"))
        title = str(r.get("title") or "")[:100]
        snippet = str(r.get("snippet") or r.get("body")
                      or r.get("content") or "")[:500]
        if url and (title or snippet):
            out.append({"title": title, "url": url, "snippet": snippet})
    return out


def _off_topic(rows: list[dict], query: str) -> bool:
    """结果与查询主体完全无关（连校名/年份都没出现）→ 判定为垃圾批。

    R41d：红队实测 relay 故障期返回「旅游攻略」也会被缓存 10 分钟，后端恢复后
    同 query 仍拿缓存垃圾。此类批次不写缓存。"""
    subs = list(dict.fromkeys(_ORG_RE.findall(query or "")
                              + re.findall(r"20[12]\d", query or "")))
    if not subs or not rows:
        return False
    texts = [(r.get("title") or "") + (r.get("snippet") or "") + (r.get("url") or "")
             for r in rows]
    return not any(s in t for s in subs for t in texts)


def _finish(rows, q: str, max_results: int) -> list[dict]:
    """所有通道共用出口：清洗 → 去重 → 相关性排序 → 截断 → 条件缓存。

    整批与查询主体完全无关（连校名/年份都没有）时判为降级批次，返回空让调用方
    继续走下一条通道——既不写缓存，也不把垃圾当"检索成功"。"""
    rows = _dedupe(_clean_rows(rows))
    rows = _rank_by_relevance(rows, q)[:max_results]
    if not rows or _off_topic(rows, q):
        return []
    _cache_put("t:" + q, list(rows))
    return rows


def _relay_search_text(query: str, max_results: int) -> list[dict]:
    """R41b：本机 agent2api 中转站的批量搜索服务（WorkBuddy 等账号来源）。

    中转站 `POST /api/web-search/search` 返回
    `{"searches":[{"query":..., "results":[{title,url,content,...}]}]}`，结果质量
    远好于被降级的 Bing（实测 20 条考研查询 20/20 命中校名+数据词）。
    需配 `KAUYAN_RELAY_SEARCH_URL`（如 http://127.0.0.1:3065）与
    `KAUYAN_RELAY_SEARCH_KEY`；未配则跳过，不影响其他通道。"""
    base = (os.environ.get("KAUYAN_RELAY_SEARCH_URL") or "").rstrip("/")
    key = os.environ.get("KAUYAN_RELAY_SEARCH_KEY") or ""
    if not base or not key:
        return []
    data = _post_json(f"{base}/api/web-search/search",
                      {"queries": [query]}, key=key, timeout=10)
    out: list[dict] = []
    for s in data.get("searches") or []:
        if not isinstance(s, dict):
            continue
        for x in s.get("results") or []:
            if not isinstance(x, dict):
                continue
            url = str(x.get("url") or "").strip()
            title = str(x.get("title") or "")[:100]
            if not url and not title:
                continue
            out.append({"title": title, "url": url,
                        "snippet": str(x.get("content") or "")[:500]})
            if len(out) >= max_results:
                return out
    return out


def _preferred_web_hits(rows, query: str) -> list[dict]:
    rows = _rank_by_relevance(_dedupe(_clean_rows(rows)), query)
    admission_terms = _detect_domain_terms(query).split()
    if not admission_terms:
        return [] if _off_topic(rows, query) else rows
    if any(word in query for word in _SCORE_WORDS):
        admission_terms.extend(("复试基本分数要求", "复试基本成绩要求"))
    if "学费" in query:
        admission_terms.extend(("收费标准", "收费项目", "学术型硕士", "学术学位硕士"))

    school_match = _ORG_RE.search(query)
    years = set(re.findall(r"(?<!\d)20\d{2}(?!\d)", query))
    hits = []
    for row in rows:
        if not _is_official(row):
            continue
        title = row["title"]
        evidence = title + " " + row["snippet"]
        if (school_match and school_match[0] not in evidence
                or not any(term in evidence for term in admission_terms)):
            continue
        source_years = set(re.findall(r"(?<!\d)20\d{2}(?!\d)", title))
        if not source_years:
            source_years = set(re.findall(r"(?<!\d)20\d{2}(?!\d)", row["snippet"]))
        if len(years) == 1 and not years.intersection(source_years):
            continue
        hits.append(row)
    return hits


def _graduate_evidence_matches(title: str, snippet: str, pattern: str) -> bool:
    """Use only graduate material and require the requested fact in the excerpt."""
    graduate_title = "硕士" in title or "研究生" in title
    if ("本科招生" in title or re.search(r"高中毕业生|香港中学文凭|大学入学考试学科能力", title)):
        return False
    if "博士" in title and "硕士" not in title:
        return False
    return bool((graduate_title or "硕士" in snippet or "研究生" in snippet)
                and re.search(pattern, snippet))


def _filter_cross_school_rows(rows: list[dict], query: str) -> list[dict]:
    """目标校名明确时剔除异校公告，保留目标校或同主体有效来源。"""
    orgs = _ORG_RE.findall(query or "")
    if not orgs or len(rows) <= 1:
        return rows
    matched_idx = {
        i for i, r in enumerate(rows)
        if any(o in f"{r.get('title') or ''} {r.get('snippet') or ''}" for o in orgs)
    }
    if not matched_idx:
        return rows
    target_edu_hosts = {
        urllib.parse.urlsplit(str(rows[i].get("url") or "")).netloc.lower()
        for i in matched_idx
        if ".edu.cn" in str(rows[i].get("url") or "").lower()
    }
    kept: list[dict] = []
    for i, r in enumerate(rows):
        if i in matched_idx:
            kept.append(r)
            continue
        blob = f"{r.get('title') or ''} {r.get('snippet') or ''}"
        other_orgs = [o for o in _ORG_RE.findall(blob) if o not in orgs]
        if other_orgs:
            continue
        url = str(r.get("url") or "").lower()
        if ".edu.cn" in url and target_edu_hosts:
            host = urllib.parse.urlsplit(url).netloc.lower()
            if host not in target_edu_hosts:
                continue
        kept.append(r)
    return kept or rows


def _combo_clean_rows(raw_rows: list[dict], query: str, limit: int) -> list[dict]:
    """并发融合专用的轻量清洗：保留长摘要（≤1200 字），过滤营销站、知乎与异校漂移。"""
    cleaned: list[dict] = []
    seen: set[str] = set()
    for r in raw_rows if isinstance(raw_rows, (list, tuple)) else []:
        if not isinstance(r, dict):
            continue
        url = _http_url(r.get("url") or r.get("href"))
        if not url:
            continue
        u_low = url.lower()
        if (
            any(h in u_low for h in _JUNK_HOSTS)
            or any(h in u_low for h in _CHAT_MARKETING_HOSTS)
            or "zhihu.com" in u_low
        ):
            continue
        norm = url.split("#", 1)[0].rstrip("/")
        if norm in seen:
            continue
        title = str(r.get("title") or "")[:100]
        snippet = str(r.get("snippet") or r.get("body") or r.get("content") or "")[:1200]
        if not (title or snippet):
            continue
        seen.add(norm)
        cleaned.append({"title": title, "url": url, "snippet": snippet})
    cleaned = _filter_cross_school_rows(cleaned, query)
    cleaned = _rank_by_relevance(cleaned, query)[:limit]
    return [] if (not cleaned or _off_topic(cleaned, query)) else cleaned


@register("web_search")
def web_search(query: str, max_results: int = 5, *, required_major_code: str | None = None,
               known_url: str | None = None, evidence_pattern: str | None = None) -> dict:
    """网络搜索（主：本机中转站；兜底：Bing 直连 / ddgs 竞速）。

    out["results"] = [{title,url,snippet}]；失败时 out["error"] 说明原因，
    指定 required_major_code 时优先渠道须命中专业码。指定 known_url 时只接受该已复核来源。"""
    out: dict = {"results": [], "tool": "web_search", "query": query}
    q = (query or "").strip()
    if not q:
        out["error"] = "query 必填"
        return out
    if max_results > 8:
        max_results = 8

    if not required_major_code and not known_url and not evidence_pattern:
        try:
            from .search_pool import concurrent_search_enabled, concurrent_combo_search
            if concurrent_search_enabled():
                cached_c = _cache_get("c:" + q)
                if cached_c is not None:
                    return {**out, "results": [dict(r) for r in cached_c][:max_results],
                            "channel": "cache", "text_only": True}
                combo_hit = concurrent_combo_search(q, max_results, clean_rank_fn=_combo_clean_rows)
                if combo_hit and combo_hit.get("results"):
                    _cache_put("c:" + q, list(combo_hit["results"]))
                    out["results"] = combo_hit["results"]
                    out["channel"] = combo_hit["channel"]
                    out["quality_score"] = combo_hit["quality_score"]
                    out["latency_ms"] = combo_hit["latency_ms"]
                    out["early_stopped"] = combo_hit.get("early_stopped", False)
                    out["text_only"] = True
                    return out
        except Exception as exc:
            logging.getLogger(__name__).warning("concurrent_combo_search failed: %r", exc)

    from .search_pool import preferred_web_providers

    providers = preferred_web_providers()
    if providers:
        out["text_only"] = True
        code = (re.compile(rf"(?<![A-Za-z0-9]){re.escape(required_major_code)}(?![A-Za-z0-9])", re.I)
                if required_major_code else None)
        cache_key = (f"preferred-exact:{max_results}:{required_major_code}:{q}" if code
                     else f"preferred:{max_results}:{q}")
        if known_url:
            cache_key = f"{cache_key}:known:{known_url}"
        if evidence_pattern:
            cache_key = f"{cache_key}:graduate-evidence:{evidence_pattern}"
        cached = _cache_get(cache_key)
        if cached is not None:
            return {**out, "results": [dict(row) for row in cached], "channel": "cache"}
        available = False
        out["searched_channels"] = []
        for channel, caller, pool in providers:
            out["searched_channels"].append(channel)
            response = pool.execute_with_failover(
                query=q, max_results=max_results, caller=caller, max_attempts=1,
            )
            available |= not response["errors"]
            if known_url:
                rows = [r for r in _clean_rows(response["rows"]) if r["url"] == known_url]
            else:
                rows = _preferred_web_hits(response["rows"], q)
                if code:
                    rows = [r for r in rows if code.search(f"{r['title']} {r['snippet']}")]
                if evidence_pattern:
                    rows = [r for r in rows if _graduate_evidence_matches(r["title"], r["snippet"], evidence_pattern)]
            rows = rows[:max_results]
            if rows:
                _cache_put(cache_key, rows)
                return {**out, "results": rows, "channel": channel}
        if not available:
            out["error"] = "配置的联网搜索渠道暂不可用"
        return out

    cached = _cache_get("t:" + q)
    if cached is not None:
        out["results"] = [dict(r) for r in cached][:max_results]
        out["channel"] = "cache"
        return out

    errs: list[str] = []
    try:
        rows = _relay_search_text(q, max_results)
    except Exception as e:
        rows, _ = [], errs.append(f"relay:{type(e).__name__}")
    if rows:
        # R41c：0 官方源时补一次「研究生院」检索（只在 relay 通道，避免多打 Bing）
        if not any(_is_official(r) for r in _clean_rows(rows)):
            sup = _supplement_query(q)
            if sup:
                try:
                    rows = rows + _relay_search_text(sup, max_results)
                except Exception as e:
                    errs.append(f"relay_supp:{type(e).__name__}")
        rows = _finish(rows, q, max_results)
        if rows:
            out["results"] = rows
            out["channel"] = "relay"
            return out

    # L3 自研多 Key 池（Parallel → AnySearch → Keenable → Qianfan，严格不含 Tavily 与豆包/Exa/知乎）：
    # 仅显式开关 KAUYAN_ENABLE_SEARCH_POOL=1 时调度；最速 EWMA+对冲选钥，
    # 低质量（< threshold 或缺官方源）自动升级切换至下一级高精度源，只缓存最终胜出结果。
    try:
        from .search_pool import pool_enabled, pool_search_cascade
        if pool_enabled():
            def _pool_clean(raw_rows, pq, limit):
                cleaned = _rank_by_relevance(_dedupe(_clean_rows(raw_rows)), pq)[:limit]
                return [] if (not cleaned or _off_topic(cleaned, pq)) else cleaned

            pool_hit = pool_search_cascade(
                q, max_results, clean_rank_fn=_pool_clean,
            )
            if pool_hit and pool_hit.get("results"):
                _cache_put("t:" + q, list(pool_hit["results"]))
                out["results"] = pool_hit["results"]
                out["channel"] = pool_hit["channel"]
                out["quality_score"] = pool_hit["quality_score"]
                if pool_hit.get("latency_ms") is not None:
                    out["latency_ms"] = pool_hit["latency_ms"]
                if pool_hit.get("switched_reason"):
                    out["switched_reason"] = pool_hit["switched_reason"]
                return out
    except Exception as e:
        errs.append(f"search_pool:{type(e).__name__}")

    # 知乎通道已按渠道黑名单硬禁用（_zhihu_enabled 恒 False，不再调度）。
    if _tavily_enabled():
        try:
            rows = _tavily_text(q, max_results)
        except Exception as e:
            rows, _ = [], errs.append(f"tavily:{type(e).__name__}")
        rows = _finish(rows, q, max_results)
        if rows:
            out["results"] = rows
            out["channel"] = "tavily"
            return out

    try:
        rows = _bing_cn_text(q, max_results)
    except Exception as e:
        rows, _ = [], errs.append(f"bing_cn:{type(e).__name__}")
    # R41a：后端降级判据——Bing 忽略多词查询时会给「华中地区百科」这类结果，
    # 与其把它们当"检索成功但无关"，不如识别成降级并继续走 ddgs。
    if rows and _anchor_missing(rows, q):
        errs.append("bing_cn:anchor_missing")
        rows = []
    rows = _finish(rows, q, max_results)
    if rows:
        out["results"] = rows
        out["channel"] = "bing_cn"
        return out

    rows = _finish(_cascade_text(q, max_results), q, max_results)
    if rows:
        out["results"] = rows
        out["channel"] = "ddgs"
        return out
    out["error"] = ("搜索后端降级或无结果（中转站未配置 / Bing 忽略查询词 / "
                    "ddgs 无结果）" + (f" [{','.join(errs)}]" if errs else ""))
    return out


@register("web_images")
def web_images(query: str, max_results: int = 3) -> dict:
    """图片搜索；out["images"] = [{title, image}]（真实图片 URL，前端直出）。"""
    out: dict = {"images": [], "tool": "web_images", "query": query}
    q = (query or "").strip()
    if not q:
        out["error"] = "query 必填"
        return out
    cached = _cache_get("i:" + q)
    if cached is not None:
        out["images"] = [dict(r) for r in cached][:max_results]
        return out

    imgs: list[dict] = []
    try:
        imgs = _bing_cn_images(q, max_results)
    except Exception:
        imgs = []
    if not imgs:
        rows = _race(lambda be: _one_images(be, q, max_results),
                     _backends("images")[:3])
        for r in rows if rows else []:
            img = r.get("image") or ""
            if img:
                imgs.append({"title": (r.get("title") or "")[:80], "image": img})
            if len(imgs) >= max_results:
                break
    if not imgs:
        out["error"] = "图片搜索无结果"
    else:
        out["images"] = imgs[:max_results]
        _cache_put("i:" + q, list(out["images"]))
    return out
