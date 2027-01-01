# -*- coding: utf-8 -*-
"""Phase 3 记忆增强核心（零新外部服务，纯 SQLite + FTS5 + jieba + 可选向量 BLOB + RRF）。

吸收自业界最佳实践：
- LangMem：Profile（单值确定性 slot_key 覆写）vs Collection（事件追加）分离；
- Graphiti/Zep：Bi-temporal 双时态（valid_from / valid_to，改口不抹历史）；
- Mem0：user_memory_history 变更审计链（ADD / UPDATE / SUPERSEDE / REVOKE / RESTORE）；
- Hindsight：Fact / Opinion 置信度分档（confidence: 1.0 / 0.8 / 0.55）；
- Letta：按需情景回忆门控（needs_episodic_recall），避免把历史长尾塞进静态 KV 前缀。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import struct
import threading
from datetime import datetime, timezone
from typing import Any, Callable

_log = logging.getLogger(__name__)

_RRF_K = 60.0

_SINGLETON_SLOT_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("pref.target_score", re.compile(r"目标分|目标\s*\d{3}|总分目标")),
    ("pref.school_type", re.compile(r"公办|民办|私立|非公办")),
    ("profile.budget", re.compile(r"预算|学费")),
    ("profile.region", re.compile(r"长三角|珠三角|江浙沪|京津冀|南方|北方|省内|东北|西北|西南|华东|华南|华北|华中|一线城市|新一线")),
    ("profile.math", re.compile(r"数学[一二三]|数[一二三]|(?<!\d)30[123](?!\d)")),
    ("profile.english_exam", re.compile(r"英语[一二]|英[一二]|(?<!\d)20[14](?!\d)")),
    ("profile.english_level", re.compile(r"英语基础|六级|四级|cet[- ]?[46]", re.IGNORECASE)),
    ("profile.cs408", re.compile(r"(?<!\d)408(?!\d)|自命题")),
    ("profile.undergrad", re.compile(r"双非|一本|二本|普通本科|(?:985|211)(?:本科|应届|毕业|生)")),
    ("profile.cross_major", re.compile(r"跨考|本专业|科班")),
    ("profile.attempt", re.compile(r"一战|二战|三战|在职|应届")),
]

_HIGH_CONF_RE = re.compile(
    r"(?:决定|一定|只考虑|不考|放弃|排除|取消|撤回|不再看|我是|双非|一战|二战|三战|在职|"
    r"数学[一二三]|数[一二三]|英语[一二]|\b408\b|改考|改为|改成|目标分)"
)
_SOFT_CONF_RE = re.compile(r"(?:倾向|可能|偏向|大概|观望|感觉|先看看|暂定|考虑一下)")

_RECALL_CUE_RE = re.compile(
    r"(?:上次|之前|上回|以前|查过|对比过|推荐过|我说过|我提过|上个月|上周|"
    r"历史记录|回顾|记得吗|记录里|放弃过?|改口|不再看|排除过|撤回过)"
)

_FTS_PUNCT_RE = re.compile(
    r'["\'(){}\[\]^~:;*+\-\\/<>\|=!?@#%&,_，。？！、；：“”‘’（）《》【】—…·\s]+'
)
_FTS_KEEP_NUM_RE = re.compile(r"^(?:\d{3}|\d{4}|\d{6})$")
_FTS_STOPWORDS = frozenset({
    # 单字虚词/代词
    "我", "你", "他", "她", "它", "的", "了", "吗", "呢", "啊", "吧", "呀", "嘛", "是", "在", "有",
    "就", "都", "也", "还", "很", "太", "和", "与", "及", "或", "但", "而", "被", "把", "给", "从",
    "到", "对", "为", "以", "之", "这", "那", "个", "些", "里", "上", "下", "中", "来", "去", "要",
    "会", "能", "想", "看", "问", "说", "过", "着", "地", "得", "再", "又", "不", "没", "无", "可",
    # 高频口语/考研通用停用词
    "上次", "之前", "上回", "以前", "刚才", "刚刚", "最近", "我想", "我要", "请问", "一下",
    "怎么", "怎么样", "怎样", "可以", "多少", "什么", "还是", "时候", "知道", "告诉", "帮我",
    "能否", "是否", "这个", "那个", "哪个", "哪些", "看看", "报考", "考研", "学校", "大学",
    "专业", "如果", "因为", "所以", "现在", "今年", "我们", "你们", "他们", "自己", "如何",
    "请问一下", "这边", "那边", "一下吗", "一个", "一些", "感觉", "觉得", "应该", "可能",
    "大概", "目前", "比较", "有点", "关于", "有关", "方面", "情况", "问题", "结论", "结果",
    "记录", "记得", "提过", "说过", "查过", "问过",
})
_FTS_RESERVED = frozenset({"AND", "OR", "NOT", "NEAR"})

_JIEBA = None
_JIEBA_TRIED = False
_JIEBA_LOCK = threading.Lock()


def _get_jieba():
    global _JIEBA, _JIEBA_TRIED
    if not _JIEBA_TRIED:
        with _JIEBA_LOCK:
            if not _JIEBA_TRIED:
                try:
                    import jieba  # type: ignore
                    jieba.setLogLevel(40)
                    _JIEBA = jieba
                except Exception:
                    _JIEBA = None
                finally:
                    _JIEBA_TRIED = True
    return _JIEBA


def _bump_mem_err(stage: str, outcome: str) -> None:
    try:
        from . import audit as _audit
        _audit.bump(stage, outcome)
    except Exception:
        pass


def _ts_epoch(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return 0.0


def table_exists(con: sqlite3.Connection, name: str) -> bool:
    try:
        return con.execute(
            "SELECT 1 FROM sqlite_master WHERE name=? LIMIT 1", (name,)
        ).fetchone() is not None
    except sqlite3.Error:
        return False


def user_memory_cols(con: sqlite3.Connection) -> set[str]:
    try:
        return {str(r[1]) for r in con.execute("PRAGMA table_info(user_memory)").fetchall()}
    except sqlite3.Error:
        return set()


def is_singleton_slot(slot_key: str | None) -> bool:
    return bool(slot_key and (slot_key.startswith("profile.") or slot_key.startswith("pref.")))


def matched_singleton_slots(text: str) -> list[str]:
    """返回文本命中的全部单值画像槽位（用于防止复合事实被单一规则误覆写）。"""
    t = str(text or "")
    if not t:
        return []
    return [key for key, pat in _SINGLETON_SLOT_RULES if pat.search(t)]


def infer_slot_key(
    text: str,
    meta: dict[str, Any] | None = None,
    *,
    fallback_school: str | None = None,
) -> str | None:
    """推断结构化 slot_key：学校状态用 school.<norm>，单值原子画像用 profile.*/pref.*。

    多维度保护（F-P1-01）：若单条事实同时命中 ≥2 个不同 singleton 维度，返回 None，
    避免复合画像被单值规则整行 SUPERSEDE 误删。
    """
    m = meta or {}
    school = str(m.get("school") or fallback_school or "").strip()
    if school:
        return f"school.{school}"
    slots = matched_singleton_slots(text)
    if len(slots) == 1:
        return slots[0]
    return None


def should_supersede_school_fact(
    old_meta: dict[str, Any] | None,
    new_meta: dict[str, Any] | None,
    old_pol: int,
    new_pol: int,
) -> bool:
    """同校极性反转覆写判定（F-P1-02）：当新旧双方均带 major_code 且不同时禁止跨专业互杀。"""
    if old_pol == new_pol:
        return False
    old_mj = str((old_meta or {}).get("major_code") or "").strip()
    new_mj = str((new_meta or {}).get("major_code") or "").strip()
    if old_mj and new_mj and old_mj != new_mj:
        return False
    return True


def infer_confidence(text: str, user_text: str | None = None, polarity: int = 1) -> float:
    """Hindsight 风格置信度分档：明确陈述/否定 1.0，常规偏好 0.8，试探倾向 0.55。"""
    src = f"{user_text or ''} {text or ''}"
    if polarity == -1 or _HIGH_CONF_RE.search(src):
        return 1.0
    if _SOFT_CONF_RE.search(src):
        return 0.55
    return 0.8


def needs_episodic_recall(question: str) -> bool:
    """Letta 风格按需情景回忆门控：只在用户显式提及过去/上次时触发，不污染静态前缀。"""
    return bool(_RECALL_CUE_RE.search(str(question or "")))


def _is_valid_fts_tok(t: str) -> bool:
    if not t or t in _FTS_STOPWORDS or t.upper() in _FTS_RESERVED:
        return False
    if _FTS_KEEP_NUM_RE.match(t):
        return True
    if len(t) < 2:
        return False
    return True


def tokenize_zh(text: str, *, filter_stopwords: bool = True) -> str:
    """jieba 搜索引擎分词 → 空白分隔 token 串（过滤中文标点/停用词/FTS5 保留字）。"""
    clean = _FTS_PUNCT_RE.sub(" ", str(text or "")).strip()
    if not clean:
        return ""
    jb = _get_jieba()
    toks: list[str] = []
    if jb is not None:
        toks = [t.strip().lower() for t in jb.cut_for_search(clean) if t.strip()]
    else:
        for seg in clean.lower().split():
            toks.append(seg)
            if len(seg) >= 2 and re.search(r"[\u4e00-\u9fff]", seg):
                toks.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    # 始终保留文本中显式的 3/4/6 位考研数字码（防止分词器吞并如 081200/408/301）
    for num in re.findall(r"(?<!\d)(?:\d{6}|\d{4}|408|30[123]|20[14]|199|396)(?!\d)", clean):
        toks.append(num)
    seen: set[str] = set()
    out: list[str] = []
    for t in toks:
        t = _FTS_PUNCT_RE.sub("", t).strip()
        if not t or t in seen:
            continue
        if filter_stopwords and not _is_valid_fts_tok(t):
            continue
        seen.add(t)
        out.append(t)
    return " ".join(out)


def _fts_match_query_from_tokens(toks: list[str]) -> str:
    safe = [t for t in toks if _is_valid_fts_tok(t)][:12]
    if not safe:
        return ""
    return " OR ".join(f'"{t}"' for t in safe)


def record_history(
    con: sqlite3.Connection,
    *,
    mem_id: str,
    owner: str,
    op: str,
    old_text: str | None = None,
    new_text: str | None = None,
    old_meta: str | None = None,
    new_meta: str | None = None,
    src_thread: str | None = None,
    created_at: str,
    has_table: bool | None = None,
) -> bool:
    if has_table is None:
        has_table = table_exists(con, "user_memory_history")
    if not has_table:
        return False
    try:
        con.execute(
            "INSERT INTO user_memory_history"
            "(mem_id, owner, op, old_text, new_text, old_meta, new_meta, src_thread, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (mem_id, owner, op, old_text, new_text, old_meta, new_meta, src_thread, created_at),
        )
        return True
    except sqlite3.Error as e:
        _log.warning("memory history write failed op=%s mem_id=%s: %s", op, mem_id, e)
        _bump_mem_err("memory_history", "sqlite_error")
        return False


def get_memory_history(
    con: sqlite3.Connection, owner: str, mem_id: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    if not table_exists(con, "user_memory_history"):
        return []
    rows = con.execute(
        "SELECT id, op, old_text, new_text, old_meta, new_meta, src_thread, created_at"
        " FROM user_memory_history"
        " WHERE owner=? AND mem_id=?"
        " ORDER BY id DESC LIMIT ?",
        (owner, mem_id, max(1, min(100, int(limit)))),
    ).fetchall()
    return [
        {
            "id": int(r[0]),
            "op": r[1],
            "old_text": r[2],
            "new_text": r[3],
            "old_meta": r[4],
            "new_meta": r[5],
            "src_thread": r[6],
            "created_at": r[7],
        }
        for r in rows
    ]


def index_memory_fts(
    con: sqlite3.Connection,
    *,
    mem_id: str,
    owner: str,
    kind: str,
    text: str,
    has_table: bool | None = None,
) -> bool:
    if has_table is None:
        has_table = table_exists(con, "user_memory_fts")
    if not has_table:
        return False
    toks = tokenize_zh(text)
    if not toks:
        return False
    try:
        con.execute("DELETE FROM user_memory_fts WHERE mem_id=?", (mem_id,))
        con.execute(
            "INSERT INTO user_memory_fts(mem_id, owner, kind, tokens) VALUES(?,?,?,?)",
            (mem_id, owner, kind, toks),
        )
        return True
    except sqlite3.Error as e:
        _log.warning("memory fts index failed mem_id=%s: %s", mem_id, e)
        _bump_mem_err("memory_fts", "sqlite_error")
        return False


def remove_memory_fts(
    con: sqlite3.Connection, mem_id: str, *, has_table: bool | None = None
) -> bool:
    if has_table is None:
        has_table = table_exists(con, "user_memory_fts")
    if not has_table:
        return False
    try:
        con.execute("DELETE FROM user_memory_fts WHERE mem_id=?", (mem_id,))
        return True
    except sqlite3.Error as e:
        _log.warning("memory fts remove failed mem_id=%s: %s", mem_id, e)
        _bump_mem_err("memory_fts", "sqlite_error")
        return False


def remove_memory_artifacts(
    con: sqlite3.Connection,
    mem_ids: list[str] | tuple[str, ...],
    *,
    remove_fts: bool = True,
    remove_vec: bool = True,
) -> None:
    """批量清理指定 mem_id 对应的 FTS5 / 向量表派生行（F-P0-02）。"""
    ids = [str(i) for i in mem_ids if i]
    if not ids:
        return
    ph = ",".join("?" * len(ids))
    if remove_fts and table_exists(con, "user_memory_fts"):
        try:
            con.execute(f"DELETE FROM user_memory_fts WHERE mem_id IN ({ph})", ids)
        except sqlite3.Error as e:
            _log.warning("memory fts batch remove failed n=%d: %s", len(ids), e)
            _bump_mem_err("memory_fts", "sqlite_error")
    if remove_vec and table_exists(con, "user_memory_vec"):
        try:
            con.execute(f"DELETE FROM user_memory_vec WHERE mem_id IN ({ph})", ids)
        except sqlite3.Error as e:
            _log.warning("memory vec batch remove failed n=%d: %s", len(ids), e)
            _bump_mem_err("memory_vec", "sqlite_error")


def clear_owner_memory_artifacts(con: sqlite3.Connection, owner: str) -> None:
    """清空指定用户的全部派生记忆表（FTS5 / vec / history，隐私零残留 F-P0-02）。"""
    if not owner:
        return
    for tbl in ("user_memory_fts", "user_memory_vec", "user_memory_history"):
        if table_exists(con, tbl):
            try:
                con.execute(f"DELETE FROM {tbl} WHERE owner=?", (owner,))
            except sqlite3.Error as e:
                _log.warning("memory clear artifact %s failed: %s", tbl, e)
                _bump_mem_err(tbl, "sqlite_error")


def prune_owner_history(
    con: sqlite3.Connection,
    owner: str,
    *,
    keep_max: int = 200,
    max_age_days: int = 180,
) -> int:
    """限制单用户 user_memory_history 规模（保留最近 keep_max 条且不超过 max_age_days 天，F-P2-02）。"""
    if not owner or not table_exists(con, "user_memory_history"):
        return 0
    deleted = 0
    try:
        cur = con.execute(
            "DELETE FROM user_memory_history WHERE owner=? AND id NOT IN ("
            "  SELECT id FROM user_memory_history WHERE owner=? ORDER BY id DESC LIMIT ?"
            ")",
            (owner, owner, max(1, int(keep_max))),
        )
        deleted += int(cur.rowcount or 0)
        if max_age_days > 0:
            cutoff_epoch = datetime.now(timezone.utc).timestamp() - max_age_days * 86400.0
            cutoff_iso = datetime.fromtimestamp(cutoff_epoch, tz=timezone.utc).isoformat(timespec="seconds")
            cur2 = con.execute(
                "DELETE FROM user_memory_history WHERE owner=? AND created_at < ?",
                (owner, cutoff_iso),
            )
            deleted += int(cur2.rowcount or 0)
    except sqlite3.Error as e:
        _log.warning("memory history prune failed: %s", e)
        _bump_mem_err("memory_history", "prune_error")
    return deleted


def episodic_recall_enabled() -> bool:
    """Phase 3.2 灰度开关：默认 0（关），确保未放量前零行为变化与零 KV 回退。"""
    return os.environ.get("KY_MEM_EPISODIC_RECALL", "0").strip().lower() in ("1", "true", "on", "yes")


def backfill_memory_v8(
    con: sqlite3.Connection,
    *,
    dry_run: bool = False,
    prune_orphans: bool = False,
    prune_history: bool = False,
    backfill_vec: bool = False,
    embed_fn: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """向后兼容转发至 memory_backfill.backfill_memory_v8。"""
    from .memory_backfill import backfill_memory_v8 as _impl
    return _impl(
        con,
        dry_run=dry_run,
        prune_orphans=prune_orphans,
        prune_history=prune_history,
        backfill_vec=backfill_vec,
        embed_fn=embed_fn,
    )


# Re-exports from memory_vec (keeps memory_recall.py <= 700 lines & 100% API compatible)
from .memory_vec import (  # noqa: E402,F401
    cosine_blob as _cosine_blob,
    format_episodic_tail,
    format_memory_items,
    make_sidecar_embed_fn,
    memory_vec_enabled,
    memory_vec_min_sim,
    normalize_embed_output,
    pack_norm_vec as _pack_norm_vec,
    reset_vec_client_cb,
    upsert_memory_vec,
    write_packed_memory_vec,
)


def _ts_rank_score(ts: str | None, *, access_count: int = 0, last_recalled_at: str | None = None) -> float:
    """检索驱动再巩固时效分（arXiv 2609.16053）：
    - 基础半衰期 45 天；
    - 每次被成功召回命中将有效半衰期拉长（45 + min(120, 12*access_count) 天），并以 max(updated_at, last_recalled_at) 起算。
    """
    eff_ts = ts
    if last_recalled_at and _ts_epoch(last_recalled_at) >= _ts_epoch(ts):
        eff_ts = last_recalled_at
    if not eff_ts:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(eff_ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
        half_life = 45.0 + min(120.0, max(0, int(access_count)) * 12.0)
        return math.exp(-age_days / half_life)
    except ValueError:
        return 0.0


def record_recall_hits(
    con: sqlite3.Connection,
    owner: str,
    mem_ids: list[str],
    *,
    now: str | None = None,
) -> int:
    """检索驱动再巩固写回：将命中的 fact/note access_count+1 并刷新 last_recalled_at（短事务 fail-open）。"""
    ids = [str(i) for i in (mem_ids or []) if i and not str(i).startswith("thread:")]
    if not owner or not ids:
        return 0
    cols = user_memory_cols(con)
    if not {"access_count", "last_recalled_at"}.issubset(cols):
        return 0
    ts = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    ph = ",".join("?" * len(ids))
    try:
        cur = con.execute(
            f"UPDATE user_memory SET access_count = COALESCE(access_count, 0) + 1, last_recalled_at=?"
            f" WHERE owner=? AND kind IN ('fact','note') AND id IN ({ph})",
            [ts, owner, *ids],
        )
        return int(cur.rowcount or 0)
    except sqlite3.Error as e:
        _log.debug("record_recall_hits skipped: %s", e)
        _bump_mem_err("memory_reconsolidation", "sqlite_error")
        return 0


def recall_memories(
    con: sqlite3.Connection,
    owner: str,
    query: str,
    *,
    limit: int = 6,
    include_revoked: bool = False,
    include_sessions: bool = True,
    embed_fn: Callable[[str], list[float]] | None = None,
    record_hits: bool = False,
) -> list[dict[str, Any]]:
    """三路 RRF 混合回忆（严格 owner 隔离，零跨户泄漏）：

    - Lane 1 (fts): user_memory_fts + jieba BM25；
    - Lane 2 (vec): 可选 user_memory_vec 归一化 float16/float32 余弦相似度；
    - Lane 3 (recency_conf): 时效衰减 × 置信度（+ threads.summary 词面召回）。
    """
    if not owner or not str(query or "").strip():
        return []
    cols = user_memory_cols(con)
    has_rev = "revoked" in cols
    has_slot = "slot_key" in cols
    has_vf = "valid_from" in cols
    has_vt = "valid_to" in cols
    has_conf = "confidence" in cols
    has_ac = "access_count" in cols
    has_lra = "last_recalled_at" in cols

    sel_slot = "slot_key" if has_slot else "NULL"
    sel_vf = "COALESCE(valid_from, created_at)" if has_vf else "created_at"
    sel_vt = "valid_to" if has_vt else "NULL"
    sel_conf = "COALESCE(confidence, 0.8)" if has_conf else "0.8"
    sel_rev = "COALESCE(revoked, 0)" if has_rev else "0"
    sel_ac = "COALESCE(access_count, 0)" if has_ac else "0"
    sel_lra = "last_recalled_at" if has_lra else "NULL"
    rev_where = "" if (include_revoked or not has_rev) else " AND COALESCE(revoked, 0)=0"

    raw_items = con.execute(
        f"SELECT id, kind, text, meta_json, src_thread, created_at, updated_at,"
        f" {sel_slot}, {sel_vf}, {sel_vt}, {sel_conf}, {sel_rev}, {sel_ac}, {sel_lra}"
        f" FROM user_memory WHERE owner=? AND kind IN ('fact','note'){rev_where}"
        " ORDER BY updated_at DESC LIMIT 200",
        (owner,),
    ).fetchall()

    # Single query tokenization shared across sessions, FTS5 and Lane 3 (F-P1-04)
    q_tok_list = tokenize_zh(query).split()
    q_toks = set(q_tok_list)

    docs: dict[str, dict[str, Any]] = {}
    for r in raw_items:
        meta = {}
        if r[3]:
            try:
                parsed = json.loads(r[3])
                if isinstance(parsed, dict):
                    meta = parsed
            except ValueError:
                pass
        docs[str(r[0])] = {
            "id": str(r[0]),
            "kind": r[1],
            "text": r[2],
            "school": meta.get("school"),
            "polarity": int(meta.get("polarity", 1) or 1),
            "src_thread": r[4],
            "created_at": r[5],
            "updated_at": r[6],
            "slot_key": r[7],
            "valid_from": r[8],
            "valid_to": r[9],
            "confidence": float(r[10] if r[10] is not None else 0.8),
            "revoked": int(r[11] or 0),
            "access_count": int(r[12] or 0),
            "last_recalled_at": r[13],
            "lanes": [],
            "score": 0.0,
        }

    # Optional episodic session summaries (only when requested)
    if include_sessions and q_toks and table_exists(con, "threads"):
        sum_rows = con.execute(
            "SELECT thread_id, summary, COALESCE(slots_updated_at, updated_at)"
            " FROM threads WHERE owner=? AND summary IS NOT NULL AND summary<>''"
            " ORDER BY COALESCE(slots_updated_at, updated_at) DESC LIMIT 20",
            (owner,),
        ).fetchall()
        for tid, summ, ts in sum_rows:
            s_toks = set(tokenize_zh(str(summ)).split())
            if s_toks and (q_toks & s_toks):
                did = f"thread:{tid}"
                docs[did] = {
                    "id": did,
                    "kind": "session",
                    "text": str(summ),
                    "school": None,
                    "polarity": 1,
                    "src_thread": tid,
                    "created_at": ts,
                    "updated_at": ts,
                    "slot_key": None,
                    "valid_from": ts,
                    "valid_to": None,
                    "confidence": 0.7,
                    "revoked": 0,
                    "lanes": [],
                    "score": 0.0,
                }

    if not docs:
        return []

    rrf: dict[str, float] = {k: 0.0 for k in docs}
    lanes_map: dict[str, list[str]] = {k: [] for k in docs}

    # Lane 1: FTS5 BM25 joined with user_memory (eliminates tombstone/orphan starvation, supports include_revoked)
    fts_active = False
    fts_q = _fts_match_query_from_tokens(q_tok_list)
    if fts_q and table_exists(con, "user_memory_fts"):
        try:
            rev_join = "" if (include_revoked or not has_rev) else " AND COALESCE(m.revoked, 0)=0"
            hits = con.execute(
                "SELECT f.mem_id, bm25(user_memory_fts) AS rank"
                " FROM user_memory_fts f"
                " JOIN user_memory m ON m.id = f.mem_id AND m.owner = f.owner"
                f" WHERE f.owner=? AND m.kind IN ('fact','note'){rev_join}"
                " AND user_memory_fts MATCH ?"
                " ORDER BY rank, m.updated_at DESC LIMIT 30",
                (owner, fts_q),
            ).fetchall()
            fts_active = True
            for rank_i, (mid, _) in enumerate(hits, start=1):
                smid = str(mid)
                if smid in rrf:
                    rrf[smid] += 1.2 / (_RRF_K + rank_i)
                    lanes_map[smid].append("fts")
        except sqlite3.Error as e:
            _log.warning("memory fts recall failed: %s", e)
            _bump_mem_err("memory_fts", "recall_error")

    # Lane 2: Optional vector cosine (short-circuit before HTTP embed if owner has zero vec rows, F-P1-04)
    if embed_fn is not None and table_exists(con, "user_memory_vec"):
        try:
            vrows = con.execute(
                "SELECT mem_id, vec, dim, model FROM user_memory_vec WHERE owner=?",
                (owner,),
            ).fetchall()
            cand_vrows = [vr for vr in vrows if str(vr[0]) in rrf]
            if cand_vrows:
                raw_q, q_model = normalize_embed_output(
                    embed_fn(query),
                    default_model=str(getattr(embed_fn, "last_model", "") or ""),
                )
                q_packed = _pack_norm_vec(raw_q, dtype="float32")
                if q_packed is not None:
                    q_blob, q_dim, _ = q_packed
                    q_norm = list(struct.unpack(f"<{q_dim}f", q_blob))
                    min_sim = memory_vec_min_sim()
                    scored_v = []
                    for mid, blob, dim, vmodel in cand_vrows:
                        if q_model and vmodel and str(vmodel) != q_model:
                            continue
                        sim = _cosine_blob(q_norm, blob, int(dim))
                        if sim >= min_sim:
                            scored_v.append((sim, str(mid)))
                    scored_v.sort(reverse=True)
                    for rank_i, (_, smid) in enumerate(scored_v[:30], start=1):
                        rrf[smid] += 1.0 / (_RRF_K + rank_i)
                        lanes_map[smid].append("vec")
        except Exception as e:
            _log.warning("memory vec recall failed: %s", type(e).__name__)
            _bump_mem_err("memory_vec", "recall_error")

    # Lane 3: Lexical overlap fallback + recency * confidence
    # 性能优化：当 FTS5 已启用并执行时，跳过对非命中 fact/note 的全量 Python jieba 扫描（仅保留 session 或无 FTS 降级）
    lex_ranked = []
    rec_ranked = []
    for did, d in docs.items():
        if q_toks and "fts" not in lanes_map[did] and (not fts_active or d["kind"] == "session"):
            ov = len(q_toks & set(tokenize_zh(d["text"]).split()))
            if ov > 0:
                lex_ranked.append((ov, did))
        rc = _ts_rank_score(
            d["updated_at"],
            access_count=int(d.get("access_count") or 0),
            last_recalled_at=d.get("last_recalled_at"),
        ) * max(0.2, min(1.0, d["confidence"]))
        if d["revoked"]:
            rc *= 0.35
        rec_ranked.append((rc, did))

    lex_ranked.sort(reverse=True)
    for rank_i, (_, did) in enumerate(lex_ranked[:30], start=1):
        rrf[did] += 0.9 / (_RRF_K + rank_i)
        lanes_map[did].append("lex")

    rec_ranked.sort(reverse=True)
    for rank_i, (_, did) in enumerate(rec_ranked[:30], start=1):
        w = 0.5 if lanes_map[did] else 0.15
        rrf[did] += w / (_RRF_K + rank_i)
        if lanes_map[did]:
            lanes_map[did].append("recency")

    out = []
    for did, d in docs.items():
        if not lanes_map[did]:
            # Avoid returning unrelated or pure-stopword queries with zero lexical/fts/vec hits
            continue
        d["lanes"] = lanes_map[did]
        d["score"] = round(rrf[did], 6)
        out.append(d)
    out.sort(key=lambda x: (-x["score"], -_ts_epoch(x.get("updated_at"))))
    top_out = out[: max(1, min(50, int(limit)))]
    if record_hits and top_out:
        hit_ids = [str(x["id"]) for x in top_out if x.get("kind") in ("fact", "note") and not x.get("revoked")]
        if hit_ids:
            record_recall_hits(con, owner, hit_ids)
    return top_out
