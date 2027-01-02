"""A4（CEP-20261122-01）：threads 会话路由（rename/rewind/list/detail/delete）
从 api.create_app 拆出——按域拆分的第二刀（R51 已拆只读路由到 read.py）。

约束：测试会 monkeypatch `kaoyan_agent.api._DB/_db` 等模块属性，所以处理器
在**调用时**通过 `_api()` 取模块属性，不能在注册时绑定（与 read.py 同款）。
依赖全部经 `a.` 前缀运行时解析：补丁面 100% 保持，HTTP 契约零变更。"""
from __future__ import annotations

import json
import os

from fastapi import HTTPException, Query, Request
from fastapi import Form

from ._common import _api


def register_threads_routes(app, limiter) -> None:
    @app.patch("/api/threads/{thread_id}")
    def thread_rename(thread_id: str, request: Request, title: str = Form(...)):
        a = _api()
        if a._no_device(a._owner(request)):        # R58E（T2-1）
            raise HTTPException(status_code=403,
                                detail="游客会话需要设备标识：请携带 x-client-id 头")
        a._require_owner(thread_id, a._owner(request), a._authed(request))
        """R17 会话重命名（侧栏 ✎）。"""
        title = title.strip()[:60]
        if not title:
            raise HTTPException(status_code=400, detail="标题不能为空")
        with a._db() as con:
            con.execute("UPDATE threads SET title=? WHERE thread_id=?",
                        (title, thread_id))
        return {"thread_id": thread_id, "title": title}

    @app.post("/api/threads/{thread_id}/rewind")
    def threads_rewind(thread_id: str, request: Request, k: int = Form(...)):
        a = _api()
        if a._no_device(a._owner(request)):        # R58E（T2-1）
            raise HTTPException(status_code=403,
                                detail="游客会话需要设备标识：请携带 x-client-id 头")
        a._require_owner(thread_id, a._owner(request), a._authed(request))
        """R19 编辑重答：截掉该 thread 最近 k 条消息（含内存热缓存）。"""
        if k < 1:
            raise HTTPException(status_code=400, detail="k 至少为 1")
        k = min(int(k), 200)
        with a._db() as con:
            # 仅删除关联被回退 msg_id 的 fact，或会话被清空时全删该会话 fact（零改表，不误伤早期记忆）。
            rew_ids = [r[0] for r in con.execute(
                "SELECT id FROM thread_messages WHERE thread_id=? ORDER BY id DESC LIMIT ?",
                (thread_id, k)).fetchall()]
            con.execute(
                "DELETE FROM thread_images WHERE msg_id IN "
                "(SELECT id FROM thread_messages WHERE thread_id=? ORDER BY id DESC LIMIT ?)",
                (thread_id, k))
            con.execute(
                "DELETE FROM thread_messages WHERE id IN "
                "(SELECT id FROM thread_messages WHERE thread_id=? ORDER BY id DESC LIMIT ?)",
                (thread_id, k))
            left_after = con.execute(
                "SELECT count(*) FROM thread_messages WHERE thread_id=?", (thread_id,)).fetchone()[0]
            if not left_after:
                con.execute(
                    "DELETE FROM user_memory WHERE owner=? AND kind IN ('fact','summary') AND src_thread=?",
                    (a._owner(request), thread_id))
            else:
                # 回退后历史窗口已截断，旧会话摘要失效，必须一并清理防止幽灵上下文
                con.execute(
                    "DELETE FROM user_memory WHERE owner=? AND kind='summary' AND src_thread=?",
                    (a._owner(request), thread_id))
                if rew_ids:
                    rew_set = {int(x) for x in rew_ids}
                    mrows = con.execute(
                        "SELECT id, meta_json FROM user_memory WHERE owner=? AND kind='fact' AND src_thread=?",
                        (a._owner(request), thread_id)).fetchall()
                    del_ids = []
                    for mem_id, meta_raw in mrows:
                        try:
                            mid_val = (json.loads(meta_raw or "{}") or {}).get("msg_id")
                            if mid_val is not None and int(mid_val) in rew_set:
                                del_ids.append(mem_id)
                        except (TypeError, ValueError):
                            continue
                    for mem_id in del_ids:
                        con.execute("DELETE FROM user_memory WHERE id=?", (mem_id,))
        with a._THREAD_LOCK:
            mem = a._THREADS.get(thread_id)
            if mem and mem.get("history"):
                mem["history"] = (mem["history"][:-k]
                                  if len(mem["history"]) > k else [])
                if not mem["history"]:
                    mem["slots"] = {}        # R22：清空后不再继承旧槽位
        # R26：回退到**任意**位置都要重算槽位——此前只在消息清零时清 slots，
        # 中间点回退后仍沿用被截掉那轮的 slots_json，追问会答成错学校
        #（对抗审核 high，已线上复现）。做法：用最后一条 user 消息重跑 router。
        with a._db() as con:
            left = con.execute("SELECT count(*) FROM thread_messages WHERE thread_id=?",
                               (thread_id,)).fetchone()[0]
            hist_u = con.execute(
                "SELECT content FROM thread_messages WHERE thread_id=? AND role='user'"
                " ORDER BY id DESC LIMIT 3", (thread_id,)).fetchall()
        slots: dict = {}
        if left and hist_u:
            for row in reversed(hist_u):
                try:
                    r = a._router_node({"question": row[0]})
                    if not r.get("multi_schools"):
                        for key in a._SLOT_KEYS:
                            if r.get(key) is not None:
                                slots[key] = r.get(key)
                except Exception:
                    continue
        from datetime import datetime, timezone
        # Wave 6: 微秒级 updated_at 消除双 worker 同秒并发回退/写入时的时间戳碰撞窗口
        now_iso = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        with a._db() as con:
            con.execute("UPDATE threads SET slots_json=?, updated_at=? WHERE thread_id=?",
                        (json.dumps(slots, ensure_ascii=False), now_iso, thread_id))
        with a._THREAD_LOCK:
            a._THREADS.pop(thread_id, None)  # 配合 api.py threads.updated_at 校验实现跨 worker 强一致重载
        return {"rewound": k, "slots": slots}

    @app.get("/api/threads")
    @limiter.limit("60/minute")
    def threads_list(request: Request,
                     q: str | None = Query(default=None, max_length=40)):
        """会话列表。R35：`q` 改为**服务端**搜索（owner 范围内 title / 消息内容 LIKE，
        此前只在前端过滤已加载的 100 条 → 老会话搜不到）；并回传 `school`
        （取自既有 `threads.slots_json`，供侧栏按院校分组，零新表）。"""
        a = _api()
        if a._no_device(a._owner(request)):        # R58E（T2-1）：ip: 身份不列会话
            raise HTTPException(status_code=403,
                                detail="游客会话需要设备标识：请携带 x-client-id 头"
                                       "（浏览器已自动携带）")
        who, authed = a._owner(request), a._authed(request)
        if authed and os.environ.get("KAUYAN_ALLOW_LEGACY_CLAIM", "0") == "1":
            with a._db() as con:
                con.execute("UPDATE threads SET owner=? WHERE COALESCE(owner,'')=''"
                            " AND " + a._not_placeholder_sql("threads"),
                            (authed,))          # KY-SEP-P0: 默认关闭批量认领，防越权劫持无主会话
        kw = (q or "").strip()
        with a._db() as con:
            if kw:
                # 转义 LIKE 元字符：否则 q="%" 会变成「匹配全部」的全通配（实测会捞出整个列表）
                esc = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                pat = f"%{esc}%"
                rows = con.execute(
                    "SELECT t.thread_id, t.title, t.updated_at, t.slots_json,"
                    " MIN(CASE WHEN m.content LIKE ? ESCAPE '\\' THEN m.content END) AS hit_msg"
                    " FROM threads t LEFT JOIN thread_messages m"
                    " ON m.thread_id = t.thread_id"
                    " WHERE COALESCE(t.owner,'')=?"
                    " AND " + a._not_placeholder_sql("t") +
                    " AND (t.title LIKE ? ESCAPE '\\' OR m.content LIKE ? ESCAPE '\\')"
                    " GROUP BY t.thread_id"
                    " ORDER BY t.updated_at DESC LIMIT 50",
                    (pat, who, pat, pat)).fetchall()
            else:
                rows = con.execute(
                    "SELECT thread_id, title, updated_at, slots_json, NULL AS hit_msg FROM threads"
                    " WHERE COALESCE(owner,'')=?"
                    " AND " + a._not_placeholder_sql("threads") +
                    " ORDER BY updated_at DESC LIMIT 100",
                    (who,)).fetchall()
        active_map = a._job_list_active(who)
        out = []
        kw_low = kw.lower()
        for r in rows:
            item = {"thread_id": r[0], "title": r[1], "updated_at": r[2],
                    "school": a._slot_school(r[3])}
            if r[0] in active_map:
                item["streaming"] = True
                item["active_request_id"] = active_map[r[0]]
            if kw and len(r) > 4 and r[4]:
                txt = " ".join(str(r[4]).split())
                idx = txt.lower().find(kw_low)
                if idx >= 0:
                    start = max(0, idx - 12)
                    end = min(len(txt), idx + len(kw) + 28)
                    snip = ("…" if start > 0 else "") + txt[start:end] + ("…" if end < len(txt) else "")
                    item["match_snippet"] = snip
            out.append(item)
        return {"threads": out}

    @app.get("/api/threads/{thread_id}")
    def threads_detail(thread_id: str, request: Request):
        a = _api()
        if a._no_device(a._owner(request)):        # R58E（T2-1）
            raise HTTPException(status_code=403,
                                detail="游客会话需要设备标识：请携带 x-client-id 头")
        a._require_owner(thread_id, a._owner(request), a._authed(request))
        with a._db() as con:
            rows = con.execute(
                "SELECT id, role, content, meta_json FROM thread_messages"
                " WHERE thread_id=? ORDER BY id", (thread_id,)).fetchall()
            imgs = con.execute(
                "SELECT msg_id, id FROM thread_images WHERE thread_id=?"
                " ORDER BY id", (thread_id,)).fetchall()
        by_msg: dict[int, list[str]] = {}
        for mid, aid in imgs:                    # R33：图片挂在 user 消息上
            by_msg.setdefault(mid, []).append(aid)
        out_msgs = []
        for m, r, c, meta_raw in rows:
            item = {"id": m, "role": r, "content": c}
            try:
                meta = json.loads(meta_raw or "{}") or {}
            except (ValueError, TypeError):
                meta = {}
            for key in (
                "charts", "citations", "web_images",
                "stopped", "can_continue", "request_id",
                "brief_card", "suggestions", "numeric_corrected", "verify",
            ):
                if key in meta and meta.get(key) not in (None, [], {}, ""):
                    item[key] = meta[key]
            if by_msg.get(m):
                item["image_ids"] = by_msg[m]
            out_msgs.append(item)
        active_map = a._job_list_active(a._owner(request))
        resp = {"thread_id": thread_id, "messages": out_msgs}
        if thread_id in active_map:
            resp["streaming"] = True
            resp["active_request_id"] = active_map[thread_id]
        return resp

    @app.delete("/api/threads/{thread_id}")
    def threads_delete(thread_id: str, request: Request):
        a = _api()
        if a._no_device(a._owner(request)):        # R58E（T2-1）
            raise HTTPException(status_code=403,
                                detail="游客会话需要设备标识：请携带 x-client-id 头")
        owner = a._owner(request)
        a._require_owner(thread_id, owner, a._authed(request))
        with a._db() as con:
            con.execute("DELETE FROM threads WHERE thread_id=?", (thread_id,))
            con.execute("DELETE FROM thread_messages WHERE thread_id=?", (thread_id,))
            con.execute("DELETE FROM thread_images WHERE thread_id=?", (thread_id,))
            # MEMORY-20261117-01：删除会话同时删除它派生出的 session/summary/槽位，
            # 否则被删会话仍会被注入（隐私预期 + 失效语义）。
            con.execute("DELETE FROM user_memory WHERE owner=? AND src_thread=?",
                        (owner, thread_id))
            from .. import assets_store
            assets_store.delete_by_threads(con, [thread_id])
        a._THREADS.pop(thread_id, None)
        return {"deleted": thread_id}
