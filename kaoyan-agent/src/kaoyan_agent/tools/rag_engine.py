# -*- coding: utf-8 -*-
"""本地混合检索引擎与单进程 Sidecar 服务（PLAN-KAOYAN-RAG-ENGINE-20261127-01）。

设计要点（严格控制 2 GB 内存上限，适配生产 `uvicorn --workers 2` `spawn` 架构）：
1. 词法路（BM25 + LIKE）：复用 `jieba` 分词 + `data/synonyms.json` 同义词展开，
   对 ≥3 字词走 FTS5 trigram `bm25()`，对 2 字词走 `chunks_map` 加速 LIKE 兜底；
2. 语义路（FastEmbed INT8 ONNX + SQLite 向量表 / sqlite-vec）：
   - 默认模型 `BAAI/bge-small-zh-v1.5`（512 维，ONNX 权重 ~90 MB）；
   - 先按 `school`（可选 `year`）在索引上缩窄到单校 50–300 个 chunk，再做余弦相似度
     计算（<0.5 ms，零全库扫描，OS mmap 页缓存跨进程共享）；
3. RRF 融合 + 元数据精排：年份精确匹配加权、错年降权、doc_type 与意图对齐加权；
4. 单进程 Sidecar：暴露 FastAPI `/healthz` 与 `/search`，让多 worker API 共享
   **1 份** ONNX 模型内存；不可达/超时自动退回纯词法 FTS5，主链路零阻塞。
"""
from __future__ import annotations

from collections import OrderedDict
import copy
import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

try:
    import numpy as np  # 可选：仅向量索引/检索路径需要，CI 最小 [dev] 环境不强制安装
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

from .db import _close_ro, _connect_ro
from .fts import _like_escape, _tokenizer
from .web import _key_terms
from ..query_parse import synonym_expand

_log = logging.getLogger("kaoyan.rag")

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_V5_FTS_DB = _PROJECT_ROOT / "data" / "official_docs_v5.fts.db"


def resolve_official_fts_db(explicit: Path | None = None) -> Path:
    """动态探测官方 FTS 索引：显式 > KAUYAN_OFFICIAL_FTS > v7 → v6 → v5 → legacy。"""
    if explicit is not None:
        return Path(explicit)
    env_p = (os.environ.get("KAUYAN_OFFICIAL_FTS") or "").strip()
    if env_p:
        return Path(env_p)
    data_dir = _PROJECT_ROOT / "data"
    def _ver_key(p: Path) -> tuple[int, int]:
        m = re.search(r"_v(\d+)(?:_(\d+))?\.fts\.db$", p.name)
        return (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)
    cands = sorted(data_dir.glob("official_docs_v*.fts.db"), key=_ver_key, reverse=True)
    if cands:
        return cands[0]
    return data_dir / "official_docs.fts.db"


_DEFAULT_FTS_DB = resolve_official_fts_db()
_DEFAULT_MODEL_DIR = Path(
    os.environ.get("KAUYAN_RAG_MODEL_DIR")
    or (_PROJECT_ROOT / "data" / "models" / "bge-small-zh-v1.5"))
_DEFAULT_CACHE_DIR = Path(
    os.environ.get("KAUYAN_RAG_CACHE_DIR")
    or (_PROJECT_ROOT / "data" / ".fastembed_cache"))
_MODEL_NAME = os.environ.get("KAUYAN_RAG_MODEL", "BAAI/bge-small-zh-v1.5")

_EMB_LOCK = threading.Lock()
_EMB_SINGLETON: dict[str, Any] = {"inst": None, "failed": False, "err": None}

_RERANK_LOCK = threading.Lock()
_RERANK_SINGLETON: dict[str, Any] = {"inst": None, "failed": False, "err": None}
_RERANK_CB_LOCK = threading.Lock()
_RERANK_CB: dict[str, Any] = {"fails": [], "open_until": 0.0}


def rerank_enabled() -> bool:
    return os.environ.get("KY_RERANK", "0").strip().lower() in ("1", "true", "yes", "on")


def rerank_mode() -> str:
    if not rerank_enabled():
        return "none"
    m = (os.environ.get("KAUYAN_RERANK_MODE") or "").strip().lower()
    if m in ("none", "external", "local_onnx"):
        return m
    return "external" if (os.environ.get("KAUYAN_RERANK_URL") or "").strip() else "none"


def parent_expand_enabled() -> bool:
    return os.environ.get("KY_PARENT_EXPAND", "0").strip().lower() in ("1", "true", "yes", "on")


def rerank_stage1_k(use_rerank: bool | None = None) -> int:
    active = rerank_enabled() if use_rerank is None else bool(use_rerank)
    default_k = "48" if active else "24"
    try:
        return max(12, min(100, int(os.environ.get("KY_RERANK_STAGE1_K") or default_k)))
    except ValueError:
        return 48 if active else 24


def rerank_top_n() -> int:
    try:
        return max(4, min(32, int(os.environ.get("KY_RERANK_TOP_N") or "24")))
    except ValueError:
        return 24

_YEAR_RE = re.compile(r"(?<!\d)(201[89]|202[0-9]|203[0-5])(?!\d)")
_SCHOOL_STRIP = re.compile(r"(大学|学院|研究院|研究所)$")
_STOP = {"多少", "请问", "一下", "看看", "历年", "走势", "情况", "如何", "怎么样",
         "对比", "区别", "介绍", "还能", "可以", "应该", "哪些", "什么", "今年", "明年"}


def _rag_threads() -> int:
    try:
        return max(1, min(8, int(os.environ.get("KAUYAN_RAG_THREADS", "2") or 2)))
    except ValueError:
        return 2


def _ort_fastembed_kwargs(cls: Any) -> dict[str, Any]:
    """为 FastEmbed ONNX 会话附加低内存选项（禁止 CPU Arena 无上限棘轮增长，单 inter-op 线程）。"""
    import inspect

    extra: dict[str, Any] = {}
    try:
        sig = inspect.signature(cls.__init__)
        params = sig.parameters
        if "providers" in params:
            extra["providers"] = [("CPUExecutionProvider", {"arena_extend_strategy": "kSameAsRequested"})]
        if "extra_session_options" in params:
            extra["extra_session_options"] = {
                "enable_cpu_mem_arena": False,
                "enable_mem_pattern": False,
                "inter_op_num_threads": 1,
            }
    except Exception:
        pass
    return extra


def _sigmoid(x: float) -> float:
    """数值稳定 sigmoid，将 Cross-Encoder 原始 logits 校准到 (0, 1) 概率空间。"""
    import math

    if x >= 0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def get_embedder(model_dir: Path | None = None):
    """懒加载 FastEmbed ONNX 模型（进程内单实例，本地目录优先、零外网依赖）。"""
    if np is None:
        return None
    use_default = model_dir is None
    with _EMB_LOCK:
        if use_default:
            if _EMB_SINGLETON["inst"] is not None:
                return _EMB_SINGLETON["inst"]
            if _EMB_SINGLETON["failed"]:
                return None
        try:
            from fastembed import TextEmbedding

            mdir = Path(model_dir) if model_dir else _DEFAULT_MODEL_DIR
            threads = _rag_threads()
            ort_kw = _ort_fastembed_kwargs(TextEmbedding)
            base_kw: dict[str, Any] = {"model_name": _MODEL_NAME, "threads": threads}
            if (mdir / "model_optimized.onnx").exists() and (mdir / "tokenizer.json").exists():
                base_kw.update(specific_model_path=str(mdir), local_files_only=True)
            else:
                base_kw.update(
                    cache_dir=str(_DEFAULT_CACHE_DIR),
                    local_files_only=os.environ.get("KAUYAN_RAG_OFFLINE", "1") == "1",
                )
            try:
                inst = TextEmbedding(**base_kw, **ort_kw)
            except TypeError:
                inst = TextEmbedding(**base_kw)
            if use_default:
                _EMB_SINGLETON["inst"] = inst
            return inst
        except Exception as e:
            _log.warning("FastEmbed 加载失败（降级为纯词法检索）：%r", e)
            if use_default:
                _EMB_SINGLETON["failed"] = True
                _EMB_SINGLETON["err"] = repr(e)
            return None


def _reset_embedder_for_test() -> None:
    with _EMB_LOCK:
        _EMB_SINGLETON.update(inst=None, failed=False, err=None)


_QEMB_LOCK = threading.Lock()
_QEMB_CACHE: OrderedDict[tuple[str, str], Any] = OrderedDict()
_QEMB_MAX = 1024
_QEMB_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def get_qemb_cache_stats() -> dict[str, int]:
    with _QEMB_LOCK:
        return {"size": len(_QEMB_CACHE), **_QEMB_STATS}


def clear_qemb_cache() -> None:
    with _QEMB_LOCK:
        _QEMB_CACHE.clear()
        _QEMB_STATS["hits"] = 0
        _QEMB_STATS["misses"] = 0


def embed_texts(texts: list[str], model_dir: Path | None = None) -> np.ndarray | None:
    """批量生成 L2 归一化 float32 向量矩阵 (N, D)，带 1024 条 Query Embedding LRU 缓存（~2MB）。"""
    if np is None or not texts:
        return None
    emb = get_embedder(model_dir=model_dir)
    if emb is None:
        return None
    mtag = str(model_dir or _MODEL_NAME)
    use_cache = len(texts) <= 8
    results: list[Any] = [None] * len(texts)
    miss_idx: list[int] = []
    miss_txt: list[str] = []
    if use_cache:
        with _QEMB_LOCK:
            for i, t in enumerate(texts):
                key = (mtag, " ".join(str(t or "").strip().split()))
                hit = _QEMB_CACHE.get(key)
                if hit is not None:
                    _QEMB_CACHE.move_to_end(key)
                    _QEMB_STATS["hits"] += 1
                    results[i] = hit
                else:
                    _QEMB_STATS["misses"] += 1
                    miss_idx.append(i)
                    miss_txt.append(t)
    else:
        miss_idx = list(range(len(texts)))
        miss_txt = list(texts)
    if miss_txt:
        vecs = list(emb.embed(miss_txt, batch_size=64))
        arr = np.asarray(vecs, dtype=np.float32)
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        arr = arr / norms
        if use_cache:
            with _QEMB_LOCK:
                for orig_i, row_v in zip(miss_idx, arr):
                    results[orig_i] = row_v
                    key = (mtag, " ".join(str(texts[orig_i] or "").strip().split()))
                    _QEMB_CACHE[key] = row_v
                    _QEMB_CACHE.move_to_end(key)
                    while len(_QEMB_CACHE) > _QEMB_MAX:
                        _QEMB_CACHE.popitem(last=False)
        else:
            return arr
    return np.vstack(results).astype(np.float32, copy=False)


def build_vec_index(db_path: Path | None = None,
                    model_dir: Path | None = None,
                    batch_size: int = 16) -> dict:
    """为 official_docs.fts.db 离线构建/重建向量表 `chunk_vecs`（float32 BLOB）。"""
    db = Path(db_path) if db_path else _DEFAULT_FTS_DB
    if not db.exists():
        raise FileNotFoundError(f"official index missing: {db}")
    emb = get_embedder(model_dir=model_dir)
    if emb is None:
        raise RuntimeError(f"embedder unavailable: {_EMB_SINGLETON.get('err')}")

    t0 = time.perf_counter()
    con = sqlite3.connect(db.as_posix())
    try:
        con.executescript(
            "DROP TABLE IF EXISTS chunk_vecs;"
            "CREATE TABLE chunk_vecs("
            " rid INTEGER PRIMARY KEY,"
            " school TEXT,"
            " year INTEGER,"
            " doc_type TEXT,"
            " vec BLOB NOT NULL);"
            "CREATE INDEX idx_chunk_vecs_school ON chunk_vecs(school, year);"
        )
        has_meta_cols = False
        try:
            con.execute("SELECT year, doc_type FROM chunks LIMIT 1")
            has_meta_cols = True
        except sqlite3.OperationalError:
            has_meta_cols = False

        sel = ("SELECT rowid, text, school, year, doc_type FROM chunks"
               if has_meta_cols
               else "SELECT rowid, text, school, NULL, 'general' FROM chunks")
        cur = con.execute(sel)
        total = 0
        dim = 0
        while True:
            rows = cur.fetchmany(batch_size)
            if not rows:
                break
            texts = [str(r[1] or "")[:750] for r in rows]
            arr = np.asarray(list(emb.embed(texts, batch_size=batch_size)),
                             dtype=np.float32)
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            arr = arr / norms
            if not dim and arr.ndim == 2:
                dim = int(arr.shape[1])
            payload = [
                (int(r[0]), r[2], r[3], r[4], arr[i].tobytes())
                for i, r in enumerate(rows)
            ]
            con.executemany(
                "INSERT INTO chunk_vecs(rid, school, year, doc_type, vec)"
                " VALUES(?,?,?,?,?)",
                payload,
            )
            total += len(rows)
        con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT OR REPLACE INTO meta VALUES('vec_model', ?)", (_MODEL_NAME,))
        con.execute("INSERT OR REPLACE INTO meta VALUES('vec_dim', ?)", (str(dim),))
        con.execute("INSERT OR REPLACE INTO meta VALUES('vec_count', ?)", (str(total),))
        con.commit()
    finally:
        con.close()
    return {
        "db": str(db),
        "model": _MODEL_NAME,
        "dim": dim,
        "vec_count": total,
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "db_bytes": db.stat().st_size,
    }


_DOC_INTENT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("score_line", ("复试线", "分数线", "院线", "基本线", "多少分")),
    ("admitted_list", ("拟录取", "录取名单", "公示")),
    ("retest_rule", ("复试细则", "复试办法", "复试方案", "机试", "加试", "复试占比",
                     "面试怎么", "考核淘汰", "淘汰比例", "淘汰严", "差额比例", "差额复试",
                     "复试考核", "复试权重", "总成绩占比", "复试成绩")),
    ("tuition_cost", ("学费", "收费标准", "年度收费", "培养费", "培养费用", "住宿费",
                      "一年开销", "读下来", "多少钱一年", "缴费标准")),
    ("adjust", ("调剂", "缺额")),
    ("admission_guide", ("简章", "招生目录", "专业目录", "考试科目", "参考书", "大纲")),
)


def _detect_query_intents(query: str) -> tuple[int | None, list[str]]:
    """识别查询年份与全部命中文档类型意图列表（修复 F-04 缺失 tuition_cost 与多意图）。"""
    q = query or ""
    ys = sorted({int(y) for y in _YEAR_RE.findall(q)})
    is_range = bool(
        re.search(r"20\d{2}\s*(?:到|至|[-–~—])\s*20\d{2}", q)
        or (len(ys) >= 2 and any(k in q for k in ("对比", "比较", "走势", "趋势", "历年", "变化")))
    )
    year = None if is_range else (max(ys) if ys else None)
    dtypes: list[str] = []
    for dt, kws in _DOC_INTENT_RULES:
        if any(k in q for k in kws):
            dtypes.append(dt)
    return year, dtypes


def _detect_query_intent(query: str) -> tuple[int | None, str | None]:
    year, dtypes = _detect_query_intents(query)
    return year, (dtypes[0] if dtypes else None)


