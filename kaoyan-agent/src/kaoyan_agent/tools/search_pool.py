# -*- coding: utf-8 -*-
"""L3 外部搜索 Key 池、最速可用选钥与质量感知切换引擎（PLAN-KAOYAN-L3POOL-20261127-01）。

设计原则：
1. **严格隔离黑名单渠道**：本模块绝不加载或调用 `doubao`、`exa`、`zhihu`；
   `tavily` 仅在 `concurrent_combo_search` 且显式 `KAUYAN_ENABLE_TAVILY=1` 时限域调用；
2. **最短时间选出可用 Key（KeyPoolSelector）**：
   - 维护每把 key 的 `ewma_ms`（延迟指数滑动平均）、`quality_ema`（历史返回质量均值）、
     `in_flight`（在途并发）与分级故障冷却时间（401/403→24h、402→6h、429 指数退避、超时短期冷却）；
   - 按 `cost(k) = ewma_ms/1000 + 2.0*(1 - quality_ema) + 0.35*in_flight + 0.02*use_count`
     实时挑出最快最稳的可用 key；
   - 支持 `hedge_ms` 对冲备份请求：主 key 超出对冲阈值未回时并发派出备 key，优先采纳达标先回者；
3. **质量不佳自动切换（Quality Gate）**：
   - `score_batch_quality(rows, query)` 计算批次综合分 `[0.0, 1.0]`
     （锚点覆盖 × 0.35 + 领域词覆盖 × 0.30 + 官方域名占比 × 0.25 + 摘要信息密度 × 0.10，含单条与无实体惩罚）；
   - 当 Tier-1（`parallel`）质量分低于阈值或缺官方细节时，自动升级切换/融合 Tier-2（`anysearch`）、Tier-3（`keenable`）及 Tier-4（`qianfan`）；
4. **零明文泄露**：观测、报错与指标只暴露 `sha256[:8]` 指纹，绝不打印或返回 key 明文。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import time
from typing import Callable

_JUNK_HOSTS = (
    "baike.baidu.com", "wapbaike.baidu.com", "baike.sogou.com",
    "baike.so.com", "mc.163.com", "taptap.cn",
    "instagram.com", "facebook.com", "tiktok.com",
)
_MISMATCH_TITLE_WORDS = ("国际学生", "来华留学", "留学生", "本科生", "本科专业")
_OFFICIAL_HOSTS = (".edu.cn", "chsi.com.cn", ".gov.cn", ".ac.cn")
_ORG_RE = re.compile(r"[\u4e00-\u9fa5]{2,12}(?:大学|学院|研究院|研究所|学校)")
_STOP_WORDS = frozenset({
    "的", "了", "吗", "呢", "怎么", "什么", "如何", "多少", "哪些", "哪个",
    "可以", "请问", "帮", "我", "一下", "关于", "以及", "还有", "是否", "是什么",
})
_DOMAIN_HINTS = (
    "院线", "复试线", "分数线", "国家线", "录取线", "报录比", "复录比",
    "招生简章", "招生章程", "招生目录", "专业目录", "招生人数", "招生计划",
    "考试科目", "学费", "收费", "学制", "年制", "培养方案", "培养计划",
    "拟录取", "最低分", "平均分", "均分", "复试", "录取", "硕士", "研究生",
)


class SearchCallError(RuntimeError):
    """带 HTTP 状态码的检索调用异常，供选钥器执行分级冷却。"""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _key_fp(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8", "ignore")).hexdigest()[:8]


def _is_garbled(text: str) -> bool:
    if not text:
        return False
    if "\ufffd" in text or re.search(r"(锟斤拷|пƼ|â€|ã‚|ãƒ)", text):
        return True
    bad = len(re.findall(r"[\x80-\xff]", text))
    return bad >= 4 and bad / max(1, len(text)) > 0.15


def score_batch_quality(rows: list[dict], query: str) -> float:
    """确定性评估单批搜索结果质量 `[0.0, 1.0]`，识别空命中/垃圾站/目录水页。"""
    if not rows:
        return 0.0
    valid: list[dict] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        url = str(r.get("url") or r.get("href") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        u_low = url.lower()
        if any(h in u_low for h in _JUNK_HOSTS):
            continue
        blob = f"{r.get('title') or ''} {r.get('snippet') or r.get('content') or ''}"
        if not blob.strip() or _is_garbled(blob):
            continue
        valid.append(r)

    if not valid:
        return 0.0

    q = (query or "").strip()
    orgs = _ORG_RE.findall(q)
    years = re.findall(r"(?<!\d)(20[1-3]\d)(?!\d)", q)
    codes = re.findall(r"(?<!\d)(?:0[1-9]|1[0-4])\d{2}[0-9A-Z]{0,2}(?!\d)", q)
    anchors = list(dict.fromkeys(orgs + years + codes))

    # 领域与实质内容关键词
    q_tokens = [
        tok for tok in re.split(r"[\s，,、。？?！!；;：:（）()]+", _ORG_RE.sub(" ", q))
        if len(tok) >= 2 and tok not in _STOP_WORDS and tok not in anchors
    ]
    domain_terms = list(dict.fromkeys(
        [w for w in _DOMAIN_HINTS if w in q] + q_tokens
    ))

    top_valid = valid[:5]
    anchor_hits = 0
    domain_hit_ratios: list[float] = []
    off_hits = 0
    mismatch_hits = 0
    snip_lens: list[int] = []

    for r in top_valid:
        title = str(r.get("title") or "")
        snip = str(r.get("snippet") or r.get("content") or "")
        url = str(r.get("url") or r.get("href") or "")
        full_blob = f"{title} {snip} {url}"
        text_blob = f"{title} {snip}"

        if anchors and any(a in full_blob for a in anchors):
            anchor_hits += 1
        if any(h in url.lower() for h in _OFFICIAL_HOSTS):
            off_hits += 1
        if any(mw in title and mw not in q for mw in _MISMATCH_TITLE_WORDS):
            mismatch_hits += 1
        elif "博士" in title and "博士" not in q and "硕士" not in title:
            mismatch_hits += 1
        if domain_terms:
            matched_d = sum(1 for dt in domain_terms if dt in text_blob)
            domain_hit_ratios.append(matched_d / len(domain_terms))
        else:
            domain_hit_ratios.append(0.5 if len(snip.strip()) >= 15 else 0.2)
        snip_lens.append(len(snip.strip()))

    n_top = len(top_valid)
    anchor_cov = (anchor_hits / n_top) if anchors else 0.7
    official_ratio = off_hits / n_top
    mismatch_penalty = 0.20 * (mismatch_hits / n_top)
    # 前几条命中领域词的最佳与均值结合，避免个别无关伴随条拖死高质量首条
    domain_cov = (
        0.6 * max(domain_hit_ratios) + 0.4 * (sum(domain_hit_ratios) / n_top)
        if domain_hit_ratios else 0.0
    )
    avg_snip = sum(snip_lens) / n_top
    info_density = min(1.0, avg_snip / 80.0)

    # 若存在明确校名/年份主体但结果全未命中主体，判定偏题低质
    if orgs and not any(
        o in f"{r.get('title') or ''} {r.get('snippet') or r.get('content') or ''}"
        for r in top_valid for o in orgs
    ):
        return round(min(0.20, 0.10 * official_ratio + 0.10 * info_density), 4)

    score = (
        0.35 * anchor_cov
        + 0.30 * domain_cov
        + 0.25 * official_ratio
        + 0.10 * info_density
        - mismatch_penalty
    )
    if len(valid) == 1:
        score *= 0.75
    if off_hits == 0 and avg_snip < 35:
        score = min(score, 0.48)
    return round(max(0.0, min(1.0, score)), 4)


class KeyPoolSelector:
    """线程安全的单渠道多 Key 极速选择与质量自适应路由。"""

    def __init__(self, keys: list[str], *, ewma_prior_ms: float = 600.0):
        self._lock = threading.Lock()
        self._keys: list[str] = []
        self._stats: dict[str, dict] = {}
        seen: set[str] = set()
        for raw in keys or []:
            k = str(raw or "").strip()
            if k and k not in seen:
                seen.add(k)
                self._keys.append(k)
                self._stats[k] = {
                    "fp": _key_fp(k),
                    "ewma_ms": float(ewma_prior_ms),
                    "quality_ema": 0.75,
                    "cooldown_until": 0.0,
                    "consec_fail": 0,
                    "in_flight": 0,
                    "use_count": 0,
                    "last_reason": "",
                }

    @property
    def size(self) -> int:
        return len(self._keys)

    def select_candidates(self, now: float | None = None) -> list[str]:
        """按「预期耗时 + 历史低质惩罚 + 拥塞 + 轻微轮转」从快到慢返回可用 Key 列表。"""
        ts = time.monotonic() if now is None else now
        with self._lock:
            ready: list[tuple[float, int, str]] = []
            for idx, k in enumerate(self._keys):
                st = self._stats[k]
                if st["cooldown_until"] > ts:
                    continue
                cost = (
                    (st["ewma_ms"] / 1000.0)
                    + 2.0 * (1.0 - st["quality_ema"])
                    + 0.35 * st["in_flight"]
                    + 0.02 * st["use_count"]
                )
                ready.append((cost, idx, k))
            ready.sort(key=lambda x: (x[0], x[1]))
            return [k for _, _, k in ready]

    def record_success(self, key: str, *, latency_ms: float, quality: float) -> None:
        with self._lock:
            st = self._stats.get(key)
            if not st:
                return
            st["ewma_ms"] = round(0.35 * max(1.0, latency_ms) + 0.65 * st["ewma_ms"], 1)
            st["quality_ema"] = round(0.30 * max(0.0, min(1.0, quality)) + 0.70 * st["quality_ema"], 4)
            st["consec_fail"] = 0
            st["cooldown_until"] = 0.0
            st["use_count"] += 1
            st["last_reason"] = "ok"

    def record_failure(self, key: str, *, status_code: int | None = None, reason: str = "") -> float:
        """按状态码/原因分级冷却并返回冷却秒数。"""
        ts = time.monotonic()
        r_low = (reason or "").lower()
        with self._lock:
            st = self._stats.get(key)
            if not st:
                return 0.0
            st["consec_fail"] += 1
            f_cnt = st["consec_fail"]
            if status_code in (401, 403) or "invalid" in r_low or "216003" in r_low:
                sec = 24 * 3600.0
            elif status_code in (402, 432) or "quota" in r_low or "exhaust" in r_low:
                sec = 6 * 3600.0
            elif status_code == 429 or "rate" in r_low or "30001" in r_low:
                sec = min(900.0, 30.0 * (2 ** min(f_cnt - 1, 4)))
            else:
                sec = min(300.0, 60.0 * f_cnt)
            st["cooldown_until"] = max(st["cooldown_until"], ts + sec)
            st["last_reason"] = reason or f"http_{status_code}"
            return sec

    def snapshot(self) -> list[dict]:
        """返回脱敏后的各 key 运行态快照（不含明文）。"""
        ts = time.monotonic()
        with self._lock:
            return [
                {
                    "fp": st["fp"],
                    "ready": st["cooldown_until"] <= ts,
                    "ewma_ms": st["ewma_ms"],
                    "quality_ema": st["quality_ema"],
                    "consec_fail": st["consec_fail"],
                    "use_count": st["use_count"],
                    "last_reason": st["last_reason"],
                }
                for st in self._stats.values()
            ]

    def execute_with_failover(
        self,
        *,
        query: str,
        max_results: int,
        caller: Callable[[str, str, int], list[dict]],
        quality_fn: Callable[[list[dict], str], float] = score_batch_quality,
        quality_threshold: float = 0.55,
        hedge_ms: int = 1200,
        timeout_s: float = 4.5,
        max_attempts: int = 3,
    ) -> dict:
        """选最快可用 Key 执行检索；超时/慢卡触发对冲，异常瞬切下一把 Key。"""
        cands = self.select_candidates()[:max(1, max_attempts)]
        if not cands:
            return {"rows": [], "quality": 0.0, "key_used": None, "latency_ms": 0.0, "errors": ["all_cooled"]}

        def _invoke(k: str) -> tuple[str, list[dict], float, float, Exception | None]:
            with self._lock:
                if k in self._stats:
                    self._stats[k]["in_flight"] += 1
            t0 = time.perf_counter()
            try:
                rows = caller(k, query, max_results) or []
                lat = round((time.perf_counter() - t0) * 1000.0, 1)
                q_score = float(quality_fn(rows, query)) if rows else 0.0
                self.record_success(k, latency_ms=lat, quality=q_score)
                return k, rows, lat, q_score, None
            except Exception as exc:
                lat = round((time.perf_counter() - t0) * 1000.0, 1)
                sc = getattr(exc, "status_code", None)
                self.record_failure(k, status_code=sc, reason=str(exc)[:80])
                return k, [], lat, 0.0, exc
            finally:
                with self._lock:
                    if k in self._stats and self._stats[k]["in_flight"] > 0:
                        self._stats[k]["in_flight"] -= 1

        best: dict = {"rows": [], "quality": -1.0, "key_used": None, "latency_ms": 0.0, "errors": []}
        hedge_s = max(0.02, hedge_ms / 1000.0) if hedge_ms > 0 else timeout_s

        ex = ThreadPoolExecutor(max_workers=min(3, len(cands)))
        try:
            idx = 0
            pending = {ex.submit(_invoke, cands[0]): cands[0]}
            idx = 1
            deadline = time.monotonic() + max(timeout_s, 1.5)

            while pending and time.monotonic() < deadline:
                wait_s = min(hedge_s if idx < len(cands) else max(0.05, deadline - time.monotonic()),
                             max(0.05, deadline - time.monotonic()))
                done, _ = wait(pending.keys(), timeout=wait_s, return_when=FIRST_COMPLETED)
                if not done and idx < len(cands):
                    # 首 key 超出 hedge_ms 仍未返 → 立即对冲下一把可用 key
                    nxt = cands[idx]
                    idx += 1
                    pending[ex.submit(_invoke, nxt)] = nxt
                    continue
                for fut in done:
                    pending.pop(fut, None)
                    k, rows, lat, q_score, err = fut.result()
                    if err is not None:
                        best["errors"].append(f"{_key_fp(k)}:{type(err).__name__}")
                        if idx < len(cands):
                            nxt = cands[idx]
                            idx += 1
                            pending[ex.submit(_invoke, nxt)] = nxt
                        continue
                    if rows and q_score > best["quality"]:
                        best.update({
                            "rows": rows,
                            "quality": round(q_score, 4),
                            "key_used": k,
                            "latency_ms": lat,
                        })
                    if rows and q_score >= quality_threshold:
                        return best
                    # 质量未达标或空批 → 若池内尚有未尝试 key，继续快速试下一把
                    if idx < len(cands):
                        nxt = cands[idx]
                        idx += 1
                        pending[ex.submit(_invoke, nxt)] = nxt
            return best if best["rows"] else {**best, "quality": 0.0}
        finally:
            ex.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------- 渠道 HTTP 客户端（仅非 Tavily / 非豆包）

def _http_json(method: str, url: str, headers: dict, body: dict | None = None, timeout_s: float = 4.5) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        msg = ""
        try:
            msg = e.read().decode("utf-8", "replace")[:180]
        except Exception:
            pass
        raise SearchCallError(f"http_{e.code}:{msg}", status_code=e.code) from e
    except Exception as e:
        raise SearchCallError(f"net_{type(e).__name__}:{e}", status_code=None) from e


def _preferred_provider_rows(method: str, url: str, headers: dict,
                             body: dict | None = None) -> list[dict]:
    try:
        response = _http_json(method, url, headers, body)
    except SearchCallError as exc:
        # Provider bodies can echo request data. Keep only the status for key cooldown.
        raise SearchCallError("preferred_search_request_failed", exc.status_code) from None
    if not isinstance(response, dict) or not isinstance(response.get("results"), list):
        raise SearchCallError("preferred_search_invalid_response")
    return response["results"]


def _call_keenable(key: str, query: str, count: int) -> list[dict]:
    return _preferred_provider_rows(
        "POST", "https://api.keenable.ai/v1/search",
        {"X-API-Key": key, "Content-Type": "application/json", "X-Keenable-Title": "kaoyan-agent"},
        {"query": query, "max_results": count},
    )


def _call_tinyfish(key: str, query: str, count: int) -> list[dict]:
    params = urllib.parse.urlencode({"query": query, "domain_type": "web"})
    return _preferred_provider_rows(
        "GET", f"https://api.search.tinyfish.ai/?{params}", {"X-API-Key": key},
    )[:count]


def preferred_web_providers():
    """Project-scoped credentials explicitly enable this text-search route."""
    providers = []
    for name, caller in (("parallel", _call_parallel), ("keenable", _call_keenable),
                         ("tinyfish", _call_tinyfish)):
        prefix = f"KAUYAN_{name.upper()}_KEY"
        if (os.environ.get(prefix + "S") or "").strip() or (os.environ.get(prefix) or "").strip():
            pool = _get_pool(name)
            if pool is not None:
                providers.append((name, caller, pool))
    return providers


def _call_anysearch(key: str, query: str, max_results: int, timeout_s: float = 4.0) -> list[dict]:
    base = (os.environ.get("ANYSEARCH_API_BASE_URL") or "https://api.anysearch.com").rstrip("/")
    d = _http_json(
        "POST",
        f"{base}/v1/search",
        {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "kaoyan-agent/l3pool",
        },
        {
            "query": query,
            "max_results": max(1, min(int(max_results), 10)),
            "zone": "cn",
            "language": "zh-CN",
        },
        timeout_s=timeout_s,
    )
    if d.get("code") not in (0, None):
        raise SearchCallError(f"anysearch_code_{d.get('code')}", status_code=400)
    rows = (d.get("data") or {}).get("results") or []
    return [
        {
            "title": str(r.get("title") or "")[:100],
            "url": str(r.get("url") or ""),
            "snippet": str(r.get("snippet") or r.get("content") or "")[:500],
        }
        for r in rows if isinstance(r, dict)
    ]


def _call_exa(key: str, query: str, max_results: int, timeout_s: float = 4.5) -> list[dict]:
    """黑名单渠道：exa 永不接入（保留符号仅为兼容旧测试 monkeypatch，调用即拒绝）。"""
    raise SearchCallError("exa_disabled_by_policy", status_code=403)


def _call_qianfan(key: str, query: str, max_results: int, timeout_s: float = 5.0) -> list[dict]:
    base = (os.environ.get("QIANFAN_API_BASE_URL") or "https://qianfan.baidubce.com").rstrip("/")
    tok = key[7:].strip() if key.lower().startswith("bearer ") else key
    d = _http_json(
        "POST",
        f"{base}/v2/ai_search/web_search",
        {
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "User-Agent": "kaoyan-agent/l3pool",
        },
        {
            "messages": [{"role": "user", "content": (query or "")[:72]}],
            "search_source": "baidu_search_v2",
            "edition": "standard",
            "resource_type_filter": [{"type": "web", "top_k": max(1, min(int(max_results), 20))}],
        },
        timeout_s=timeout_s,
    )
    if d.get("code") in ("216003", 216003):
        raise SearchCallError("qianfan_216003", status_code=401)
    refs = d.get("references") or []
    return [
        {
            "title": str(r.get("title") or "")[:100],
            "url": str(r.get("url") or ""),
            "snippet": str(r.get("content") or r.get("snippet") or "")[:500],
        }
        for r in refs if isinstance(r, dict)
    ]


def _call_parallel(key: str, query: str, max_results: int, timeout_s: float = 3.2) -> list[dict]:
    base = (os.environ.get("PARALLEL_API_BASE_URL") or "https://api.parallel.ai").rstrip("/")
    d = _http_json(
        "POST",
        f"{base}/v1/search",
        {
            "x-api-key": key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "kaoyan-agent/concurrent-pool",
        },
        {
            "objective": query,
            "search_queries": [query],
            "mode": "fast",
            "advanced_settings": {
                "max_results": max(1, min(int(max_results), 20)),
                "excerpt_settings": {"max_chars_per_result": 4000},
            },
        },
        timeout_s=timeout_s,
    )
    rows = d.get("results") or []
    out: list[dict] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        excerpts = r.get("excerpts") or []
        snip = "\n".join(x for x in excerpts if isinstance(x, str)) if isinstance(excerpts, list) else ""
        if not snip:
            snip = str(r.get("snippet") or r.get("content") or "")
        out.append({
            "title": str(r.get("title") or "")[:100],
            "url": str(r.get("url") or ""),
            "snippet": snip[:1200],
        })
    return out


def _call_tavily_official(key: str, query: str, max_results: int, timeout_s: float = 3.2) -> list[dict]:
    base = (os.environ.get("TAVILY_API_BASE_URL") or "https://api.tavily.com").rstrip("/")
    scoped_q = query if "site:" in (query or "").lower() else f"{query} (site:edu.cn OR site:chsi.com.cn)"
    try:
        d = _http_json(
            "POST",
            f"{base}/search",
            {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": "kaoyan-agent/concurrent-pool",
            },
            {
                "query": scoped_q,
                "max_results": max(1, min(int(max_results), 10)),
                "search_depth": "basic",
            },
            timeout_s=timeout_s,
        )
    except SearchCallError as exc:
        if exc.status_code == 432:
            raise SearchCallError("tavily_quota_432", status_code=429) from None
        raise
    rows = d.get("results") or []
    return [
        {
            "title": str(r.get("title") or "")[:100],
            "url": str(r.get("url") or ""),
            "snippet": str(r.get("content") or r.get("snippet") or "")[:1200],
        }
        for r in rows if isinstance(r, dict)
    ]


# ---------------------------------------------------------------- 进程内池实例缓存（按 key 指纹自动刷新）

_POOL_LOCK = threading.Lock()
_POOLS: dict[str, tuple[tuple[str, ...], KeyPoolSelector]] = {}


def _env_keys(channel: str) -> list[str]:
    """从 env 解析可用 key；严格排除黑名单 doubao / exa / zhihu。"""
    ch = channel.upper()
    if ch in ("DOUBAO", "EXA", "ZHIHU"):
        return []
    keys: list[str] = []
    multi = (
        os.environ.get(f"KAUYAN_{ch}_KEYS")
        or os.environ.get(f"{ch}_API_KEYS")
        or ""
    ).strip()
    if multi:
        keys.extend(k.strip() for k in re.split(r"[,;\s]+", multi) if k.strip())
    single = (os.environ.get(f"KAUYAN_{ch}_KEY") or os.environ.get(f"{ch}_API_KEY") or "").strip()
    if single:
        keys.append(single)
    for idx in range(2, 7):
        v = (os.environ.get(f"{ch}_API_KEY{idx}") or os.environ.get(f"{ch}_API_KEY_{idx}") or "").strip()
        if v:
            keys.append(v)
    return list(dict.fromkeys(keys))


def _get_pool(channel: str) -> KeyPoolSelector | None:
    keys = _env_keys(channel)
    if not keys:
        return None
    fp_sig = tuple(_key_fp(k) for k in keys)
    with _POOL_LOCK:
        hit = _POOLS.get(channel)
        if hit and hit[0] == fp_sig:
            return hit[1]
        sel = KeyPoolSelector(keys)
        _POOLS[channel] = (fp_sig, sel)
        return sel


def pool_enabled(channel: str | None = None) -> bool:
    """显式门控，避免开发机 HKCU 环境变量在默认离线测试中被意外消耗。"""
    global_on = (os.environ.get("KAUYAN_ENABLE_SEARCH_POOL") or "").strip().lower() in ("1", "true", "yes", "on")
    if channel:
        ch_on = (os.environ.get(f"KAUYAN_ENABLE_{channel.upper()}") or "").strip().lower() in ("1", "true", "yes", "on")
        return global_on or ch_on
    return global_on or any(
        (os.environ.get(f"KAUYAN_ENABLE_{ch}") or "").strip().lower() in ("1", "true", "yes", "on")
        for ch in ("PARALLEL", "ANYSEARCH", "KEENABLE", "QIANFAN")
    )


def pool_search_cascade(
    query: str,
    max_results: int,
    *,
    clean_rank_fn: Callable[[list[dict], str, int], list[dict]],
) -> dict | None:
    """质量门控 L3 多渠道级联：Parallel(高质精搜) → AnySearch(快/高配) → Keenable → Qianfan。

    严格不含 Tavily、Doubao、Exa、Zhihu。返回 `{results, channel, quality_score, latency_ms, switched_reason}`，
    全部未配置或全灭返回 `None` 交后续兜底。
    """
    tiers: list[tuple[str, Callable[[str, str, int], list[dict]], float, int]] = [
        ("parallel", _call_parallel, 4.0, 1200),
        ("anysearch", _call_anysearch, 4.0, 1200),
        ("keenable", _call_keenable, 4.0, 0),
        ("qianfan", _call_qianfan, 5.0, 0),
    ]
    best_clean: list[dict] = []
    best_quality = 0.0
    best_channel = ""
    best_lat = 0.0
    switch_reasons: list[str] = []
    threshold = float(os.environ.get("KAUYAN_SEARCH_QUALITY_MIN", "0.55"))

    for ch_name, fn, t_s, h_ms in tiers:
        if not pool_enabled(ch_name):
            continue
        sel = _get_pool(ch_name)
        if sel is None or sel.size == 0:
            continue
        res = sel.execute_with_failover(
            query=query,
            max_results=max_results,
            caller=fn,
            quality_threshold=threshold,
            hedge_ms=h_ms,
            timeout_s=t_s,
            max_attempts=2,
        )
        raw_rows = res.get("rows") or []
        raw_rows = [
            r for r in raw_rows
            if not any(h in str(r.get("url") or "").lower() for h in _JUNK_HOSTS)
        ]
        cleaned = clean_rank_fn(raw_rows, query, max_results) if raw_rows else []
        q_score = score_batch_quality(cleaned, query) if cleaned else 0.0
        if res.get("errors"):
            switch_reasons.extend(f"{ch_name}:{e}" for e in res["errors"][:2])

        if cleaned:
            top2_has_off = any(
                any(h in str(r.get("url") or "").lower() for h in _OFFICIAL_HOSTS)
                for r in cleaned[:2]
            )
            top1_mismatch = any(
                mw in str(cleaned[0].get("title") or "") and mw not in query
                for mw in _MISMATCH_TITLE_WORDS
            )
            # 融合保留（高分优先 + 补充另一渠道不重复官方/高相关条）
            if not best_clean or q_score > best_quality:
                merged = cleaned + [r for r in best_clean if r.get("url") not in {x.get("url") for x in cleaned}]
                best_clean = merged[:max_results]
                best_channel = f"{ch_name}+{best_channel}" if (best_channel and q_score - best_quality < 0.25) else ch_name
                best_quality = max(q_score, best_quality)
                best_lat = float(res.get("latency_ms") or best_lat)

            if q_score >= threshold and len(cleaned) >= 2 and top2_has_off and not top1_mismatch:
                return {
                    "results": best_clean,
                    "channel": best_channel,
                    "quality_score": round(best_quality, 4),
                    "latency_ms": best_lat,
                    "switched_reason": "; ".join(switch_reasons) if switch_reasons else None,
                }
            switch_reasons.append(f"{ch_name}_low_quality:{q_score:.2f}")
        else:
            switch_reasons.append(f"{ch_name}_empty")

    if best_clean:
        return {
            "results": best_clean,
            "channel": best_channel,
            "quality_score": round(best_quality, 4),
            "latency_ms": best_lat,
            "switched_reason": "; ".join(switch_reasons) if switch_reasons else None,
        }
    return None


def concurrent_search_enabled() -> bool:
    return (os.environ.get("KAUYAN_CONCURRENT_SEARCH") or "").strip().lower() in (
        "1", "true", "yes", "on"
    )


def _tavily_combo_keys() -> list[str]:
    """仅由 concurrent_combo_search 显式启用 Tavily 时调用；pool_search_cascade 绝不读。"""
    if (os.environ.get("KAUYAN_ENABLE_TAVILY") or "").strip().lower() not in (
        "1", "true", "yes", "on"
    ):
        return []
    return _env_keys("tavily")


def _fuse_concurrent_rrf(
    channel_rows: list[tuple[str, float, list[dict]]],
    *,
    k: int = 60,
) -> list[dict]:
    """官方域名加权 RRF 融合去重，优先保留无乱码且摘要更丰富的条目。"""
    scores: dict[str, float] = {}
    best_row: dict[str, dict] = {}
    sources: dict[str, list[str]] = {}
    for ch_name, weight, rows in channel_rows:
        for rank, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or row.get("href") or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            u_low = url.lower()
            if any(h in u_low for h in _JUNK_HOSTS) or "zhihu.com" in u_low:
                continue
            title = str(row.get("title") or "")[:100]
            snippet = str(row.get("snippet") or row.get("content") or "")[:1200]
            if _is_garbled(title) and _is_garbled(snippet):
                continue
            if not (title or snippet):
                continue
            norm = url.split("#", 1)[0].rstrip("/")
            is_off = any(h in u_low for h in _OFFICIAL_HOSTS)
            off_boost = 1.45 if ".edu.cn" in u_low else (1.30 if is_off else 1.0)
            scores[norm] = scores.get(norm, 0.0) + (weight * off_boost) / (k + rank)
            if ch_name not in sources.setdefault(norm, []):
                sources[norm].append(ch_name)
            prev = best_row.get(norm)
            cand = {"title": title, "url": url, "snippet": snippet}
            if prev is None:
                best_row[norm] = cand
            else:
                prev_bad = _is_garbled(prev["title"])
                cand_bad = _is_garbled(title)
                if (prev_bad and not cand_bad) or (not cand_bad and len(snippet) > len(prev["snippet"])):
                    best_row[norm] = cand
    ordered = sorted(scores.keys(), key=lambda u: scores[u], reverse=True)
    return [best_row[u] for u in ordered]


def concurrent_combo_search(
    query: str,
    max_results: int,
    *,
    clean_rank_fn: Callable[[list[dict], str, int], list[dict]],
    deadline_s: float | None = None,
) -> dict | None:
    """并发主力组合检索（parallel + 限域 tavily + anysearch + keenable；禁用 doubao/exa/zhihu）。

    - 按官方域名加权 RRF 融合去重；
    - 达标早停（≥2 路完成、Top-2 含官方源且质量分 ≥ 阈值）或到 `deadline_s`（默认 3.2s）截断慢尾。
    """
    specs: list[tuple[str, Callable[[str, str, int], list[dict]], float, KeyPoolSelector]] = []
    for ch_name, fn, weight in (
        ("parallel", _call_parallel, 1.35),
        ("anysearch", _call_anysearch, 1.15),
        ("keenable", _call_keenable, 1.00),
    ):
        sel = _get_pool(ch_name)
        if sel is not None and sel.size > 0:
            specs.append((ch_name, fn, weight, sel))

    t_keys = _tavily_combo_keys()
    if t_keys:
        fp_sig = tuple(_key_fp(k) for k in t_keys)
        with _POOL_LOCK:
            hit = _POOLS.get("tavily_official")
            if hit and hit[0] == fp_sig:
                t_sel = hit[1]
            else:
                t_sel = KeyPoolSelector(t_keys)
                _POOLS["tavily_official"] = (fp_sig, t_sel)
        specs.append(("tavily", _call_tavily_official, 1.20, t_sel))

    if not specs:
        return None

    if deadline_s is None:
        try:
            deadline_s = float(os.environ.get("KAUYAN_CONCURRENT_DEADLINE_S") or "3.2")
        except ValueError:
            deadline_s = 3.2
    deadline_s = max(0.5, min(float(deadline_s), 15.0))
    early_min = float(os.environ.get("KAUYAN_CONCURRENT_EARLY_SCORE") or "0.85")
    q_min = float(os.environ.get("KAUYAN_SEARCH_QUALITY_MIN") or "0.55")

    t0 = time.monotonic()
    deadline = t0 + deadline_s

    def _run_channel(ch_name: str, fn: Callable, sel: KeyPoolSelector) -> list[dict]:
        rem = max(0.6, deadline - time.monotonic())
        res = sel.execute_with_failover(
            query=query,
            max_results=max_results,
            caller=fn,
            quality_threshold=q_min,
            hedge_ms=0,
            timeout_s=min(rem + 0.3, 4.0),
            max_attempts=1,
        )
        return res.get("rows") or []

    completed: list[tuple[str, float, list[dict]]] = []
    contributing: list[str] = []
    early_stopped = False
    best_clean: list[dict] = []
    best_score = 0.0

    pool = ThreadPoolExecutor(max_workers=len(specs))
    try:
        fut_map = {
            pool.submit(_run_channel, ch_name, fn, sel): (ch_name, weight)
            for ch_name, fn, weight, sel in specs
        }
        pending = set(fut_map.keys())
        while pending:
            rem = deadline - time.monotonic()
            if rem <= 0:
                early_stopped = True
                break
            done, pending = wait(pending, timeout=rem, return_when=FIRST_COMPLETED)
            if not done:
                early_stopped = True
                break
            for fut in done:
                ch_name, weight = fut_map[fut]
                try:
                    rows = fut.result() or []
                except Exception:
                    rows = []
                if rows:
                    completed.append((ch_name, weight, rows))
                    if ch_name not in contributing:
                        contributing.append(ch_name)
            if completed:
                merged = _fuse_concurrent_rrf(completed)
                best_clean = clean_rank_fn(merged, query, max_results) if merged else []
                best_score = score_batch_quality(best_clean, query) if best_clean else 0.0
                top2_off = any(
                    any(h in str(r.get("url") or "").lower() for h in _OFFICIAL_HOSTS)
                    for r in best_clean[:2]
                )
                if len(completed) >= 2 and len(best_clean) >= 2 and top2_off and best_score >= early_min:
                    if pending:
                        early_stopped = True
                    break
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if not best_clean:
        return None

    return {
        "results": best_clean[:max_results],
        "channel": "+".join(contributing) if contributing else "concurrent",
        "quality_score": round(best_score, 4),
        "latency_ms": round((time.monotonic() - t0) * 1000, 1),
        "early_stopped": early_stopped,
    }
