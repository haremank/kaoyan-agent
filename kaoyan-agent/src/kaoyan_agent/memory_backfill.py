# -*- coding: utf-8 -*-
"""Phase 3 v8 记忆回填与一致性对账逻辑（从 memory_recall.py 拆出，保持模块 ≤800 行）。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any


def backfill_memory_v8(
    con: sqlite3.Connection,
    *,
    dry_run: bool = False,
    prune_orphans: bool = False,
    prune_history: bool = False,
    backfill_vec: bool = False,
    embed_fn: Any = None,
) -> dict[str, Any]:
    """幂等回填存量 user_memory 的 v8 列与 user_memory_fts（F-P0-01 / F-P2-04）。

    - slot_key: 仅在原值为 NULL 时按 meta.school/单校文本回退/单维度规则推断；
    - valid_from: COALESCE(valid_from, created_at, updated_at)；
    - valid_to: 若 revoked=1 且 valid_to 为 NULL，补 updated_at；
    - confidence: COALESCE(confidence, inferred)；note 默认 1.0；
    - user_memory_fts: 对所有 kind IN ('fact','note') 同步缺失或变更的索引（含软删，供 include_revoked=True 检索）。
    """
    from . import memory_recall as _mr

    cols = _mr.user_memory_cols(con)
    has_v8 = {"slot_key", "valid_from", "valid_to", "confidence"}.issubset(cols)
    has_rev = "revoked" in cols
    has_fts = _mr.table_exists(con, "user_memory_fts")
    has_vec = _mr.table_exists(con, "user_memory_vec")

    fallback_multi = None
    try:
        from .graph_text import extract_school_multi as _esm
        fallback_multi = _esm
    except Exception:
        pass

    sel_rev = "COALESCE(revoked, 0)" if has_rev else "0"
    sel_v8 = (
        ", slot_key, valid_from, valid_to, confidence"
        if has_v8
        else ", NULL, NULL, NULL, NULL"
    )
    rows = con.execute(
        f"SELECT id, owner, kind, text, meta_json, created_at, updated_at, {sel_rev}{sel_v8}"
        " FROM user_memory WHERE kind IN ('fact','note')"
    ).fetchall()

    existing_fts: dict[str, str] = {}
    if has_fts:
        for fid, ftoks in con.execute("SELECT mem_id, tokens FROM user_memory_fts").fetchall():
            existing_fts[str(fid)] = str(ftoks or "")

    updated_rows = 0
    fts_synced = 0
    live_ids: set[str] = set()
    owners: set[str] = set()

    for r in rows:
        mid = str(r[0])
        owner = str(r[1] or "")
        kind = str(r[2] or "")
        text = str(r[3] or "")
        meta_raw = r[4]
        created_at = r[5]
        updated_at = r[6]
        revoked = int(r[7] or 0)
        cur_slot, cur_vf, cur_vt, cur_conf = r[8], r[9], r[10], r[11]
        live_ids.add(mid)
        if owner:
            owners.add(owner)

        meta: dict[str, Any] = {}
        if meta_raw:
            try:
                parsed = json.loads(meta_raw)
                if isinstance(parsed, dict):
                    meta = parsed
            except (ValueError, TypeError):
                meta = {}

        if has_v8:
            new_slot = cur_slot
            if not new_slot and kind == "fact":
                fb_school = None
                if not meta.get("school") and fallback_multi is not None:
                    try:
                        sc_list = list(fallback_multi(text) or [])
                        if len(sc_list) == 1:
                            fb_school = str(sc_list[0]).strip()
                    except Exception:
                        fb_school = None
                new_slot = _mr.infer_slot_key(text, meta, fallback_school=fb_school)
            new_vf = cur_vf or created_at or updated_at
            new_vt = (cur_vt or updated_at) if revoked == 1 else cur_vt
            if cur_conf is None:
                if kind == "note":
                    new_conf = 1.0
                else:
                    pol = int(meta.get("polarity", 1) or 1)
                    new_conf = _mr.infer_confidence(text, text, polarity=pol)
            else:
                new_conf = cur_conf
            if (new_slot != cur_slot) or (new_vf != cur_vf) or (new_vt != cur_vt) or (new_conf != cur_conf):
                updated_rows += 1
                if not dry_run:
                    con.execute(
                        "UPDATE user_memory SET slot_key=?, valid_from=?, valid_to=?, confidence=? WHERE id=?",
                        (new_slot, new_vf, new_vt, new_conf, mid),
                    )

        if has_fts:
            toks = _mr.tokenize_zh(text)
            if toks and existing_fts.get(mid) != toks:
                fts_synced += 1
                if not dry_run:
                    con.execute("DELETE FROM user_memory_fts WHERE mem_id=?", (mid,))
                    con.execute(
                        "INSERT INTO user_memory_fts(mem_id, owner, kind, tokens) VALUES(?,?,?,?)",
                        (mid, owner, kind, toks),
                    )

    fts_orphans = [fid for fid in existing_fts if fid not in live_ids]
    if prune_orphans and fts_orphans and has_fts and not dry_run:
        _mr.remove_memory_artifacts(con, fts_orphans, remove_fts=True, remove_vec=False)
    vec_orphans_removed = 0
    if prune_orphans and has_vec and not dry_run:
        vec_ids = [str(r[0]) for r in con.execute("SELECT mem_id FROM user_memory_vec").fetchall()]
        vec_orphans = [vid for vid in vec_ids if vid not in live_ids]
        if vec_orphans:
            _mr.remove_memory_artifacts(con, vec_orphans, remove_fts=False, remove_vec=True)
            vec_orphans_removed = len(vec_orphans)

    history_pruned = 0
    if prune_history and not dry_run:
        for ow in owners:
            history_pruned += _mr.prune_owner_history(con, ow)

    vecs_synced = 0
    if backfill_vec and has_vec and not dry_run:
        eff_embed = embed_fn or _mr.make_sidecar_embed_fn()
        if eff_embed is not None:
            existing_vec = {str(r[0]) for r in con.execute("SELECT mem_id FROM user_memory_vec").fetchall()}
            for r in rows:
                mid, owner, text, revoked = str(r[0]), str(r[1] or ""), str(r[3] or ""), int(r[7] or 0)
                if revoked == 1 or not text or mid in existing_vec:
                    continue
                if _mr.upsert_memory_vec(con, mem_id=mid, owner=owner, text=text, embed_fn=eff_embed):
                    vecs_synced += 1

    return {
        "dry_run": dry_run,
        "total_rows": len(rows),
        "updated_rows": updated_rows,
        "fts_synced": fts_synced,
        "vecs_synced": vecs_synced,
        "fts_orphans": len(fts_orphans),
        "fts_orphans_removed": len(fts_orphans) if (prune_orphans and not dry_run) else 0,
        "vec_orphans_removed": vec_orphans_removed,
        "history_pruned": history_pruned,
        "consistent": (fts_synced == 0 and len(fts_orphans) == 0) if dry_run else True,
    }