def _query_terms(school: str, query: str) -> tuple[list[str], list[str]]:
    """拆分为 (strong>=3字词用于FTS5 trigram MATCH, weak>=2字词用于LIKE兜底)。"""
    q = query or ""
    cut = _tokenizer()
    raw_toks = cut(q) if cut else re.findall(r"[\u4e00-\u9fa5A-Za-z0-9]{2,}", q)
    # 合并关键术语与同义词
    merged: list[str] = list(raw_toks)
    for kt in _key_terms(q):
        if kt not in merged:
            merged.append(kt)
    for syn in synonym_expand(raw_toks):
        if syn not in merged:
            merged.append(syn)

    school_short = _SCHOOL_STRIP.sub("", school or "")
    strong: list[str] = []
    weak: list[str] = []
    for raw in merged:
        t = str(raw).strip()
        if not t or t in _STOP:
            continue
        if t == school or (school_short and t == school_short):
            continue
        if len(t) >= 3:
            if t not in strong:
                strong.append(t)
        elif len(t) == 2:
            if t not in weak:
                weak.append(t)
    # 若无 3 字词但有 2 字核心词，仅用 LIKE；若啥都没有退回 _key_terms
    return strong[:8], weak[:8]


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE name=? LIMIT 1", (name,)).fetchone()
    return row is not None


def _table_columns(con: sqlite3.Connection, name: str) -> set[str]:
    if not _table_exists(con, name):
        return set()
    try:
        return {str(r[1]) for r in con.execute(f"PRAGMA table_info({name})").fetchall()}
    except sqlite3.Error:
        return set()


def _tier_filters(school: str, year: int | None, doc_type: str | None,
                  has_meta: bool) -> list[tuple[str, list[Any]]]:
    """有校名时死守 `school = ?` 绝不跨校；无校名全局 Lexical-First 时仅按元数据分级过滤。"""
    tiers: list[tuple[str, list[Any]]] = []
    if not (school or "").strip():
        if has_meta and year is not None and doc_type:
            tiers.append(("year = ? AND doc_type = ?", [int(year), doc_type]))
        if has_meta and year is not None:
            tiers.append(("year = ?", [int(year)]))
        elif has_meta and doc_type:
            tiers.append(("doc_type = ?", [doc_type]))
        tiers.append(("1 = 1", []))
        return tiers
    if has_meta and year is not None and doc_type:
        if doc_type in ("score_line", "retest_rule", "adjust", "tuition_cost", "admission_guide"):
            # 高校 PDF 常把调剂/学费/复试线合并在复试细则或招生简章中，首层放宽至同族文档防止误滤
            tiers.append(("school = ? AND year = ? AND doc_type IN ('score_line', 'retest_rule', 'admission_guide', 'adjust', 'tuition_cost')", [school, int(year)]))
        else:
            tiers.append(("school = ? AND year = ? AND doc_type = ?", [school, int(year), doc_type]))
    if has_meta and year is not None:
        tiers.append(("school = ? AND year = ?", [school, int(year)]))
    elif has_meta and doc_type:
        if doc_type in ("score_line", "retest_rule", "adjust", "tuition_cost", "admission_guide"):
            tiers.append(("school = ? AND doc_type IN ('score_line', 'retest_rule', 'admission_guide', 'adjust', 'tuition_cost')", [school]))
        else:
            tiers.append(("school = ? AND doc_type = ?", [school, doc_type]))
    tiers.append(("school = ?", [school]))
    return tiers


def _lexical_candidates(con: sqlite3.Connection, school: str, query: str,
                        top_k: int = 24, year: int | None = None,
                        doc_type: str | None = None) -> list[dict]:
    strong, weak = _query_terms(school, query)
    has_meta = True
    try:
        con.execute("SELECT year, doc_type FROM chunks LIMIT 1")
    except sqlite3.OperationalError:
        has_meta = False

    chunk_cols = _table_columns(con, "chunks")
    has_school_col = "school" in chunk_cols
    school_expr = "school" if has_school_col else "''"
    cols = (f"rowid, url, title, text, year, doc_type, {school_expr}"
            if has_meta else f"rowid, url, title, text, NULL, 'general', {school_expr}")
    found: dict[int, dict] = {}
    ordered_rids: list[int] = []
    tiers = _tier_filters(school, year, doc_type, has_meta)

    tier_fill = min(16, max(4, top_k // 2))
    if strong:
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in strong)
        for where_sql, where_params in tiers:
            if len(ordered_rids) >= top_k:
                break
            try:
                rows = con.execute(
                    f"SELECT {cols}, bm25(chunks) AS rnk FROM chunks"
                    f" WHERE chunks MATCH ? AND {where_sql} ORDER BY rnk LIMIT ?",
                    [match, *where_params, top_k],
                ).fetchall()
                for r in rows:
                    rid = int(r[0])
                    if rid not in found:
                        found[rid] = {
                            "rid": rid, "url": r[1], "title": r[2], "text": r[3],
                            "school": str(r[6] or school or ""), "year": r[4], "doc_type": r[5],
                            "bm25": float(r[7]),
                        }
                        ordered_rids.append(rid)
                        if len(ordered_rids) >= top_k:
                            break
                if len(ordered_rids) >= tier_fill:
                    break
            except sqlite3.OperationalError:
                break

    all_toks = [t for t in (strong + weak) if len(t) >= 2][:8]
    if len(ordered_rids) < top_k and all_toks:
        map_cols = _table_columns(con, "chunks_map")
        has_map = "rid" in map_cols
        like_clause = " OR ".join("text LIKE ? ESCAPE '\\'" for _ in all_toks)
        like_params = [f"%{_like_escape(t)}%" for t in all_toks]
        for where_sql, where_params in tiers:
            if len(ordered_rids) >= top_k:
                break
            if not (school or "").strip() and not strong and where_sql == "1 = 1":
                # 无校名且无 FTS 强词时只扫描有限切片，防止全表 LIKE 拖慢事件循环
                sql = (f"SELECT {cols} FROM chunks WHERE ({like_clause}) LIMIT ?")
                params = [*like_params, top_k]
            elif has_map and ("school" in map_cols or (school or "").strip() == "") and ("doc_type" in map_cols or "doc_type" not in where_sql):
                sql = (f"SELECT {cols} FROM chunks"
                       f" WHERE rowid IN (SELECT rid FROM chunks_map WHERE {where_sql})"
                       f" AND ({like_clause}) LIMIT ?")
                params = [*where_params, *like_params, top_k]
            else:
                sql = (f"SELECT {cols} FROM chunks"
                       f" WHERE {where_sql} AND ({like_clause}) LIMIT ?")
                params = [*where_params, *like_params, top_k]
            for r in con.execute(sql, params).fetchall():
                rid = int(r[0])
                if rid not in found:
                    found[rid] = {
                        "rid": rid, "url": r[1], "title": r[2], "text": r[3],
                        "school": str(r[6] or school or ""), "year": r[4], "doc_type": r[5],
                        "bm25": 0.0,
                    }
                    ordered_rids.append(rid)
                    if len(ordered_rids) >= top_k:
                        break
            if len(ordered_rids) >= tier_fill:
                break

    out = []
    for idx, rid in enumerate(ordered_rids[:top_k]):
        item = found[rid]
        item["lex_rank"] = idx + 1
        out.append(item)
    return out


def _vec_meta_ok(con: sqlite3.Connection) -> tuple[bool, str]:
    if not _table_exists(con, "meta"):
        return True, _MODEL_NAME
    try:
        row = con.execute("SELECT value FROM meta WHERE key='vec_model' LIMIT 1").fetchone()
    except sqlite3.Error:
        return True, _MODEL_NAME
    if row and str(row[0] or "").strip():
        stored = str(row[0]).strip()
        if stored != _MODEL_NAME:
            _log.warning("vector model mismatch: db=%s runtime=%s", stored, _MODEL_NAME)
            return False, stored
    return True, _MODEL_NAME


_VEC_MAT_LOCK = threading.Lock()
_VEC_MAT_CACHE: OrderedDict[tuple, tuple[list[int], Any]] = OrderedDict()
_VEC_MAT_MAX = 64
_VEC_MAT_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def get_vec_cache_stats() -> dict[str, int]:
    with _VEC_MAT_LOCK:
        return {"size": len(_VEC_MAT_CACHE), **_VEC_MAT_STATS}


def _db_identity_stamp(con: sqlite3.Connection) -> tuple[str, float]:
    try:
        dbs = con.execute("PRAGMA database_list").fetchall()
        p = str(dbs[0][2] or "") if dbs else ""
        if p:
            return (p, Path(p).stat().st_mtime)
    except Exception:
        pass
    return ("", 0.0)


def _vector_candidates(con: sqlite3.Connection, school: str, query: str,
                       top_k: int = 24, model_dir: Path | None = None,
                       year: int | None = None,
                       doc_type: str | None = None,
                       restrict_rids: list[int] | None = None) -> list[dict]:
    if np is None or not _table_exists(con, "chunk_vecs"):
        return []
    # F-06 防 OOM：无校名检索严禁全表扫描 chunk_vecs，必须仅在词法 Top-N rid 集合内重排
    if not (school or "").strip() and not restrict_rids:
        return []
    ok_model, _ = _vec_meta_ok(con)
    if not ok_model:
        return []
    q_arr = embed_texts([query], model_dir=model_dir)
    if q_arr is None:
        return []
    q_vec = q_arr[0]
    q_dim = int(q_vec.shape[0])
    rids: list[int] = []
    mat: Any = None
    mat_key: tuple | None = None
    if not restrict_rids:
        db_p, db_m = _db_identity_stamp(con)
        if db_p:
            mat_key = (db_p, round(db_m, 3), school, year, doc_type, q_dim)
            with _VEC_MAT_LOCK:
                hit = _VEC_MAT_CACHE.get(mat_key)
                if hit is not None:
                    _VEC_MAT_CACHE.move_to_end(mat_key)
                    _VEC_MAT_STATS["hits"] += 1
                    rids, mat = hit
                else:
                    _VEC_MAT_STATS["misses"] += 1
    if mat is None:
        cv_cols = _table_columns(con, "chunk_vecs")
        has_meta_cols = "year" in cv_cols and "doc_type" in cv_cols
        rows: list[tuple] = []
        if restrict_rids:
            clean_rids = [int(x) for x in restrict_rids[:64]]
            ph_r = ",".join("?" * len(clean_rids))
            rows = con.execute(
                f"SELECT rid, vec FROM chunk_vecs WHERE rid IN ({ph_r})",
                clean_rids,
            ).fetchall()
        else:
            tiers = _tier_filters(school, year, doc_type, has_meta_cols)
            tier_fill_v = min(16, max(4, top_k // 2))
            seen_rids: set[int] = set()
            for where_sql, where_params in tiers:
                part = con.execute(
                    f"SELECT rid, vec FROM chunk_vecs WHERE {where_sql}",
                    where_params,
                ).fetchall()
                for r in part:
                    rid = int(r[0])
                    if rid not in seen_rids:
                        seen_rids.add(rid)
                        rows.append(r)
                if len(rows) >= tier_fill_v:
                    break
        if not rows:
            return []
        vecs: list[Any] = []
        for r in rows:
            arr = np.frombuffer(r[1], dtype=np.float32)
            if arr.shape[0] != q_dim or not np.all(np.isfinite(arr)):
                continue
            rids.append(int(r[0]))
            vecs.append(arr)
        if not vecs:
            return []
        mat = np.vstack(vecs).astype(np.float32, copy=False)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        if np.any(np.abs(norms - 1.0) > 1e-3):
            mat = mat / norms
        if mat_key is not None and len(rids) <= 1024:
            with _VEC_MAT_LOCK:
                _VEC_MAT_CACHE[mat_key] = (rids, mat)
                _VEC_MAT_CACHE.move_to_end(mat_key)
                while len(_VEC_MAT_CACHE) > _VEC_MAT_MAX:
                    _VEC_MAT_CACHE.popitem(last=False)
    sims = mat @ q_vec
    top_idx = np.argsort(-sims)[:top_k]
    picked_rids = [rids[int(i)] for i in top_idx]
    if not picked_rids:
        return []
    ph = ",".join("?" * len(picked_rids))
    has_school_col = "school" in _table_columns(con, "chunks")
    sc_expr = "school" if has_school_col else "''"
    meta_rows = con.execute(
        f"SELECT rowid, url, title, text, year, doc_type, {sc_expr} FROM chunks WHERE rowid IN ({ph})",
        picked_rids,
    ).fetchall()
    by_rid = {int(r[0]): r for r in meta_rows}
    out = []
    for rank, i in enumerate(top_idx, start=1):
        rid = rids[int(i)]
        mr = by_rid.get(rid)
        if not mr:
            continue
        out.append({
            "rid": rid, "url": mr[1], "title": mr[2], "text": mr[3],
            "school": str(mr[6] or school or ""), "year": mr[4], "doc_type": mr[5],
            "vec_sim": float(sims[int(i)]), "vec_rank": rank,
        })
    return out


_CTX_HEAD_RE = re.compile(r"^【语境：([^】]+)】\s*\n?")


_MD_SEP_RE = re.compile(r"(?:\|\s*:?-+:?\s*)+\|?")
_WS_RE = re.compile(r"\s+")
_CODE_TOK_RE = re.compile(r"(?<!\d)\d{4,6}[A-Z0-9]{0,2}(?!\d)")
_CJK_TOK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

# ---------- S1：DB 指纹绑定线程安全 LRU+TTL 检索缓存 ----------
_RAG_CACHE_LOCK = threading.Lock()
_RAG_CACHE: OrderedDict[tuple, tuple[float, dict[str, Any]]] = OrderedDict()
_RAG_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0, "evictions": 0}


def _rag_cache_enabled() -> bool:
    return (os.environ.get("KAUYAN_RAG_CACHE", "1").strip().lower()
            not in ("0", "false", "off", "no"))


def _rag_cache_limits() -> tuple[int, float]:
    try:
        cap = max(16, int(os.environ.get("KAUYAN_RAG_CACHE_MAX") or "256"))
    except ValueError:
        cap = 256
    try:
        # 已绑定 fts_stamp 指纹，索引更新即自动失效，默认 TTL 提升至 6 小时（P0-1）
        ttl = max(5.0, float(os.environ.get("KAUYAN_RAG_CACHE_TTL_S") or "21600"))
    except ValueError:
        ttl = 21600.0
    return cap, ttl


def get_rag_cache_stats() -> dict[str, int | float]:
    with _RAG_CACHE_LOCK:
        hits = _RAG_CACHE_STATS["hits"]
        misses = _RAG_CACHE_STATS["misses"]
        ev = _RAG_CACHE_STATS["evictions"]
        size = len(_RAG_CACHE)
    tot = hits + misses
    return {
        "size": size,
        "hits": hits,
        "misses": misses,
        "evictions": ev,
        "hit_ratio": round(hits / tot, 4) if tot > 0 else 0.0,
    }


def clear_rag_cache() -> None:
    with _RAG_CACHE_LOCK:
        _RAG_CACHE.clear()
        _RAG_CACHE_STATS["hits"] = 0
        _RAG_CACHE_STATS["misses"] = 0
        _RAG_CACHE_STATS["evictions"] = 0


def decompose_comparison_query(query: str) -> list[str]:
    """将多维度/多跳复合问句确定性拆解为紧凑子查询（k<=3，修复 F-04 死代码与多跳席位挤占）。"""
    q = " ".join(str(query or "").strip().split())
    if not q:
        return []
    codes = _CODE_TOK_RE.findall(q)
    years = re.findall(r"(?<!\d)(20\d{2})(?!\d)", q)
    prefix = " ".join(dict.fromkeys([*years[:1], *codes[:2]]))
    cleaned = q
    # 先剥离 "我想权衡下...：" 总起导语（避免后续替换把冒号吞掉）
    if "：" in cleaned or ":" in cleaned:
        _, tail = re.split(r"[：:]", cleaned, maxsplit=1)
        if re.search(r"(?:一是|二是|第一|第二|1[)）\.、]|2[)）\.、]|[；;、？?]|以及|还有|同时)", tail):
            cleaned = tail
    cleaned = re.sub(r"(?:^|[，,；;\s])(?:一是|第一[点项]?|1[)）\.、])", "；", cleaned)
    cleaned = re.sub(r"(?:二是|第二[点项]?|2[)）\.、]|三是|第三[点项]?|3[)）\.、])", "；", cleaned)
    parts = [
        re.sub(r"^(?:对比|比较)+|(?:对比|比较)+$", "", p.strip(" ，。；;、？?：:")).strip(" ，。；;、？?：:")
        for p in re.split(r"[、；;？?]|(?:以及|还有|同时|并且|顺便)", cleaned)
        if p and len(re.sub(r"^(?:对比|比较)+|(?:对比|比较)+$", "", p.strip(" ，。；;、？?：:")).strip(" ，。；;、？?：:")) >= 4
    ]
    if len(parts) <= 1:
        return [q]
    out: list[str] = []
    for p in parts[:3]:
        sub = f"{prefix} {p}".strip() if (prefix and prefix not in p) else p
        if sub not in out:
            out.append(sub)
    return out or [q]


def _is_multihop_query(query: str) -> tuple[bool, list[str]]:
    """判定是否触发确定性多跳拆分 + 双槽保底席位归并。"""
    if os.environ.get("KAUYAN_MULTIHOP_SPLIT", "1").strip().lower() in ("0", "false", "off", "no"):
        return False, [query]
    _, intents = _detect_query_intents(query)
    subs = decompose_comparison_query(query)
    explicit_mh = bool(re.search(r"(?:一是.+二是|第一.+第二|同时核查|一次摸清两件事)", query or ""))
    if len(subs) >= 2 and (len(intents) >= 2 or explicit_mh):
        return True, subs[:3]
    return False, [query]


def grade_retrieval_relevance(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """CRAG（Corrective RAG）相关性闸门：评估召回质量并标记是否需要联网/结构化兜底。"""
    if not rows:
        return {"crag_grade": "low", "needs_fallback": True}
    top = rows[0]
    rscore = top.get("rerank_score")
    if rscore is not None:
        rs = float(rscore)
        if rs >= 0.45:
            return {"crag_grade": "high", "needs_fallback": False}
        if rs >= 0.15:
            return {"crag_grade": "medium", "needs_fallback": False}
        return {"crag_grade": "low", "needs_fallback": True}
    # 强双塔（BGE-M3 / Qwen3）无 rerank 时优先取 Top-3 中最高原始余弦相似度 max(vec_sim) 分级，
    # 避免 BM25/年优先把低相似候选顶到 Top-1 导致误判，也避免 4/(30+rank) RRF 分垫高恒为 high。
    # v3 (1200c/1024t) 实际 hybrid_search 标定：>=0.72 high；>=0.62 medium；<0.62 low（neg_recall=20.8%，pos_low=16.9%）
    top_vsims = [
        float(r["vec_sim"]) for r in rows[:3]
        if r.get("vec_sim") is not None and r.get("vec_backend") == "qwen3_parent_i8"
    ]
    if top_vsims:
        vs = max(top_vsims)
        if vs >= 0.72:
            return {"crag_grade": "high", "needs_fallback": False}
        if vs >= 0.62:
            return {"crag_grade": "medium", "needs_fallback": False}
        return {"crag_grade": "low", "needs_fallback": True}
    sc = float(top.get("score") or 0.0)
    if sc >= 0.06:
        return {"crag_grade": "high", "needs_fallback": False}
    if sc >= 0.025:
        return {"crag_grade": "medium", "needs_fallback": False}
    return {"crag_grade": "low", "needs_fallback": True}


def _table_aware_excerpt(body: str, query: str, budget: int) -> str:
    """对含 Markdown 表格的正文保留表头 + 按 query 专业码/关键词优先挑选命中数据行。"""
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    table_lines = [ln for ln in lines if ln.count("|") >= 2 and not _MD_SEP_RE.fullmatch(ln)]
    if len(table_lines) < 2:
        cleaned = _WS_RE.sub(" ", _MD_SEP_RE.sub(" ", body)).strip()
        return cleaned[:budget]
    header = _WS_RE.sub(" ", table_lines[0]).strip()
    data_rows = [_WS_RE.sub(" ", ln).strip() for ln in table_lines[1:]]
    q_codes = set(_CODE_TOK_RE.findall(query))
    q_codes4 = {c[:4] for c in q_codes if len(c) >= 4}
    q_terms = {t for t in _CJK_TOK_RE.findall(query) if len(t) >= 2}

    def _row_score(row: str) -> tuple[int, int]:
        sc = 0
        for c in q_codes:
            if c in row:
                sc += 10
        for c4 in q_codes4:
            if c4 in row:
                sc += 4
        for t in q_terms:
            if t in row:
                sc += 2
        return (sc, -len(row))

    ranked = sorted(enumerate(data_rows), key=lambda x: (-_row_score(x[1])[0], x[0]))
    picked: list[str] = [header]
    used = len(header)
    for _, row in ranked:
        add = len(row) + 3
        if used + add > budget and len(picked) > 1:
            continue
        picked.append(row)
        used += add
        if used >= budget:
            break
    return " ; ".join(picked)[:budget]


def _prepare_rerank_text(
    text: str,
    max_chars: int | None = None,
    query: str | None = None,
    *,
    table_mode: str | None = None,
) -> str:
    """精排前剥除冗长语境头；支持按类型分档截断（table_mode='plain_240' 保留表格高分，非表格规则保留 480 字）。"""
    env_max = (os.environ.get("KAUYAN_RERANK_MAX_CHARS") or "").strip()
    s = str(text or "")
    m = _CTX_HEAD_RE.match(s)
    short_head = ""
    body = s
    if m:
        meta_s = m.group(1)
        body = s[m.end():]
        parts = [p.split("=", 1)[-1] for p in meta_s.split("|")[:4] if "=" in p]
        short_head = ("[" + "|".join(parts) + "] ") if parts else ""
    is_md_table = bool(query and body.count("|") >= 4 and "\n" in body)
    eff_tbl_mode = (table_mode or os.environ.get("KAUYAN_RERANK_TABLE_MODE") or "smart").strip().lower()
    if is_md_table and eff_tbl_mode in ("plain", "plain_240"):
        plain_lim = max_chars if max_chars is not None else (max(64, int(env_max)) if env_max.isdigit() else 240)
        body = _MD_SEP_RE.sub(" ", body)
        body = _WS_RE.sub(" ", body).strip()
        return (short_head + body)[:plain_lim]
    if max_chars is None:
        if env_max:
            try:
                max_chars = max(64, int(env_max))
            except ValueError:
                max_chars = 240
        elif is_md_table:
            try:
                max_chars = max(240, int(os.environ.get("KAUYAN_RERANK_TABLE_MAX_CHARS") or "512"))
            except ValueError:
                max_chars = 512
        elif query:
            # 带 query 的真实精排路径放宽至 480 字，避免后半段关键分数/条件被截断；
            # 无 query 时仍维持 240 字以兼容历史调用契约。
            max_chars = 480
        else:
            max_chars = 240
    if is_md_table:
        budget = max(64, max_chars - len(short_head))
        excerpt = _table_aware_excerpt(body, str(query or ""), budget)
        return (short_head + excerpt)[:max_chars]
    body = _MD_SEP_RE.sub(" ", body)
    body = _WS_RE.sub(" ", body).strip()
    return (short_head + body)[:max_chars]


def _rerank_cb_is_open() -> bool:
    now = time.monotonic()
    with _RERANK_CB_LOCK:
        return now < float(_RERANK_CB.get("open_until") or 0.0)


def _rerank_cb_mark(ok: bool) -> None:
    now = time.monotonic()
    try:
        win = float(os.environ.get("KAUYAN_CB_WINDOW_S") or "60")
        thr = max(1, int(os.environ.get("KAUYAN_CB_THRESHOLD") or "3"))
        cd = float(os.environ.get("KAUYAN_CB_COOLDOWN_S") or "30")
    except ValueError:
        win, thr, cd = 60.0, 3, 30.0
    with _RERANK_CB_LOCK:
        if ok:
            _RERANK_CB["fails"] = []
            _RERANK_CB["open_until"] = 0.0
            return
        fails = [t for t in (_RERANK_CB.get("fails") or []) if now - t <= win]
        fails.append(now)
        _RERANK_CB["fails"] = fails
        if len(fails) >= thr:
            _RERANK_CB["open_until"] = now + cd


def _rerank_external(query: str, docs: list[str], top_n: int,
                     timeout_s: float) -> list[tuple[int, float]]:
    import httpx

    url = (os.environ.get("KAUYAN_RERANK_URL") or "").strip()
    if not url:
        raise RuntimeError("KAUYAN_RERANK_URL missing")
    headers = {"Content-Type": "application/json"}
    key = (os.environ.get("KAUYAN_RERANK_KEY") or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload = {
        "model": os.environ.get("KAUYAN_RERANK_MODEL") or "BAAI/bge-reranker-v2-m3",
        "query": query,
        "documents": docs,
        "top_n": min(len(docs), top_n),
    }
    with httpx.Client(timeout=timeout_s, trust_env=False) as cli:
        resp = cli.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    results = data.get("results") or data.get("data") or []
    out: list[tuple[int, float]] = []
    for row in results:
        if isinstance(row, dict) and "index" in row:
            idx = int(row["index"])
            sc = float(row.get("relevance_score", row.get("score", 0.0)))
            if 0 <= idx < len(docs):
                out.append((idx, sc))
    if not out:
        raise ValueError("empty rerank results")
    return out


def _get_local_reranker():
    with _RERANK_LOCK:
        if _RERANK_SINGLETON["inst"] is not None:
            return _RERANK_SINGLETON["inst"]
        if _RERANK_SINGLETON["failed"]:
            return None
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder  # type: ignore

            mname = os.environ.get("KAUYAN_RERANK_MODEL") or "BAAI/bge-reranker-base"
            rdir = (os.environ.get("KAUYAN_RERANK_MODEL_DIR") or "").strip()
            kw: dict[str, Any] = {
                "model_name": mname,
                "threads": _rag_threads(),
                "local_files_only": os.environ.get("KAUYAN_RAG_OFFLINE", "1") == "1",
            }
            if rdir:
                kw["specific_model_path"] = rdir
            else:
                kw["cache_dir"] = str(_DEFAULT_CACHE_DIR)
            ort_kw = _ort_fastembed_kwargs(TextCrossEncoder)
            try:
                inst = TextCrossEncoder(**kw, **ort_kw)
            except TypeError:
                inst = TextCrossEncoder(**kw)
            _RERANK_SINGLETON["inst"] = inst
            return inst
        except Exception as e:
            _log.warning("local TextCrossEncoder unavailable: %r", e)
            _RERANK_SINGLETON["failed"] = True
            _RERANK_SINGLETON["err"] = repr(e)
            return None


def _rerank_microbatch_enabled() -> bool:
    return os.environ.get("KAUYAN_RERANK_MICROBATCH", "1").strip().lower() not in ("0", "false", "off", "no")


class _RerankMicroBatcher:
    """跨请求动态微批合并器（单模型 0 额外内存）：15ms 攒批合并为单次 rerank_pairs。"""

    def __init__(self, max_queue: int = 32, max_batch_pairs: int = 48):
        import queue as _q

        self._q: _q.Queue = _q.Queue(maxsize=max_queue)
        self._max_batch_pairs = max_batch_pairs
        self._lock = threading.Lock()
        self._started = False

    def _ensure_started(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            threading.Thread(target=self._loop, name="rerank-microbatch", daemon=True).start()

    def _wait_window_s(self) -> float:
        try:
            ms = max(0.0, min(50.0, float(os.environ.get("KAUYAN_RERANK_BATCH_WAIT_MS") or "15")))
        except ValueError:
            ms = 15.0
        return ms / 1000.0

    def submit(self, enc: Any, query: str, docs: list[str], deadline: float) -> tuple[list[float] | None, dict[str, Any]]:
        import concurrent.futures as _cf
        import queue as _q

        t_enq = time.perf_counter()
        if t_enq >= deadline:
            return None, {"rerank_skipped": "lock_deadline", "rerank_queue_wait_ms": 0.0}
        self._ensure_started()
        fut: _cf.Future = _cf.Future()
        item = (enc, query, docs, deadline, t_enq, fut)
        try:
            self._q.put_nowait(item)
        except _q.Full:
            return None, {"rerank_skipped": "queue_full", "rerank_queue_wait_ms": 0.0}
        rem = max(0.02, deadline - time.perf_counter())
        try:
            scores, batch_sz, exec_start = fut.result(timeout=rem)
            return scores, {
                "rerank_queue_wait_ms": round(max(0.0, exec_start - t_enq) * 1000, 1),
                "rerank_batch_size": batch_sz,
            }
        except _cf.TimeoutError:
            fut.cancel()
            return None, {
                "rerank_skipped": "batch_deadline",
                "rerank_queue_wait_ms": round((time.perf_counter() - t_enq) * 1000, 1),
            }
        except Exception as exc:
            raise exc

    def _loop(self) -> None:
        import queue as _q

        while True:
            first = self._q.get()
            if first is None:
                return
            enc, q0, d0, dl0, _t0, f0 = first
            now = time.perf_counter()
            if f0.cancelled() or now >= dl0:
                if not f0.done():
                    f0.set_exception(TimeoutError("rerank deadline before exec"))
                continue
            batch = [first]
            total_pairs = len(d0)
            win_end = min(dl0, now + self._wait_window_s())
            while total_pairs < self._max_batch_pairs:
                wait_rem = win_end - time.perf_counter()
                if wait_rem <= 0:
                    break
                try:
                    nxt = self._q.get(timeout=wait_rem)
                except _q.Empty:
                    break
                if nxt is None:
                    break
                n_enc, _nq, nd, ndl, _nt, nf = nxt
                if nf.cancelled() or time.perf_counter() >= ndl:
                    if not nf.done():
                        nf.set_exception(TimeoutError("rerank deadline before exec"))
                    continue
                if n_enc is not enc or (total_pairs + len(nd) > self._max_batch_pairs and batch):
                    try:
                        self._q.put_nowait(nxt)
                    except _q.Full:
                        if not nf.done():
                            nf.set_exception(RuntimeError("rerank queue full"))
                    break
                batch.append(nxt)
                total_pairs += len(nd)

            exec_start = time.perf_counter()
            pairs: list[tuple[str, str]] = []
            slices: list[tuple[int, int]] = []
            for _e, q_i, d_i, _dl, _te, _f in batch:
                s_idx = len(pairs)
                pairs.extend((q_i, doc) for doc in d_i)
                slices.append((s_idx, len(pairs)))
            try:
                with _RERANK_LOCK:
                    raw_scores = [float(s) for s in enc.rerank_pairs(pairs, batch_size=32)]
                bsz = len(batch)
                for (_, _, _, _, _, fut_i), (a, b) in zip(batch, slices):
                    if not fut_i.done():
                        fut_i.set_result((raw_scores[a:b], bsz, exec_start))
            except Exception as exc:
                for _, _, _, _, _, fut_i in batch:
                    if not fut_i.done():
                        fut_i.set_exception(exc)


_RERANK_BATCHER = _RerankMicroBatcher()


def _calibrate_external_rerank_score(raw_s: float, model_name: str = "") -> float:
    """将云端 Rerank 分数严格单调校准至 [0,1]（按模型家族绑定单一策略，零分段跳变悬崖）。"""
    scale = (os.environ.get("KAUYAN_RERANK_SCORE_SCALE") or "").strip().lower()
    if scale == "prob":
        return max(0.0, min(1.0, raw_s))
    if scale == "cosine":
        return max(0.0, min(1.0, (raw_s + 1.0) / 2.0))
    if scale == "logit":
        return _sigmoid(raw_s)
    nm = (model_name or os.environ.get("KAUYAN_RERANK_MODEL") or "").lower()
    # Logit 模型族（BGE 系列）统一全程 sigmoid；其余概率/未指定云端 Rerank API 统一全程 clamp [0,1]，
    # 保证全实数域严格单调且零 -0.06→0.485 分段跳变悬崖。
    if "bge" in nm:
        return _sigmoid(raw_s)
    return max(0.0, min(1.0, raw_s))


def _rerank_candidates(
    query: str,
    candidates: list[dict],
    mode: str,
    top_n: int,
) -> tuple[list[dict], dict[str, Any]]:
    """对 Top-N RRF 候选跑 Cross-Encoder/云端精排；异常/熔断自动降级回 RRF。"""
    t0 = time.perf_counter()
    meta: dict[str, Any] = {"rerank_mode": mode, "rerank_degraded": False, "rerank_ms": 0.0}
    if not candidates or mode == "none":
        return candidates, meta
    if mode == "external" and _rerank_cb_is_open():
        meta["rerank_degraded"] = True
        return candidates, meta

    pool = candidates[:max(1, min(len(candidates), top_n))]
    if len(pool) <= 1:
        meta["rerank_skipped"] = "single_candidate"
        return candidates, meta
    if os.environ.get("KAUYAN_RERANK_ALWAYS", "0") != "1":
        # 高危政策问句强制走精排，禁止走 same_url_pool / rrf_dominant_lead 捷径漏掉短篇停招或改考公告
        from ..graph_info_parts.crag_helpers import has_high_risk_policy_intent
        if not has_high_risk_policy_intent(query):
            # 仅在极高置信单意图直查（~25%-35%）时跳过精排；其余 ~65%-75% 送云端 Rerank API
            # 同 URL 且同 parent_id 才视为单文档池跳过精排；同页多张不同表格仍须送精排
            doc_keys = {(str(c.get("url") or ""), str(c.get("parent_id") or "")) for c in pool if c.get("url")}
            if len(pool) <= 2 and len(doc_keys) == 1 and all(c.get("url") for c in pool):
                meta["rerank_skipped"] = "same_url_pool"
                return candidates, meta
            c0, c1 = pool[0], pool[1]
            _, q_intents = _detect_query_intents(query)
            sim_thr = 0.78 if mode == "external" else 0.72
            if (
                len(q_intents) <= 1
                and c0.get("lex_rank") == 1
                and c0.get("vec_rank") == 1
                and float(c0.get("vec_sim") or 0.0) >= sim_thr
                and (float(c0.get("score") or 0.0) - float(c1.get("score") or 0.0)) >= 0.012
            ):
                meta["rerank_skipped"] = "rrf_dominant_lead"
                return candidates, meta
    # F-04 FIX: 默认 smart 表格感知截断，不再强行 plain_240 腰斩表头后专业数据
    tbl_mode = (os.environ.get("KAUYAN_RERANK_TABLE_MODE") or "smart").strip().lower()
    docs = [_prepare_rerank_text(((f"[{c.get('year')}] " if c.get("year") else "") + (f"{c.get('title')}\n" if c.get("title") else "") + (c.get("text") or "")).strip(), query=query, table_mode=tbl_mode) for c in pool]
    default_to = "0.75" if mode == "external" else "1.2"
    try:
        to_s = float(os.environ.get("KAUYAN_RAG_RERANK_TIMEOUT") or default_to)
    except ValueError:
        to_s = float(default_to)

    try:
        if mode == "external":
            pairs = _rerank_external(query, docs, len(pool), to_s)
            _rerank_cb_mark(True)
        elif mode == "local_onnx":
            enc = _get_local_reranker()
            if enc is None:
                raise RuntimeError("local_onnx unavailable")
            deadline = t0 + max(0.2, to_s)
            use_mb = _rerank_microbatch_enabled() and callable(getattr(enc, "rerank_pairs", None))
            if use_mb:
                scores_mb, mb_meta = _RERANK_BATCHER.submit(enc, query, docs, deadline)
                meta.update(mb_meta)
                if scores_mb is None or len(scores_mb) != len(docs):
                    meta["rerank_degraded"] = True
                    meta["rerank_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    return candidates, meta
                scores = scores_mb
                pairs = sorted(enumerate(scores), key=lambda x: -x[1])
            else:
                # 兼容未提供 rerank_pairs 的模型/测试替身：有界等锁 + deadline 快退
                wait_budget = max(0.05, deadline - time.perf_counter())
                t_wait = time.perf_counter()
                acquired = _RERANK_LOCK.acquire(timeout=wait_budget)
                meta["rerank_queue_wait_ms"] = round((time.perf_counter() - t_wait) * 1000, 1)
                if not acquired:
                    meta["rerank_skipped"] = "lock_deadline"
                    meta["rerank_degraded"] = True
                    meta["rerank_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    return candidates, meta
                try:
                    scores = []
                    batch_sz = 8
                    for i in range(0, len(docs), batch_sz):
                        if time.perf_counter() >= deadline and i > 0:
                            meta["rerank_skipped"] = "batch_deadline"
                            meta["rerank_degraded"] = True
                            break
                        scores.extend(float(s) for s in enc.rerank(query, docs[i:i + batch_sz]))
                    if len(scores) < len(docs):
                        meta["rerank_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                        return candidates, meta
                finally:
                    _RERANK_LOCK.release()
                pairs = sorted(enumerate(scores), key=lambda x: -x[1])
        else:
            return candidates, meta
    except Exception as e:
        _log.warning("rerank(%s) degraded to RRF: %r", mode, e)
        if mode == "external":
            _rerank_cb_mark(False)
        meta["rerank_degraded"] = True
        meta["rerank_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return candidates, meta

    # F-04 FIX: 默认确定性线性融合 blend，Stage-1 权重 0.18、Reranker 权重 0.82（修正 0.55 倒挂）
    fusion_mode = (os.environ.get("KAUYAN_RERANK_FUSION") or "blend").strip().lower()
    try:
        blend_alpha = float(os.environ.get("KAUYAN_RERANK_BLEND_ALPHA") or "0.18")
    except ValueError:
        blend_alpha = 0.18
    blend_alpha = max(0.0, min(1.0, blend_alpha))

    scored_pool: list[dict] = []
    used: set[int] = set()
    ext_model = os.environ.get("KAUYAN_RERANK_MODEL") or ""
    for idx, rscore in pairs:
        if idx in used:
            continue
        used.add(idx)
        item = dict(pool[idx])
        raw_s = float(rscore)
        if mode == "local_onnx":
            item["rerank_raw_logit"] = round(raw_s, 5)
            item["rerank_score"] = round(_sigmoid(raw_s), 5)
        else:
            item["rerank_raw_score"] = round(raw_s, 5)
            item["rerank_score"] = round(_calibrate_external_rerank_score(raw_s, ext_model), 5)
        scored_pool.append(item)
    for idx, c in enumerate(pool):
        if idx not in used:
            scored_pool.append(dict(c))

    if fusion_mode == "blend" and scored_pool:
        s1_vals = [float(x.get("score") or 0.0) for x in scored_pool]
        rr_vals = [float(x.get("rerank_score") or 0.0) for x in scored_pool]
        s1_lo, s1_hi = min(s1_vals), max(s1_vals)
        rr_lo, rr_hi = min(rr_vals), max(rr_vals)
        s1_span = max(1e-9, s1_hi - s1_lo)
        rr_span = max(1e-9, rr_hi - rr_lo)
        for x in scored_pool:
            s1_norm = (float(x.get("score") or 0.0) - s1_lo) / s1_span
            rr_norm = (float(x.get("rerank_score") or 0.0) - rr_lo) / rr_span
            x["blend_score"] = round(blend_alpha * s1_norm + (1.0 - blend_alpha) * rr_norm, 5)
        ranked = sorted(scored_pool, key=lambda x: -float(x.get("blend_score") or 0.0))
        meta["rerank_fusion"] = f"blend:rr={1.0 - blend_alpha:.2f}/s1={blend_alpha:.2f}"
    else:
        ranked = scored_pool
        meta["rerank_fusion"] = "replace"
    ranked.extend(candidates[len(pool):])
    meta["rerank_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return ranked, meta


# ---------- P0-1f: parent_chunks jieba 关键词直查通道（严格 school=?） ----------
_PKW_STOP = {"哪些", "什么", "多少", "怎么", "是否", "如何", "要求", "规定", "需要", "可以", "研究生", "硕士", "招生", "考试", "查询", "请问", "今年", "明年"}
_PKW_CODE_RE = re.compile(r"(?<!\d)(?!20[123]\d\b)\d{4,6}(?!\d)")


def _parent_keyword_candidates(
    con: sqlite3.Connection,
    school: str,
    query: str,
    *,
    top_k: int = 16,
    year: int | None = None,
    doc_type: str | None = None,
) -> list[dict[str, Any]]:
    """在单校 `parent_chunks` 上执行 jieba 分词 + 2-gram + 专业代码直查（修复 F-04/F-03）。"""
    sch = (school or "").strip()
    if not sch or not _table_exists(con, "parent_chunks"):
        return []
    try:
        if year is not None:
            rows = con.execute(
                "SELECT parent_id, title, url, year, doc_type, school, is_table, text "
                "FROM parent_chunks WHERE school=? AND year=?",
                (sch, int(year)),
            ).fetchall()
            # 年份精确命中不足 4 条时自动补入无年份/跨年常驻公告（如学费规定）
            if len(rows) < 4:
                extra = con.execute(
                    "SELECT parent_id, title, url, year, doc_type, school, is_table, text "
                    "FROM parent_chunks WHERE school=? AND (year IS NULL OR year != ?) LIMIT 80",
                    (sch, int(year)),
                ).fetchall()
                seen_p = {str(r[0]) for r in rows}
                rows.extend(r for r in extra if str(r[0]) not in seen_p)
        else:
            rows = con.execute(
                "SELECT parent_id, title, url, year, doc_type, school, is_table, text "
                "FROM parent_chunks WHERE school=?",
                (sch,),
            ).fetchall()
    except sqlite3.Error:
        return []
    if not rows:
        return []

    cut = _tokenizer()
    raw_toks = cut(query or "") if cut else _CJK_TOK_RE.findall(query or "")
    school_short = _SCHOOL_STRIP.sub("", sch)
    q_codes = set(_PKW_CODE_RE.findall(query or ""))
    q_terms = []
    for t in raw_toks:
        ts = str(t).strip()
        if len(ts) >= 2 and ts not in _PKW_STOP and ts != sch and ts != school_short and ts not in q_terms:
            q_terms.append(ts)
    # 口语高频改写 -> 官方文档高频词轻量桥接
    _coll_bridges = {
        "tuition_cost": ("学费", "收费", "住宿费"),
        "retest_rule": ("复试", "差额", "成绩"),
        "score_line": ("分数线", "复试线"),
        "adjust": ("调剂", "缺额"),
    }
    if doc_type in _coll_bridges:
        for bt in _coll_bridges[doc_type]:
            if bt not in q_terms:
                q_terms.append(bt)
    for syn in synonym_expand(q_terms):
        if len(syn) >= 2 and syn not in _PKW_STOP and syn not in q_terms:
            q_terms.append(syn)
    q_2g: set[str] = set()
    for t in q_terms:
        if len(t) <= 4:
            q_2g.add(t)
        else:
            for k in range(len(t) - 1):
                bg = t[k:k + 2]
                if bg not in _PKW_STOP:
                    q_2g.add(bg)

    scored: list[tuple[float, Any]] = []
    for r in rows:
        ti = str(r[1] or "")
        tx = str(r[7] or "")
        sc = (
            sum(8.0 for cd in q_codes if cd in ti or cd in tx)
            + sum(3.0 for tm in q_terms if tm in ti)
            + sum(1.2 for tm in q_terms if tm in tx)
            + sum(0.8 for bg in q_2g if bg in ti)
            + (2.0 if doc_type and str(r[4] or "") == doc_type else 0.0)
        )
        if sc > 0:
            scored.append((sc, r))
    scored.sort(key=lambda x: -x[0])
    out: list[dict[str, Any]] = []
    for rank, (sc, r) in enumerate(scored[:top_k], 1):
        out.append({
            "rid": None,
            "parent_id": str(r[0]),
            "title": str(r[1] or ""),
            "url": str(r[2] or ""),
            "year": r[3],
            "doc_type": str(r[4] or ""),
            "school": str(r[5] or sch),
            "is_table": bool(r[6]),
            "text": str(r[7] or ""),
            "parent_kw_score": round(float(sc), 3),
            "parent_kw_rank": rank,
            "parent_expanded": True,
        })
    return out


# ---------- P0-3: Qwen3-Embedding-0.6B MRL-512d INT8 独立向量索引加载器 ----------
_PVEC_LOCK = threading.Lock()
_PVEC_STORE: dict[str, Any] = {"loaded_dir": None, "ok": False, "vecs_i8": None, "scales": None, "meta": None, "by_school": {}}


_Q3_HTTP_LOCK = threading.Lock()
_Q3_HTTP_CLIENT: Any = None
_Q3_CB_STATE: list[float] = [0.0, 0.0]  # [consec_fails, open_until]
_Q3_EMB_SEM: threading.BoundedSemaphore | None = None
_Q3_EMB_SEM_CAP: int = 0


def _q3_emb_sem() -> threading.BoundedSemaphore:
    """KAOYAN-ARCH-OPT-20261228-01 (F-11): 显式顶层声明，支持 KAUYAN_EMB_MAX_INFLIGHT 变更重建。"""
    global _Q3_EMB_SEM, _Q3_EMB_SEM_CAP
    try:
        cap = max(1, min(16, int(os.environ.get("KAUYAN_EMB_MAX_INFLIGHT") or "4")))
    except ValueError:
        cap = 4
    with _Q3_HTTP_LOCK:
        if _Q3_EMB_SEM is None or _Q3_EMB_SEM_CAP != cap:
            _Q3_EMB_SEM = threading.BoundedSemaphore(cap)
            _Q3_EMB_SEM_CAP = cap
        return _Q3_EMB_SEM


def _q3_emb_wait_s() -> float:
    try:
        ms = float(os.environ.get("KAUYAN_EMB_QUEUE_TIMEOUT_MS") or "150")
    except ValueError:
        ms = 150.0
    return max(0.01, min(2.0, ms / 1000.0))


def _get_q3_http_client():
    global _Q3_HTTP_CLIENT
    import httpx

    with _Q3_HTTP_LOCK:
        if _Q3_HTTP_CLIENT is None or getattr(_Q3_HTTP_CLIENT, "is_closed", False):
            limits = httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=30.0)
            _Q3_HTTP_CLIENT = httpx.Client(limits=limits, trust_env=False)
        return _Q3_HTTP_CLIENT


def _q3_cb_is_open() -> bool:
    with _Q3_HTTP_LOCK:
        return time.monotonic() < _Q3_CB_STATE[1]


def _q3_cb_mark(ok: bool) -> None:
    with _Q3_HTTP_LOCK:
        if ok:
            _Q3_CB_STATE[0] = 0.0
            _Q3_CB_STATE[1] = 0.0
        else:
            _Q3_CB_STATE[0] += 1.0
            if _Q3_CB_STATE[0] >= 3.0:
                _Q3_CB_STATE[1] = time.monotonic() + 15.0
                _Q3_CB_STATE[0] = 0.0


def _load_qwen3_parent_vecs(idx_dir: Path | None = None) -> dict[str, Any] | None:
    if np is None:
        return None
    target = Path(idx_dir or os.environ.get("KAUYAN_PARENT_VEC_DIR") or (_PROJECT_ROOT / "data" / "parent_vecs_qwen3_512_i8"))
    npz_p = target / "parent_vecs_qwen3_512_i8.npz"
    if not npz_p.exists():
        # 支持任意型号 parent_vecs_*.npz（例如 parent_vecs_bge_m3_1024_i8.npz）
        cands = sorted(target.glob("parent_vecs*.npz"))
        if cands:
            npz_p = cands[0]
    meta_p = target / "parent_index_meta.json"
    if not (npz_p.exists() and meta_p.exists()):
        return None
    mtime = round(npz_p.stat().st_mtime, 3)
    with _PVEC_LOCK:
        if _PVEC_STORE["loaded_dir"] == str(target) and _PVEC_STORE.get("mtime") == mtime:
            return _PVEC_STORE if _PVEC_STORE["ok"] else None
        try:
            import json as _json
            with np.load(npz_p, allow_pickle=False) as npz:
                vecs = np.array(npz["vecs_i8"], copy=True)
                scales = np.array(npz["scales"], copy=True)
            meta = _json.loads(meta_p.read_text(encoding="utf-8"))
            by_sch: dict[str, list[int]] = {}
            for i, s in enumerate(meta["schools"]):
                by_sch.setdefault(str(s), []).append(i)
            _PVEC_STORE.update(
                loaded_dir=str(target),
                mtime=mtime,
                ok=True,
                vecs_i8=vecs,
                scales=scales,
                meta=meta,
                by_school={k: np.asarray(v, dtype=np.int32) for k, v in by_sch.items()},
            )
            return _PVEC_STORE
        except Exception as e:
            _log.warning("load qwen3 parent_vecs failed: %r", e)
            _PVEC_STORE.update(loaded_dir=str(target), mtime=mtime, ok=False)
            return None


def qwen3_parent_vecs_status() -> dict[str, Any]:
    st = _load_qwen3_parent_vecs()
    if not st:
        return {"ready": False}
    return {
        "ready": True,
        "model": st["meta"].get("model"),
        "dim": st["meta"].get("dim"),
        "n_vectors": int(st["vecs_i8"].shape[0]),
        "n_schools": len(st["by_school"]),
    }


_Q3_ENC_LOCK = threading.Lock()
_Q3_ENC: dict[str, Any] = {"backend": None, "inst": None, "tok": None, "in_names": set(), "empty_kv": {}, "out_target": None, "failed": False}
_Q3_QUERY_INSTRUCT = (
    "Instruct: Given a colloquial Chinese graduate admission query, "
    "retrieve relevant official university policy passages\nQuery: "
)


def _encode_qwen3_query(query: str, *, dim: int = 512, instruct: str | None = None) -> Any | None:
    """编码单条口语查询为 L2 归一化向量（兼容 Qwen3 512d last-token 与 BGE-M3 1024d CLS）。"""
    if np is None:
        return None
    eff_inst = _Q3_QUERY_INSTRUCT if instruct is None else instruct
    inst_tag = hashlib.sha1(eff_inst.encode("utf-8")).hexdigest()[:10] if eff_inst else "raw"
    cache_key = (f"qemb-{dim}-{inst_tag}", " ".join(str(query or "").strip().split()))
    with _QEMB_LOCK:
        hit = _QEMB_CACHE.get(cache_key)
        if hit is not None:
            _QEMB_CACHE.move_to_end(cache_key)
            _QEMB_STATS["hits"] += 1
            return hit
        _QEMB_STATS["misses"] += 1

    # PR-01 FIX: 复用长连接池 httpx.Client + 轻熔断器（3 败熔断 15s，熔断期零等待降级）
    # + KAOYAN-ARCH-OPT-20261228-01: BoundedSemaphore 有界并发准入，排队超时立即降级纯 FTS5
    emb_url = (os.environ.get("KAUYAN_QWEN3_EMB_URL") or "").strip().rstrip("/")
    if emb_url:
        if _q3_cb_is_open():
            return None
        sem = _q3_emb_sem()
        if not sem.acquire(timeout=_q3_emb_wait_s()):
            with _QEMB_LOCK:
                _QEMB_STATS["shed"] = _QEMB_STATS.get("shed", 0) + 1
            _log.warning("Qwen3 embedding admission shed (queue full), degrading to FTS5")
            return None
        try:
            full_q = eff_inst + str(query or "").strip()
            cli = _get_q3_http_client()
            resp = cli.post(f"{emb_url}/embedding", json={"content": full_q}, timeout=1.2)
            resp.raise_for_status()
            data = resp.json()
            _q3_cb_mark(True)
            v_raw = data[0]["embedding"] if isinstance(data, list) else data["embedding"]
            if v_raw and isinstance(v_raw[0], list):
                v_raw = v_raw[0]
            v = np.asarray(v_raw, dtype=np.float32)[:dim]
            v = v / max(1e-9, float(np.linalg.norm(v)))
            with _QEMB_LOCK:
                _QEMB_CACHE[cache_key] = v
                _QEMB_CACHE.move_to_end(cache_key)
                while len(_QEMB_CACHE) > _QEMB_MAX:
                    _QEMB_CACHE.popitem(last=False)
            return v
        except Exception as exc:
            _q3_cb_mark(False)
            _log.warning("Qwen3 llama-server embedding failed (%s): %r", emb_url, exc)
            return None
        finally:
            sem.release()

    with _Q3_ENC_LOCK:
        if _Q3_ENC["inst"] is None and not _Q3_ENC["failed"]:
            model_path = (os.environ.get("KAUYAN_QWEN3_EMB_PATH") or "").strip()
            if not model_path:
                _Q3_ENC["failed"] = True
                return None
            p = Path(model_path)
            try:
                if p.suffix.lower() == ".gguf":
                    from llama_cpp import Llama  # type: ignore

                    _Q3_ENC["inst"] = Llama(
                        model_path=str(p), embedding=True, n_ctx=1024,
                        n_threads=_rag_threads(), verbose=False,
                    )
                    _Q3_ENC["backend"] = "gguf"
                else:
                    import onnxruntime as ort
                    from tokenizers import Tokenizer  # type: ignore

                    onnx_cands = [p / "model_quantized.onnx", p / "model_int8.onnx", p / "onnx" / "model_int8.onnx", p / "model.onnx"]
                    onnx_p = next((x for x in onnx_cands if x.exists()), None)
                    tok_p = p / "tokenizer.json"
                    if not (onnx_p and tok_p.exists()):
                        raise FileNotFoundError(f"missing onnx/tokenizer in {p}")
                    tok = Tokenizer.from_file(str(tok_p))
                    tok.enable_padding(direction="left", pad_id=0)
                    tok.enable_truncation(max_length=256)
                    so = ort.SessionOptions()
                    so.intra_op_num_threads = _rag_threads()
                    so.inter_op_num_threads = 1
                    so.enable_cpu_mem_arena = False
                    sess = ort.InferenceSession(str(onnx_p), sess_options=so, providers=["CPUExecutionProvider"])
                    _Q3_ENC["inst"] = sess
                    _Q3_ENC["tok"] = tok
                    in_meta = list(sess.get_inputs())
                    _Q3_ENC["in_names"] = {i.name for i in in_meta}
                    out_names = [o.name for o in sess.get_outputs()]
                    _Q3_ENC["out_target"] = ["last_hidden_state"] if "last_hidden_state" in out_names else [out_names[0]]
                    ekv: dict[str, Any] = {}
                    for inp in in_meta:
                        if inp.name.startswith("past_key_values."):
                            nh = int(inp.shape[1]) if isinstance(inp.shape[1], int) else 8
                            hd = int(inp.shape[3]) if isinstance(inp.shape[3], int) else 128
                            ekv[inp.name] = np.zeros((1, nh, 0, hd), dtype=np.float32)
                    _Q3_ENC["empty_kv"] = ekv
                    _Q3_ENC["backend"] = "onnx"
            except Exception as exc:
                _log.warning("Qwen3 query encoder unavailable (%s): %r", model_path, exc)
                _Q3_ENC["failed"] = True
                return None
        if _Q3_ENC["failed"] or _Q3_ENC["inst"] is None:
            return None
        full_q = _Q3_QUERY_INSTRUCT + str(query or "").strip()
        if _Q3_ENC["backend"] == "gguf":
            out = _Q3_ENC["inst"].create_embedding(full_q)
            v = np.asarray(out["data"][0]["embedding"], dtype=np.float32)[:512]
        else:
            enc = _Q3_ENC["tok"].encode(full_q)
            ids = np.asarray([enc.ids], dtype=np.int64)
            mask = np.asarray([enc.attention_mask], dtype=np.int64)
            feed: dict[str, Any] = {"input_ids": ids, "attention_mask": mask, **_Q3_ENC["empty_kv"]}
            if "position_ids" in _Q3_ENC["in_names"]:
                feed["position_ids"] = np.maximum(np.cumsum(mask, axis=1) - 1, 0).astype(np.int64)
            hid = _Q3_ENC["inst"].run(_Q3_ENC["out_target"], feed)[0]
            last_idx = int(mask[0].sum() - 1) if mask[0, -1] == 0 else -1
            v = np.asarray(hid[0, last_idx, :512], dtype=np.float32)
    v = v / max(1e-9, float(np.linalg.norm(v)))
    with _QEMB_LOCK:
        _QEMB_CACHE[cache_key] = v
        _QEMB_CACHE.move_to_end(cache_key)
        while len(_QEMB_CACHE) > _QEMB_MAX:
            _QEMB_CACHE.popitem(last=False)
    return v


def _qwen3_parent_vec_candidates(
    con: sqlite3.Connection,
    school: str,
    query: str,
    *,
    top_k: int = 24,
    year: int | None = None,
    pvec_override: dict[str, Any] | None = None,
    strict_override: bool = False,
) -> list[dict[str, Any]]:
    """单校过滤下用 Qwen3-Embedding-0.6B MRL-512d INT8 parent_vecs 执行 <0.5ms 语义召回。"""
    st = pvec_override if (pvec_override is not None or strict_override) else _load_qwen3_parent_vecs()
    if not st or not school:
        return []
    idxs = st["by_school"].get(school)
    if idxs is None or len(idxs) == 0:
        return []
    meta = st["meta"]
    p_dim = int(meta.get("dim") or st["vecs_i8"].shape[1])
    p_model = str(meta.get("model") or "").lower()
    p_inst = _Q3_QUERY_INSTRUCT if "qwen" in p_model else ""
    qv = _encode_qwen3_query(query, dim=p_dim, instruct=p_inst)
    if qv is None:
        return []
    vecs_i8 = st["vecs_i8"][idxs].astype(np.float32)
    scales = st["scales"][idxs]
    sims = (vecs_i8 @ qv) * scales
    # 支持多窗口长文档索引（同一 parent_id 多条向量）：按 parent_id 执行 MaxP 去重取最高分
    pids_all = meta["parent_ids"]
    if len(idxs) > 1:
        best_by_pid: dict[str, int] = {}
        for k in range(len(idxs)):
            pid_k = str(pids_all[int(idxs[k])])
            prev_k = best_by_pid.get(pid_k)
            if prev_k is None or float(sims[k]) > float(sims[prev_k]):
                best_by_pid[pid_k] = k
        dedup_ks = list(best_by_pid.values())
    else:
        dedup_ks = list(range(len(idxs)))
    # PR-04 FIX: 优先按 target year 过滤（命中不足 top_k 时再补入该校其他年份文档）
    if year is not None and "years" in meta:
        yr_vals = meta["years"]
        same_y = [k for k in dedup_ks if yr_vals[int(idxs[k])] is not None and int(yr_vals[int(idxs[k])]) == int(year)]
        same_y_set = set(same_y)
        other_y = [k for k in dedup_ks if k not in same_y_set]
        same_y.sort(key=lambda k: -float(sims[k]))
        other_y.sort(key=lambda k: -float(sims[k]))
        top_rel = np.asarray((same_y + other_y)[:top_k], dtype=np.int32)
    else:
        dedup_ks.sort(key=lambda k: -float(sims[k]))
        top_rel = np.asarray(dedup_ks[:top_k], dtype=np.int32)
    picked_pids = [str(meta["parent_ids"][int(idxs[r])]) for r in top_rel]
    if not picked_pids or not _table_exists(con, "parent_chunks"):
        return []
    ph = ",".join("?" * len(picked_pids))
    p_rows = con.execute(
        f"SELECT parent_id, title, url, year, doc_type, school, is_table, text "
        f"FROM parent_chunks WHERE parent_id IN ({ph})",
        picked_pids,
    ).fetchall()
    by_pid = {str(r[0]): r for r in p_rows}
    out: list[dict[str, Any]] = []
    for rank, r_i in enumerate(top_rel, 1):
        gi = int(idxs[r_i])
        pid = str(meta["parent_ids"][gi])
        pr = by_pid.get(pid)
        if not pr:
            continue
        out.append({
            "rid": None,
            "parent_id": pid,
            "title": str(pr[1] or ""),
            "url": str(pr[2] or ""),
            "year": pr[3],
            "doc_type": str(pr[4] or ""),
            "school": str(pr[5] or school),
            "is_table": bool(pr[6]),
            "text": str(pr[7] or ""),
            "vec_sim": float(sims[int(r_i)]),
            "vec_rank": rank,
            "parent_expanded": True,
            "vec_backend": "qwen3_parent_i8",
        })
    return out


def _merge_multihop_round_robin(sub_lists: list[list[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    """多跳 Round-Robin 双槽保底席位归并：避免单一子意图霸占 Top-5（修复 multi_hop 挤占）。"""
    merged: list[dict[str, Any]] = []
    seen_pid: set[str] = set()
    max_len = max((len(x) for x in sub_lists), default=0)
    for rnd in range(max_len):
        for lst in sub_lists:
            if rnd >= len(lst):
                continue
            item = lst[rnd]
            key = str(item.get("parent_id") or item.get("rid") or item.get("url") or "")
            if key and key in seen_pid:
                continue
            if key:
                seen_pid.add(key)
            merged.append(item)
            if len(merged) >= limit:
                return merged
    return merged


def _load_parent_mapping(con: sqlite3.Connection, rids: list[int]) -> dict[int, dict[str, Any]]:
    """读取 chunks_map 中的 parent_id/chunk_role/is_table（无列兼容空返回）。"""
    if not rids:
        return {}
    cols = _table_columns(con, "chunks_map")
    if "rid" not in cols or "parent_id" not in cols:
        return {}
    has_role = "chunk_role" in cols
    has_tbl = "is_table" in cols
    ph = ",".join("?" * len(rids))
    sel = (
        "SELECT rid, parent_id, "
        + ("chunk_role" if has_role else "'standalone'") + ", "
        + ("is_table" if has_tbl else "0")
        + f" FROM chunks_map WHERE rid IN ({ph})"
    )
    out: dict[int, dict[str, Any]] = {}
    for rid, pid, role, is_tbl in con.execute(sel, rids).fetchall():
        out[int(rid)] = {
            "parent_id": str(pid) if pid else None,
            "chunk_role": str(role or "standalone"),
            "is_table": bool(is_tbl),
        }
    return out


def _expand_parent_blocks(con: sqlite3.Connection, rows: list[dict]) -> tuple[list[dict], int]:
    """Small-to-Big：将命中子块合并还原至所属 parent_chunks 原表/整节，保真 Markdown 表格。"""
    if not rows or not _table_exists(con, "parent_chunks"):
        return rows, 0
    pids = [str(r["parent_id"]) for r in rows if r.get("parent_id")]
    if not pids:
        return rows, 0
    ph = ",".join("?" * len(set(pids)))
    pcols = _table_columns(con, "parent_chunks")
    has_tbl = "is_table" in pcols
    has_sec = "section_path" in pcols
    sel = (
        "SELECT parent_id, text, title, url, year, doc_type, "
        + ("is_table" if has_tbl else "0") + ", "
        + ("section_path" if has_sec else "''")
        + f" FROM parent_chunks WHERE parent_id IN ({ph})"
    )
    pmap = {str(r[0]): r for r in con.execute(sel, list(set(pids))).fetchall()}
    merged: list[dict] = []
    seen_pid: set[str] = set()
    expanded_cnt = 0
    for r in rows:
        pid = str(r.get("parent_id") or "")
        if pid and pid in pmap:
            if pid in seen_pid:
                continue
            seen_pid.add(pid)
            pr = pmap[pid]
            nr = dict(r)
            # q3_vec_rows / pkw_only 已是整篇父块正文，严禁把全文重复复制进 matched_child（JSON/缓存翻倍）
            if not r.get("parent_expanded"):
                nr["matched_child"] = r.get("text")
            nr["text"] = pr[1] or r.get("text")
            if pr[2]:
                nr["title"] = pr[2]
            if pr[3]:
                nr["url"] = pr[3]
            if pr[4] is not None:
                nr["year"] = pr[4]
            if pr[5]:
                nr["doc_type"] = pr[5]
            nr["is_table"] = bool(pr[6]) or bool(r.get("is_table"))
            if pr[7]:
                nr["section_path"] = pr[7]
            nr["parent_expanded"] = True
            expanded_cnt += 1
            merged.append(nr)
        else:
            merged.append(r)
    return merged, expanded_cnt


def _fts_stamp_for(db: Path) -> str:
    try:
        return f"fts:{Path(db).stat().st_mtime:.3f}"
    except OSError:
        return "fts:0.000"


def hybrid_search(
    school: str,
    query: str,
    limit: int = 4,
    year: int | None = None,
    db_path: Path | None = None,
    model_dir: Path | None = None,
    use_vector: bool = True,
    rerank: bool | None = None,
    rerank_mode: str | None = None,
    parent_expand: bool | None = None,
    stage1_k: int | None = None,
    top_n: int | None = None,
    allow_global: bool = False,
    _mh_internal: bool = False,
    _rag_conn: sqlite3.Connection | None = None,
    _pvec_override: dict[str, Any] | None = None,
    _generation_tag: str | None = None,
) -> dict:
    """混合检索主入口：词法 BM25/LIKE + 语义向量 + RRF + 可选 Rerank & Parent-Child 还原。"""
    school_s = (school or "").strip()
    use_rerank = rerank_enabled() if rerank is None else bool(rerank)
    r_mode = (rerank_mode if rerank_mode is not None else globals()["rerank_mode"]()) if use_rerank else "none"
    if use_rerank and r_mode == "none" and rerank_mode is None:
        r_mode = globals()["rerank_mode"]()
    use_parent = parent_expand_enabled() if parent_expand is None else bool(parent_expand)
    s1_k = int(stage1_k) if stage1_k is not None else rerank_stage1_k(use_rerank)
    r_top_n = int(top_n) if top_n is not None else rerank_top_n()

    out: dict[str, Any] = {
        "rows": [], "tool": "official_search", "school": school_s, "mode": "none",
        "rerank_mode": r_mode, "rerank_degraded": False, "rerank_ms": 0.0,
        "parent_expanded": 0, "stage1_k": s1_k,
    }
    db = Path(db_path) if db_path else resolve_official_fts_db()
    if (not school_s and not allow_global) or not (query or "").strip():
        out["note"] = "school/query 为空"
        return out
    if not db.exists():
        out.update(note=f"official index missing: {db.name}", error="index_missing")
        return out
    out["fts_stamp"] = _fts_stamp_for(db)
    out["vec_model"] = _MODEL_NAME

    lim = max(1, min(int(limit), 24))
    q_year, q_dtypes = _detect_query_intents(query)
    q_dtype = q_dtypes[0] if q_dtypes else None
    target_year = year or q_year
    vec_backend_env = (os.environ.get("KAUYAN_VEC_BACKEND") or "bge_small").strip().lower()
    pkw_on = os.environ.get("KAUYAN_PARENT_KW", "1") != "0"
    from .noise_tier import (
        RANKER_VERSION as _NOISE_RANKER_VER,
        classify_item_tier as _classify_noise_tier,
        noise_demote_enabled as _noise_demote_on,
        query_has_non_master_intent as _q_has_nm_intent,
        sort_key_with_tier as _tier_sort_key,
    )
    noise_demote = _noise_demote_on()
    _strict_pvec = _rag_conn is not None
    pvec_st = (
        _pvec_override
        if (_pvec_override is not None or _strict_pvec)
        else (_load_qwen3_parent_vecs() if vec_backend_env == "qwen3_parent_i8" else None)
    )
    pvec_stamp = pvec_st.get("mtime", 0.0) if pvec_st else 0.0
    cache_key: tuple | None = None
    if _rag_cache_enabled() and not _mh_internal:
        norm_q = " ".join(str(query or "").strip().split())
        # PR-02 FIX: 将 vec_backend/parent_vecs mtime/pkw/noise_demote/ranker_version 纳入 cache_key
        cache_key = (
            str(db), out["fts_stamp"], school_s, norm_q, lim, target_year,
            bool(use_vector), bool(use_rerank), r_mode, bool(use_parent),
            s1_k, r_top_n, bool(allow_global), vec_backend_env, pvec_stamp, pkw_on,
            noise_demote, _NOISE_RANKER_VER if noise_demote else "legacy",
            _generation_tag or "",
        )
        now_ts = time.monotonic()
        _, ttl_s = _rag_cache_limits()
        cached_val = None
        with _RAG_CACHE_LOCK:
            hit = _RAG_CACHE.get(cache_key)
            if hit is not None:
                exp_ts, val = hit
                if now_ts <= exp_ts:
                    _RAG_CACHE.move_to_end(cache_key)
                    _RAG_CACHE_STATS["hits"] += 1
                    cached_val = val
                else:
                    _RAG_CACHE.pop(cache_key, None)
                    _RAG_CACHE_STATS["misses"] += 1
            else:
                _RAG_CACHE_STATS["misses"] += 1
        if cached_val is not None:
            res = copy.deepcopy(cached_val)
            res["cache_hit"] = True
            return res
    # P0-2: 确定性多跳子查询拆分 + Round-Robin 双槽保底席位归并
    is_mh, sub_qs = _is_multihop_query(query)
    if is_mh and not _mh_internal and (use_parent or use_rerank) and lim >= 2 and school_s:
        sub_lim = max(2, min(8, (lim + len(sub_qs) - 1) // len(sub_qs) + 2))
        sub_top_n = max(4, min(8, r_top_n // len(sub_qs))) if use_rerank else r_top_n
        sub_results: list[list[dict[str, Any]]] = []
        sub_degraded = False
        sub_vec_degraded = False
        sub_rr_ms = 0.0

        def _run_sub(sq: str) -> dict[str, Any]:
            return hybrid_search(
                school_s, sq, limit=sub_lim, year=target_year, db_path=db,
                model_dir=model_dir, use_vector=use_vector, rerank=use_rerank,
                rerank_mode=rerank_mode, parent_expand=use_parent,
                stage1_k=min(s1_k, 24), top_n=sub_top_n,
                allow_global=allow_global, _mh_internal=True,
                _rag_conn=None,
                _pvec_override=_pvec_override,
                _generation_tag=_generation_tag,
            )

        if len(sub_qs) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(len(sub_qs), 3)) as _mh_pool:
                sub_outs = list(_mh_pool.map(_run_sub, sub_qs))
        else:
            sub_outs = [_run_sub(sub_qs[0])]
        for sr in sub_outs:
            sub_results.append(sr.get("rows") or [])
            sub_degraded = sub_degraded or bool(sr.get("rerank_degraded"))
            sub_vec_degraded = sub_vec_degraded or bool(sr.get("vec_degraded"))
            sub_rr_ms += float(sr.get("rerank_ms") or 0.0)
        merged_rows = _merge_multihop_round_robin(sub_results, lim)
        crag = grade_retrieval_relevance(merged_rows)
        for row_out in merged_rows:
            row_out["crag_grade"] = crag["crag_grade"]
        out.update(
            rows=merged_rows,
            mode="multihop_hybrid",
            multihop_split=True,
            multihop_subqueries=sub_qs,
            rerank_degraded=sub_degraded,
            vec_degraded=sub_vec_degraded,
            rerank_ms=round(sub_rr_ms, 1),
            crag_grade=crag["crag_grade"],
            needs_fallback=crag["needs_fallback"],
            cache_hit=False,
        )
        if vec_backend_env == "qwen3_parent_i8" and pvec_st:
            out["vec_backend"] = "qwen3_parent_i8"
            out["vec_model"] = str(pvec_st["meta"].get("model") or _MODEL_NAME)
        if cache_key is not None and not sub_degraded and not sub_vec_degraded:
            cap, ttl_s = _rag_cache_limits()
            with _RAG_CACHE_LOCK:
                _RAG_CACHE[cache_key] = (time.monotonic() + ttl_s, copy.deepcopy(out))
                _RAG_CACHE.move_to_end(cache_key)
                while len(_RAG_CACHE) > cap:
                    _RAG_CACHE.popitem(last=False)
                    _RAG_CACHE_STATS["evictions"] += 1
        return out
    global_mode = not bool(school_s)
    _oversample = noise_demote and not _q_has_nm_intent(query)
    lex_k = (
        min(64, max(s1_k, 16))
        if global_mode
        else (min(64, max(s1_k, lim * 3, 30)) if _oversample else s1_k)
    )
    vec_k = (
        min(80, max(s1_k, lim * 5, 50))
        if (global_mode and _oversample)
        else (min(80, max(s1_k, lim * 4, 40)) if _oversample else s1_k)
    )

    con = None
    _owns_con = _rag_conn is None
    try:
        con = _rag_conn if _rag_conn is not None else _connect_ro(db)
        try:
            lex = _lexical_candidates(
                con, school_s, query, top_k=lex_k, year=target_year, doc_type=q_dtype,
            )
            vec_rids = [int(x["rid"]) for x in lex if x.get("rid") is not None] if global_mode else None
            q3_vec_rows: list[dict[str, Any]] = []
            use_q3_backend = (
                use_vector
                and not global_mode
                and vec_backend_env == "qwen3_parent_i8"
            )
            vec_degraded = False
            if use_q3_backend:
                q3_vec_rows = _qwen3_parent_vec_candidates(
                    con, school_s, query, top_k=vec_k, year=target_year,
                    pvec_override=_pvec_override,
                    strict_override=_strict_pvec,
                )
                # PR-01 FIX: qwen3_parent_i8 故障时严禁静默懒加载旧 FastEmbed 防 OOM，直接降级 BM25 + parent_kw
                if not q3_vec_rows:
                    vec_degraded = True
                vec = []
                out["vec_backend"] = "qwen3_parent_i8"
                out["vec_degraded"] = vec_degraded
                if pvec_st and not vec_degraded:
                    out["vec_model"] = str(pvec_st["meta"].get("model") or _MODEL_NAME)
            elif global_mode and vec_backend_env == "qwen3_parent_i8":
                # F-005: global_mode 禁止回落旧 chunk_vecs + FastEmbed 懒加载（防 OOM，并解除 v13 删表阻断）
                vec = []
                out["vec_backend"] = "bm25_global"
                out["vec_degraded"] = False
            else:
                vec = (
                    _vector_candidates(
                        con, school_s, query, top_k=s1_k, model_dir=model_dir,
                        year=target_year, doc_type=q_dtype, restrict_rids=vec_rids,
                    )
                    if use_vector and (not global_mode or bool(vec_rids)) else []
                )
            pool_rids = sorted({int(x["rid"]) for x in (lex + vec) if x.get("rid") is not None})
            p_meta = _load_parent_mapping(con, pool_rids)
            has_parents_tbl = use_parent and _table_exists(con, "parent_chunks")
            pkw_rows = (
                _parent_keyword_candidates(
                    con, school_s, query, top_k=16, year=target_year, doc_type=q_dtype,
                )
                if (has_parents_tbl and school_s and os.environ.get("KAUYAN_PARENT_KW", "1") != "0")
                else []
            )
        finally:
            if _owns_con and not use_parent:
                _close_ro(con, db)
    except sqlite3.Error as e:
        if _owns_con and con is not None and use_parent:
            _close_ro(con, db)
        _log.warning("hybrid_search db error: %r", e)
        out.update(note=f"db error: {e}", error="index_unavailable")
        return out

    # 若需回表还原 parent_chunks，保持连接至合并后关闭
    def _release_con():
        if _owns_con and use_parent:
            try:
                _close_ro(con, db)
            except Exception:
                pass

    try:
        out["mode"] = "hybrid" if (vec or q3_vec_rows) else ("lexical" if lex else "none")
        pool: dict[int, dict] = {}
        for item in lex:
            rid = item["rid"]
            pool[rid] = dict(item)
        for item in vec:
            rid = item["rid"]
            if rid in pool:
                pool[rid]["vec_sim"] = item["vec_sim"]
                pool[rid]["vec_rank"] = item["vec_rank"]
            else:
                pool[rid] = dict(item)
        for rid, item in pool.items():
            pm = p_meta.get(rid)
            if pm:
                item.update(pm)

        # 合并 parent_chunks jieba 关键词直查结果（修复 F-04：线上未合入离线导出通道）
        existing_pids = {str(it.get("parent_id") or "") for it in pool.values() if it.get("parent_id")}
        pkw_by_pid = {str(pr["parent_id"]): pr for pr in pkw_rows if pr.get("parent_id")}
        for it in pool.values():
            pid = str(it.get("parent_id") or "")
            if pid and pid in pkw_by_pid:
                it["parent_kw_rank"] = pkw_by_pid[pid]["parent_kw_rank"]
                it["parent_kw_score"] = pkw_by_pid[pid]["parent_kw_score"]
        pkw_only: list[dict] = []
        for pr in pkw_rows:
            pid = str(pr["parent_id"])
            if pid not in existing_pids:
                existing_pids.add(pid)
                pkw_only.append(pr)

        # 合并 Qwen3/BGE-M3 parent_vecs 召回结果（按 parent_id 去重并入统一融合池）
        # BUGFIX: pkw_only 中的候选同样需要回填 vec_rank/vec_sim，否则命中 jieba_pkw 但未命中 BM25 的
        # Top-1 强语义文档会因 existing_pids 命中而走 else 分支被跳过，彻底丢失向量得分！
        pkw_only_by_pid: dict[str, dict] = {str(pr["parent_id"]): pr for pr in pkw_only if pr.get("parent_id")}
        for qv_row in q3_vec_rows:
            pid = str(qv_row.get("parent_id") or "")
            if not pid:
                continue
            if pid in pkw_by_pid:
                qv_row["parent_kw_rank"] = pkw_by_pid[pid]["parent_kw_rank"]
                qv_row["parent_kw_score"] = pkw_by_pid[pid]["parent_kw_score"]
            if pid not in existing_pids:
                existing_pids.add(pid)
                pkw_only.append(qv_row)
                pkw_only_by_pid[pid] = qv_row
            else:
                # PR-04 FIX: 同步更新所有同 parent_id 的子块候选（移除提前 break）
                for it in pool.values():
                    if str(it.get("parent_id") or "") == pid:
                        it["vec_sim"] = qv_row["vec_sim"]
                        it["vec_rank"] = qv_row["vec_rank"]
                        it["vec_backend"] = "qwen3_parent_i8"
                po_it = pkw_only_by_pid.get(pid)
                if po_it is not None:
                    po_it["vec_sim"] = qv_row["vec_sim"]
                    po_it["vec_rank"] = qv_row["vec_rank"]
                    po_it["vec_backend"] = "qwen3_parent_i8"

        _SPECIAL_PROG_RE = re.compile(r"(港澳台|强军|退役大学生士兵|士兵计划|退伍军人|退伍|退役|少干|少数民族骨干|单独考试)")
        q_special = bool(_SPECIAL_PROG_RE.search(query or ""))

        # 强双塔（qwen3_parent_i8，如 BGE-M3 / Qwen3-0.6B）启用校准 RRF 权重，避免旧弱模型 1:1 词法权重拖累语义排序；
        # 降级或使用旧 bge_small 时保持原权重不变以保证零回归。
        _strong_vec_rrf = bool(use_q3_backend and not vec_degraded and q3_vec_rows)
        _body_cache: dict[str, str] = {}

        def _load_full_parent_body(it: dict[str, Any]) -> str:
            pid = str(it.get("parent_id") or "")
            if not pid or not has_parents_tbl or con is None:
                return ""
            if pid in _body_cache:
                return _body_cache[pid]
            try:
                r = con.execute(
                    "SELECT text FROM parent_chunks WHERE parent_id=?", (pid,)
                ).fetchone()
                val = str(r[0] or "") if r else ""
            except sqlite3.Error:
                val = ""
            _body_cache[pid] = val
            return val

        scored: list[tuple[tuple[int, float] | float, dict]] = []
        for item in list(pool.values()) + pkw_only:
            s = 0.0
            if _strong_vec_rrf:
                if "vec_rank" in item:
                    s += 4.0 / (30.0 + item["vec_rank"])
                    s += 0.015 * max(0.0, float(item.get("vec_sim") or 0.0))
                if "lex_rank" in item:
                    s += 0.5 / (60.0 + item["lex_rank"])
                if "parent_kw_rank" in item:
                    s += 0.2 / (40.0 + item["parent_kw_rank"])
                # 强双塔下将规则加减分收敛为轻度 tie-breaker，防止 ±0.03 规则分压倒 Top-5 语义排名差（~0.015）
                ry = item.get("year")
                if target_year and ry:
                    s += 0.004 if int(ry) == int(target_year) else -0.004
                elif ry and not target_year:
                    s += 0.0005 * max(0, min(10, int(ry) - 2018))
                if q_dtype and item.get("doc_type") == q_dtype:
                    s += 0.002
                if not noise_demote:
                    _is_sp = bool(_SPECIAL_PROG_RE.search(
                        f"{item.get('title') or ''} {str(item.get('text') or '')[:160]}"))
                    if _is_sp and not q_special:
                        s -= 0.006
                u = str(item.get("url") or "").lower()
                if ".edu.cn" in u or "chsi.com.cn" in u:
                    s += 0.001
            else:
                if "lex_rank" in item:
                    s += 1.0 / (60.0 + item["lex_rank"])
                if "vec_rank" in item:
                    s += 1.15 / (60.0 + item["vec_rank"])
                    # 收敛 vec_sim 加分至 RRF 同量级（避免 0.25 线性项淹没 BM25 精确代码命中与击穿跳过阈值）
                    s += 0.015 * max(0.0, float(item.get("vec_sim") or 0.0))
                if "parent_kw_rank" in item:
                    s += 0.55 / (40.0 + item["parent_kw_rank"])
                ry = item.get("year")
                if target_year and ry:
                    if int(ry) == int(target_year):
                        s += 0.06
                    else:
                        s -= 0.03
                elif ry and not target_year:
                    s += 0.0015 * max(0, min(10, int(ry) - 2018))
                if q_dtype and item.get("doc_type") == q_dtype:
                    s += 0.03
                if target_year:
                    ty = re.findall(r"(20\d{2})", str(item.get("title") or ""))
                    if ty:
                        s += 0.02 if str(target_year) in ty else -0.02
                if not noise_demote:
                    _is_sp = bool(_SPECIAL_PROG_RE.search(
                        f"{item.get('title') or ''} {str(item.get('text') or '')[:160]}"))
                    if _is_sp:
                        s += 0.025 if q_special else -0.020
                elif q_special and _SPECIAL_PROG_RE.search(
                    f"{item.get('title') or ''} {str(item.get('text') or '')[:160]}"
                ):
                    s += 0.025
                u = str(item.get("url") or "").lower()
                if ".edu.cn" in u or "chsi.com.cn" in u:
                    s += 0.005
            item["score"] = round(s, 5)
            if noise_demote:
                nt, nrule = _classify_noise_tier(item, query, full_body_loader=_load_full_parent_body)
                item["_noise_tier"] = nt
                if nrule:
                    item["_noise_rule"] = nrule
                scored.append((_tier_sort_key(item, s, nt), item))
            else:
                scored.append((-s, item))

        # Year boost/penalty is already calibrated into `score` (light tie-breaker
        # under strong BGE-M3 RRF); hard year partitioning crushed evergreen policies.
        scored.sort(key=lambda x: x[0])

        # Rerank 前严禁按 url 早去重；仅限制同 parent_id 最多进 2 个子块避免冗余占位
        pre_pool: list[dict] = []
        pid_cnt: dict[str, int] = {}
        for _, item in scored:
            pid = str(item.get("parent_id") or "")
            if pid:
                if pid_cnt.get(pid, 0) >= 2:
                    continue
                pid_cnt[pid] = pid_cnt.get(pid, 0) + 1
            pre_pool.append(item)

        if use_rerank and r_mode != "none" and pre_pool:
            reranked, rmeta = _rerank_candidates(query, pre_pool, r_mode, r_top_n)
            out.update(rmeta)
            if noise_demote:
                reranked.sort(key=lambda it: (
                    int(it.get("_noise_tier", 0)),
                    0 if (it.get("blend_score") is not None or it.get("rerank_score") is not None) else 1,
                    -float(it.get("blend_score") if it.get("blend_score") is not None else (it.get("rerank_score") if it.get("rerank_score") is not None else it.get("score") or 0.0)),
                ))
            ordered_items = reranked
        else:
            ordered_items = pre_pool

        if use_parent and has_parents_tbl and ordered_items:
            ordered_items, exp_cnt = _expand_parent_blocks(con, ordered_items)
            out["parent_expanded"] = exp_cnt

        # 兼容性去重：关闭精排/父扩展且 limit<=4 时保持单 URL 最多 1 条（兼容旧单测）；
        # 大候选池导出/精排/父扩展时放宽，防止长 PDF 复试细则被误裁成 1 条。
        if use_rerank or use_parent or lim > 8:
            max_per_url = 8 if lim > 8 else 3
        else:
            max_per_url = 1
        url_cnt: dict[str, int] = {}
        seen_pid_final: set[str] = set()
        final_rows: list[dict] = []
        for item in ordered_items:
            pid = str(item.get("parent_id") or "")
            if pid and pid in seen_pid_final:
                continue
            u = str(item.get("url") or "")
            if u and url_cnt.get(u, 0) >= max_per_url:
                continue
            if u:
                url_cnt[u] = url_cnt.get(u, 0) + 1
            if pid:
                seen_pid_final.add(pid)
            row_out: dict[str, Any] = {
                "rid": item.get("rid"),
                "url": item["url"],
                "title": item["title"],
                "text": item["text"],
                "school": item.get("school") or school_s,
                "year": item.get("year"),
                "doc_type": item.get("doc_type"),
                "score": item["score"],
            }
            for opt_k in ("rerank_score", "parent_id", "matched_child", "is_table",
                          "section_path", "parent_expanded", "vec_sim", "vec_backend"):
                if item.get(opt_k) is not None:
                    row_out[opt_k] = item[opt_k]
            final_rows.append(row_out)
            if len(final_rows) >= lim:
                break
        crag = grade_retrieval_relevance(final_rows)
        for row_out in final_rows:
            row_out["crag_grade"] = crag["crag_grade"]
        out["rows"] = final_rows
        out["crag_grade"] = crag["crag_grade"]
        out["needs_fallback"] = crag["needs_fallback"]
        # Shadow telemetry (additive, zero PII): persist raw top scores for CRAG recalibration
        rr_vals = [float(r["rerank_score"]) for r in final_rows if r.get("rerank_score") is not None]
        vs_vals = [float(r["vec_sim"]) for r in final_rows[:3] if r.get("vec_sim") is not None]
        out["rerank_score_top1"] = round(rr_vals[0], 5) if rr_vals else None
        out["rerank_score_top2"] = round(rr_vals[1], 5) if len(rr_vals) >= 2 else None
        out["vec_sim_top1"] = round(max(vs_vals), 5) if vs_vals else None
        # Conservative shadow tier (does NOT alter live routing/needs_fallback)
        if rr_vals:
            s1 = rr_vals[0]
            out["crag_grade_shadow"] = "high" if s1 >= 0.90 else ("medium" if s1 >= 0.50 else "low")
        elif vs_vals:
            v1 = max(vs_vals)
            out["crag_grade_shadow"] = "high" if v1 >= 0.72 else ("medium" if v1 >= 0.62 else "low")
        else:
            out["crag_grade_shadow"] = crag["crag_grade"]
        out["cache_hit"] = False
        # PR-02 FIX: 严禁将向量/精排降级结果写入 6 小时长期缓存
        if cache_key is not None and "error" not in out and not out.get("vec_degraded") and not out.get("rerank_degraded"):
            cap, ttl_s = _rag_cache_limits()
            frozen = copy.deepcopy(out)
            with _RAG_CACHE_LOCK:
                _RAG_CACHE[cache_key] = (time.monotonic() + ttl_s, frozen)
                _RAG_CACHE.move_to_end(cache_key)
                while len(_RAG_CACHE) > cap:
                    _RAG_CACHE.popitem(last=False)
                    _RAG_CACHE_STATS["evictions"] += 1
        return out
    finally:
        _release_con()


# ---------- 单进程 Sidecar 服务与客户端（长连接池 + 轻熔断） ----------

_SIDECAR_HTTP_LOCK = threading.Lock()
_SIDECAR_HTTP_CLIENTS: dict[str, Any] = {}
_SIDECAR_CB_STATE: dict[str, list[float]] = {}  # base -> [consec_fails, open_until]


def _get_sidecar_client(base: str):
    import httpx

    with _SIDECAR_HTTP_LOCK:
        cli = _SIDECAR_HTTP_CLIENTS.get(base)
        if cli is not None and not getattr(cli, "is_closed", False):
            return cli
        limits = httpx.Limits(max_keepalive_connections=8, max_connections=16, keepalive_expiry=30.0)
        if base.startswith("unix://"):
            sock = base[len("unix://"):]
            cli = httpx.Client(transport=httpx.HTTPTransport(uds=sock), limits=limits, trust_env=False)
        else:
            cli = httpx.Client(limits=limits, trust_env=False)
        if len(_SIDECAR_HTTP_CLIENTS) > 8:
            for k, old in list(_SIDECAR_HTTP_CLIENTS.items())[:4]:
                try:
                    old.close()
                except Exception:
                    pass
                _SIDECAR_HTTP_CLIENTS.pop(k, None)
        _SIDECAR_HTTP_CLIENTS[base] = cli
        return cli


def query_sidecar(
    sidecar_url: str,
    school: str,
    query: str,
    limit: int = 4,
    year: int | None = None,
    timeout: float | None = None,
    *,
    rerank: bool | None = None,
    rerank_mode: str | None = None,
    parent_expand: bool | None = None,
    stage1_k: int | None = None,
    top_n: int | None = None,
    allow_global: bool = False,
) -> dict | None:
    """请求单进程 Sidecar 服务；复用长连接池+轻熔断，超时/不可达返回 None 安全降级。"""
    base = (sidecar_url or "").strip().rstrip("/")
    if not base:
        return None
    now = time.monotonic()
    with _SIDECAR_HTTP_LOCK:
        cb = _SIDECAR_CB_STATE.get(base)
        if cb and now < cb[1]:
            return None
    use_rerank = rerank_enabled() if rerank is None else bool(rerank)
    if timeout is None:
        raw_env = (os.environ.get("KAUYAN_RAG_TIMEOUT") or "").strip()
        is_q3 = (os.environ.get("KAUYAN_VEC_BACKEND") or "").strip().lower() == "qwen3_parent_i8"
        try:
            # PR-03 FIX: qwen3_parent_i8 默认放宽至 2.5s，防止 p95=721ms 与多跳串行误触 Sidecar 熔断
            timeout = float(raw_env) if raw_env else (2.8 if use_rerank else (2.5 if is_q3 else 0.8))
        except (TypeError, ValueError):
            timeout = 2.8 if use_rerank else (2.5 if is_q3 else 0.8)

    payload: dict[str, Any] = {
        "school": school,
        "query": query,
        "limit": limit,
        "year": year,
        "rerank": use_rerank,
        "rerank_mode": (rerank_mode if rerank_mode is not None else globals()["rerank_mode"]()) if use_rerank else "none",
        "parent_expand": parent_expand_enabled() if parent_expand is None else bool(parent_expand),
        "stage1_k": int(stage1_k) if stage1_k is not None else rerank_stage1_k(use_rerank),
        "top_n": int(top_n) if top_n is not None else rerank_top_n(),
        "allow_global": bool(allow_global),
    }
    try:
        cli = _get_sidecar_client(base)
        post_url = "http://localhost/search" if base.startswith("unix://") else f"{base}/search"
        _hdrs = {}
        try:
            from .. import otel_lite as _otel
            _tp = _otel.current_traceparent()
            if _tp:
                _hdrs["traceparent"] = _tp
        except Exception:
            pass
        resp = cli.post(post_url, json=payload, timeout=timeout, headers=_hdrs or None)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and "rows" in data:
                with _SIDECAR_HTTP_LOCK:
                    _SIDECAR_CB_STATE.pop(base, None)
                return data
    except Exception as e:
        _log.debug("rag sidecar unreachable (%s): %r", base, e)
        with _SIDECAR_HTTP_LOCK:
            st = _SIDECAR_CB_STATE.setdefault(base, [0.0, 0.0])
            st[0] += 1.0
            if st[0] >= 3.0:
                st[1] = time.monotonic() + 15.0
                st[0] = 0.0
    return None


from fastapi import Request as _FastAPIRequest  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402


class _SearchReq(BaseModel):
    school: str = ""
    query: str = ""
    limit: int = Field(default=4, ge=1, le=24)
    year: int | None = None
    rerank: bool | None = None
    rerank_mode: str | None = None
    parent_expand: bool | None = None
    stage1_k: int | None = Field(default=None, ge=1, le=100)
    top_n: int | None = Field(default=None, ge=1, le=64)
    allow_global: bool = False


class _EmbedReq(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)
    dim: int | None = Field(default=None, ge=64, le=2048)
    instruct: str | None = Field(default="", max_length=400)


class _ReloadReq(BaseModel):
    fts_path: str | None = None
    vec_dir: str | None = None
    rev_id: str | None = None
    smoke_school: str = "清华大学"
    smoke_query: str = "计算机"
    min_smoke_rows: int = Field(default=1, ge=0, le=10)


def create_rag_app(db_path: Path | None = None, model_dir: Path | None = None):
    """创建单进程 Sidecar FastAPI 应用（供 `--workers 1` 运行，支持 D5 原子热重载）。"""
    import asyncio
    from contextlib import asynccontextmanager
    import psutil
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from . import rag_state as _rstate

    init_db = Path(db_path) if db_path else resolve_official_fts_db(_DEFAULT_FTS_DB)
    mdir = Path(model_dir) if model_dir else _DEFAULT_MODEL_DIR
    is_q3_mode = (os.environ.get("KAUYAN_VEC_BACKEND") or "").strip().lower() == "qwen3_parent_i8"
    init_vec_dir = (
        Path(os.environ.get("KAUYAN_PARENT_VEC_DIR") or (_PROJECT_ROOT / "data" / "parent_vecs_qwen3_512_i8"))
        if is_q3_mode
        else None
    )

    if is_q3_mode:
        init_vec_state = _rstate.load_vec_bundle(init_vec_dir)
    elif model_dir is None:
        init_vec_state = None
        get_embedder()
    else:
        init_vec_state = None

    from ..config import data_root_dir as _data_root_dir
    allowed_reload_roots: list[Path] = [_data_root_dir() / "rag_releases"]
    if db_path is not None:
        if init_db.parent.parent.name == "rag_releases":
            allowed_reload_roots.append(init_db.parent.parent)
        else:
            allowed_reload_roots.append(init_db.parent)

    initial_state = _rstate.RagState(
        generation=1,
        db_path=init_db,
        vec_dir=init_vec_dir,
        vec_state=init_vec_state,
    )
    reload_lock = threading.Lock()
    retired_states: list[_rstate.RagState] = []
    retired_lock = threading.Lock()
    gen_counter = [1]

    def _prune_retired() -> tuple[int, int]:
        with retired_lock:
            still_open: list[_rstate.RagState] = []
            closed_now = 0
            for st in retired_states:
                info = st.stats()
                if not info["close_done"]:
                    still_open.append(st)
                else:
                    closed_now += int(info["closed_conns"])
            retired_states[:] = still_open
            return len(still_open), closed_now

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        try:
            yield
        finally:
            cur: _rstate.RagState | None = getattr(_app.state, "rag", None)
            if cur is not None:
                cur.retire()
            with retired_lock:
                for st in list(retired_states):
                    st.retire()
                retired_states.clear()

    app = FastAPI(title="kaoyan-rag-sidecar", version="1.3.0", lifespan=_lifespan)
    app.state.rag = initial_state

    @app.get("/healthz")
    def healthz():
        rss_mb = round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 1)
        with _rstate.hold_current_state(app) as state:
            pv_st = state.vec_status() if is_q3_mode else qwen3_parent_vecs_status()
            emb_ready = (_EMB_SINGLETON["inst"] is not None) or (is_q3_mode and bool(pv_st.get("ready")))
            eff_model = str(pv_st.get("model") or _MODEL_NAME) if (is_q3_mode and pv_st.get("ready")) else _MODEL_NAME
            st_stats = state.stats()
            pending_retired, _ = _prune_retired()
            return {
                "status": "ok",
                "model": eff_model,
                "embedder_ready": emb_ready,
                "vec_backend": "qwen3_parent_i8" if is_q3_mode else "bge_small",
                "rerank_mode": rerank_mode(),
                "db_exists": state.db_path.exists(),
                "fts_path": str(state.db_path),
                "fts_stamp": state.fts_stamp,
                "vec_dir": str(state.vec_dir) if state.vec_dir else None,
                "rev_id": state.rev_id,
                "generation": state.generation,
                "rag_active_refs": st_stats["refcount"],
                "retired_pending_close": pending_retired,
                "rag_cache": get_rag_cache_stats(),
                "vec_cache": get_vec_cache_stats(),
                "qemb_cache": get_qemb_cache_stats(),
                "parent_vecs": pv_st,
                "rss_mb": rss_mb,
            }

    @app.post("/search")
    def search(req: _SearchReq, request: _FastAPIRequest):
        # 服务端 KY_RERANK 为权威上限：当 Sidecar 未启用精排时（如纯 BGE-M3 部署），忽略客户端强塞的 rerank=True 防误加载 1.1GB ONNX OOM
        from .. import otel_lite as _otel
        _tp_tid, _tp_parent, _tp_flags = _otel.new_trace_context(request.headers.get("traceparent"))
        srv_rerank = rerank_enabled()
        eff_rerank = bool(req.rerank and srv_rerank) if req.rerank is not None else srv_rerank
        eff_rmode = req.rerank_mode if eff_rerank else "none"
        eff_s1k = min(req.stage1_k, rerank_stage1_k(False)) if (not eff_rerank and req.stage1_k is not None) else req.stage1_k
        with _otel.span("rag.search", trace_id=_tp_tid, parent_span_id=_tp_parent,
                        attrs={"service.name": "kaoyan-rag", "component": "rag_sidecar", "route": "/search"}) as _sctx:
            with _rstate.hold_current_state(app) as state:
                res = hybrid_search(
                    req.school,
                    req.query,
                    limit=req.limit,
                    year=req.year,
                    db_path=state.db_path,
                    model_dir=mdir,
                    use_vector=True,
                    rerank=eff_rerank,
                    rerank_mode=eff_rmode,
                    parent_expand=req.parent_expand,
                    stage1_k=eff_s1k,
                    top_n=req.top_n,
                    allow_global=req.allow_global,
                    _rag_conn=state.get_conn(),
                    _pvec_override=state.vec_state if is_q3_mode else None,
                    _generation_tag=f"{state.generation}:{state.rev_id}",
                )
                res["rag_rev"] = state.rev_id
                res["rag_generation"] = state.generation
                if isinstance(res.get("timing_ms"), dict):
                    tm = res["timing_ms"]
                    if isinstance(tm.get("fts_ms"), (int, float)):
                        _sctx["attrs"]["ky.fts_ms"] = float(tm["fts_ms"])
                    if isinstance(tm.get("embed_ms"), (int, float)):
                        _sctx["attrs"]["ky.emb_ms"] = float(tm["embed_ms"])
                    if isinstance(tm.get("vec_ms"), (int, float)):
                        _sctx["attrs"]["ky.vec_ms"] = float(tm["vec_ms"])
                if res.get("crag_grade"):
                    _sctx["attrs"]["ky.crag.band"] = str(res["crag_grade"])
                return res

    @app.post("/internal/reload")
    async def internal_reload(request: _FastAPIRequest):
        ok_auth, status_code, auth_msg = _rstate.verify_reload_request(request)
        if not ok_auth:
            return JSONResponse(status_code=status_code, content={"status": "error", "error": auth_msg})
        try:
            body_raw = await request.json()
        except Exception:
            body_raw = {}
        req = _ReloadReq(**(body_raw if isinstance(body_raw, dict) else {}))

        if not reload_lock.acquire(blocking=False):
            return JSONResponse(status_code=409, content={"status": "busy", "error": "reload_in_progress"})
        t0 = time.monotonic()
        try:
            def _do_reload() -> dict[str, Any]:
                target_db = Path(req.fts_path) if (req.fts_path and req.fts_path.strip()) else resolve_official_fts_db(db_path)
                if not _rstate.is_path_within(target_db, allowed_reload_roots):
                    raise PermissionError(f"fts_path outside allowed rag_releases roots: {target_db}")
                target_vec: Path | None = None
                if is_q3_mode:
                    if req.vec_dir and req.vec_dir.strip():
                        target_vec = Path(req.vec_dir)
                    else:
                        env_v = (os.environ.get("KAUYAN_PARENT_VEC_DIR") or "").strip()
                        if not env_v:
                            raise ValueError("vec_dir is required in qwen3_parent_i8 mode")
                        target_vec = Path(env_v)
                    if not _rstate.is_path_within(target_vec, allowed_reload_roots):
                        raise PermissionError(f"vec_dir outside allowed rag_releases roots: {target_vec}")
                next_gen = gen_counter[0] + 1

                def _smoke(cand_state: _rstate.RagState, smoke_con: sqlite3.Connection) -> dict[str, Any]:
                    out_s = hybrid_search(
                        req.smoke_school,
                        req.smoke_query,
                        limit=max(1, req.min_smoke_rows),
                        db_path=cand_state.db_path,
                        model_dir=mdir,
                        use_vector=is_q3_mode,
                        rerank=False,
                        parent_expand=False,
                        _rag_conn=smoke_con,
                        _pvec_override=cand_state.vec_state if is_q3_mode else None,
                        _generation_tag=f"smoke:{cand_state.generation}:{cand_state.rev_id}",
                    )
                    if out_s.get("error"):
                        return out_s
                    if req.min_smoke_rows > 0 and len(out_s.get("rows") or []) < req.min_smoke_rows:
                        return {"error": f"smoke_rows_below_min({len(out_s.get('rows') or [])}<{req.min_smoke_rows})"}
                    return out_s

                new_state = _rstate.build_rag_state(
                    generation=next_gen,
                    db_path=target_db,
                    vec_dir=target_vec,
                    is_q3_mode=is_q3_mode,
                    rev_id=req.rev_id,
                    smoke_fn=_smoke,
                )
                old_state: _rstate.RagState = app.state.rag
                # Atomic Python reference swap
                app.state.rag = new_state
                gen_counter[0] = next_gen
                closed_imm, closed_cnt = old_state.retire()
                if not closed_imm:
                    with retired_lock:
                        retired_states.append(old_state)
                pending_retired, _ = _prune_retired()
                return {
                    "status": "ok",
                    "rev_id": new_state.rev_id,
                    "generation": new_state.generation,
                    "prev_generation": old_state.generation,
                    "prev_rev_id": old_state.rev_id,
                    "fts_path": str(new_state.db_path),
                    "fts_stamp": new_state.fts_stamp,
                    "vec_dir": str(new_state.vec_dir) if new_state.vec_dir else None,
                    "parent_vecs": new_state.vec_status(),
                    "old_retired_closed": closed_imm,
                    "old_closed_conns": closed_cnt,
                    "retired_pending_close": pending_retired,
                    "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }

            result = await asyncio.to_thread(_do_reload)
            return result
        except PermissionError as exc:
            return JSONResponse(status_code=403, content={"status": "error", "error": str(exc)})
        except FileNotFoundError as exc:
            return JSONResponse(status_code=404, content={"status": "error", "error": str(exc)})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"status": "error", "error": str(exc)})
        except Exception as exc:
            _log.warning("rag internal reload failed: %r", exc)
            return JSONResponse(status_code=500, content={"status": "error", "error": str(exc)})
        finally:
            reload_lock.release()

    @app.post("/embed")
    def embed_one(req: _EmbedReq):
        """复用 Sidecar 现有 embedding 后端（零 API worker 内存增量），不可用时返回 HTTP 503（F-P1-03）。"""
        from fastapi.responses import JSONResponse

        txt = (req.text or "").strip()
        if not txt:
            return JSONResponse(status_code=400, content={"embedding": [], "dim": 0, "model": "none"})
        if is_q3_mode:
            with _rstate.hold_current_state(app) as state:
                pv_st = state.vec_status()
            pv_dim = int(req.dim or pv_st.get("dim") or 1024)
            v = _encode_qwen3_query(txt, dim=pv_dim, instruct=req.instruct or "")
            if v is None:
                return JSONResponse(
                    status_code=503,
                    content={"embedding": [], "dim": 0, "model": str(pv_st.get("model") or "unavailable")},
                )
            return {
                "embedding": [round(float(x), 6) for x in v.tolist()],
                "dim": int(v.shape[0]),
                "model": str(pv_st.get("model") or "qwen3_parent_i8"),
            }
        arr = embed_texts([txt], model_dir=mdir)
        if arr is None or arr.shape[0] == 0:
            return JSONResponse(status_code=503, content={"embedding": [], "dim": 0, "model": "unavailable"})
        v = arr[0]
        return {
            "embedding": [round(float(x), 6) for x in v.tolist()],
            "dim": int(v.shape[0]),
            "model": str(_MODEL_NAME),
        }

    return app
