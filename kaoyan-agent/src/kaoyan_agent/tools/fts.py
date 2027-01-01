"""T006: fts_search — FTS5 语料检索工具（trigram 分词，中文可用）。

AGENT-CORE：数据底座 kaoyan_core 只读（attrib +R，AI 不写 core 铁律）——
FTS 语料改走**伴随库** `<core>.fts.db`（agent 私有文件）：
- 首次 fts 查询时懒构建（或 core mtime 变化后重建）：语料 = v_score_line_effective
  权威视图行（校名/码/年/制式/线值/口径/证据摘录），rid 映射进 chunks_map；
- 构建用临时文件 + 原子改名，threading.Lock 防并发竞争；
- core 本体零触碰；fts.db 损坏/中断自动重建。

纪律：
- school 过滤强制（缺 school 拒绝查询）——防跨校串味；
- year 过滤可选但一旦提供即强制（year IS NULL 的 chunk 不参与——防跨年补位）；
- 查询 <3 字走 LIKE（trigram 索引加速），≥3 字走 MATCH；MATCH 语法错自动回退 LIKE。
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import uuid

from ..query_parse import synonym_expand
import threading
import time
from pathlib import Path

from .base import register
from .db import _connect_ro, _close_ro
from ..config import DEFAULT_DB as _DB, resolve_catalog_db, connect_catalog_ro

_log = logging.getLogger("kaoyan.fts")

_BUILD_LOCK = threading.Lock()
# 证据匹配/checked_at 语义变化必须版本化：旧伴随库不能仅凭 core mtime 继续复用。
_FTS_BUILD_VERSION = "20261211-evidence-scope-v2"
# CAPABILITY-P1：fast path 的状态读写加锁；stamp 同时纳入 fts 自身
# (mtime,size)，外部替换/回滚 fts.db 而未触碰 core 时也会重新校验。
_STATE_LOCK = threading.Lock()
_FTS_OK: dict = {"path": None, "stamp": None, "fp": None}
_CORE_SHA_CACHE: dict = {"path": None, "fp": None, "stamp": None}


def _fts_fp(fts: Path) -> tuple[int, int, int, int] | None:
    try:
        st = fts.stat()
        # mtime/size 可被伪造；inode/ctime 在外部替换（os.replace/新文件）时变化，
        # 用纳秒整型避免浮点截断，识别「等长等 mtime」的旧索引替换。
        return (st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino)
    except OSError:
        return None


def _fts_state() -> dict:
    with _STATE_LOCK:
        return dict(_FTS_OK)


def _fts_mark(path: Path | None, stamp: str | None,
              fp: tuple[float, int, float, int] | None) -> None:
    with _STATE_LOCK:
        _FTS_OK.update(path=path, stamp=stamp, fp=fp)


def _fts_cache_reset() -> None:
    # fts.db 被删/损坏时由查询失败路径调用——fast path 不再放行坏路径。
    _fts_mark(None, None, None)
    with _STATE_LOCK:
        _CORE_SHA_CACHE.update(path=None, fp=None, stamp=None)


def _core_content_stamp(core: Path) -> str | None:
    fp = _fts_fp(core)
    if fp is None:
        return None
    with _STATE_LOCK:
        if _CORE_SHA_CACHE["path"] == core and _CORE_SHA_CACHE["fp"] == fp:
            return _CORE_SHA_CACHE["stamp"]
    try:
        h = hashlib.sha256()
        with core.open("rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        stamp = f"sha256:{h.hexdigest()[:16]}"
    except OSError:
        return None
    with _STATE_LOCK:
        _CORE_SHA_CACHE.update(path=core, fp=fp, stamp=stamp)
    return stamp


def companion_path(db: Path) -> Path:
    """core 只读库的伴随 FTS 库路径（同目录，<stem>.fts.db；测试缺省时落隔离目录）。"""
    cand = db.with_name(db.stem + ".fts.db")
    alt_dir = (os.environ.get("KAUYAN_TEST_COMPANION_DIR") or "").strip()
    cat_env = (os.environ.get("KAUYAN_CATALOG_DB") or "").strip()
    if alt_dir and cat_env and Path(db) == Path(cat_env) and not cand.exists():
        return Path(alt_dir) / cand.name
    return cand


def _mtime(db: Path) -> float:
    try:
        return db.stat().st_mtime
    except OSError:
        return 0.0


class _BuildXLock:
    """跨进程 FTS 构建锁（S0-2 / S-03）。

    进程内 `_BUILD_LOCK` 只挡同一 worker 的线程；`--workers 2` 冷启动/换库
    时两个进程会同时懒建。用独立 lock.db 的 `BEGIN IMMEDIATE` 做写锁
    （SQLite 文件锁跨进程、Windows 可用）；获取失败 fail-open 记 warning
    后无锁继续（退回旧兼容行为，不阻塞问答）。
    """

    def __init__(self, fts: Path):
        self.fts = fts
        self._con = None

    def _resolve_lock_dir(self) -> Path:
        """优先 KAUYAN_RUNTIME_LOCK_DIR，其次 fts.parent/.fts-build；
        若 fts 位于只读发布目录（如 releases/v1019），回退 data_root/.fts-build 或系统临时目录。"""
        import os
        import tempfile
        cands: list[Path] = []
        env_dir = (os.environ.get("KAUYAN_RUNTIME_LOCK_DIR") or "").strip()
        if env_dir:
            cands.append(Path(env_dir))
        cands.append(self.fts.parent / ".fts-build")
        try:
            from ..config import data_root_dir
            dr = data_root_dir(self.fts)
            if dr and dr != self.fts.parent:
                cands.append(dr / ".fts-build")
        except Exception:
            pass
        # 软链父目录（如 /opt/kaoyan/data/.fts-build）——当 self.fts 已被 resolve() 指向 releases/*
        for parent in self.fts.parents:
            if parent.name == "releases" and parent.parent != self.fts.parent:
                cands.append(parent.parent / ".fts-build")
                break
        cands.append(Path(tempfile.gettempdir()) / "kaoyan-fts-build")
        last_err: OSError | None = None
        for d in cands:
            try:
                d.mkdir(parents=True, exist_ok=True)
                probe = d / ".write_probe"
                with probe.open("ab"):
                    pass
                return d
            except OSError as e:
                last_err = e
        if last_err is not None:
            raise last_err
        raise OSError("no writable fts lock directory")

    def __enter__(self):
        con = None
        try:
            build_dir = self._resolve_lock_dir()
            con = sqlite3.connect(str(build_dir / (self.fts.name + ".lock.db")),
                                  timeout=120.0, isolation_level=None)
            con.execute("PRAGMA busy_timeout=120000")
            con.execute("BEGIN IMMEDIATE")
            self._con = con
        except (sqlite3.Error, OSError) as e:
            _log.warning("fts build xlock unavailable (%r); proceeding unlocked", e)
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
        return self

    def __exit__(self, *exc):
        con, self._con = self._con, None
        if con is not None:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            try:
                con.close()
            except sqlite3.Error:
                pass
        return False


def _valid_companion(fts: Path, stamp_key: str, force: bool,
                     core: Path | None = None) -> bool:
    """伴生库可复用则 True（兼容 WITHOUT ROWID + content_stamp），并刷新进程内缓存。"""
    if force or not fts.exists():
        return False
    st_in = _fts_state()
    cached_fp = st_in["fp"] if st_in["path"] == fts else None
    fp_now = _fts_fp(fts)
    # 进程内见过这个 fts 文件，但现在指纹变了：外部替换/损坏，直接重建。
    # 不能只验 meta core_mtime——伪造同 core_mtime 的旧索引会蒙混过关。
    if cached_fp is not None and fp_now != cached_fp:
        return False
    meta = None
    try:
        meta = sqlite3.connect(f"file:{fts.as_posix()}?mode=ro", uri=True)
        meta_map = dict(meta.execute(
            "SELECT key, value FROM meta"
            " WHERE key IN ('core_mtime','build_version','content_stamp')"
        ).fetchall())
        if meta_map.get("build_version") != _FTS_BUILD_VERSION:
            return False
        mtime_ok = meta_map.get("core_mtime") == stamp_key
        cstamp = meta_map.get("content_stamp")
        stamp_ok = mtime_ok or (
            bool(cstamp) and core is not None and cstamp == _core_content_stamp(core)
        )
        if not stamp_ok:
            return False
        has_idx = bool(meta.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='index'"
            " AND name='idx_chunks_map_school_year'").fetchone()[0])
        if not has_idx:
            cm_row = meta.execute(
                "SELECT sql FROM sqlite_master WHERE type='table'"
                " AND name='chunks_map'").fetchone()
            cm_sql = re.sub(r"\s+", " ", (cm_row[0] or "").lower()) if cm_row else ""
            if "without rowid" in cm_sql and re.search(
                r"primary key\s*\(\s*school\s*,\s*year\b", cm_sql
            ):
                has_idx = True
        meta.close()
        meta = None
        if not has_idx:
            # PERF-FTSIDX：旧伴随库缺索引 → 就地补建（实测 529ms，
            # 一次性）。审核 C2：补建只是优化，失败（只读/锁/杀软）
            # **不得**升级为整库重建——旧库内容仍有效，重建再被
            # os.replace 拒绝会让本轮 FTS 证据全丢。失败即记 warning
            # 后照常返回（退化为慢查询，不影响结果）。
            rw = None
            try:
                rw = sqlite3.connect(str(fts))
                rw.execute("CREATE INDEX IF NOT EXISTS"
                           " idx_chunks_map_school_year"
                           " ON chunks_map(school, year)")
                rw.commit()
            except sqlite3.Error as e:
                _log.warning("chunks_map 索引补建失败（退化为慢查询）：%r", e)
            finally:
                if rw is not None:
                    try:
                        rw.close()
                    except sqlite3.Error:
                        pass
        # C3(a)：指纹必须在 close 之后取——WAL/journal 变化会在
        # close 时改主文件，早取会让下一轮误判 stale 整库重建。
        _fts_mark(fts, stamp_key, _fts_fp(fts))
        return True
    except sqlite3.Error:
        return False                    # fts.db 损坏 → 重建
    finally:
        if meta is not None:
            try:
                meta.close()
            except sqlite3.Error:
                pass


def ensure_fts_companion(db: Path | None = None, force: bool = False) -> Path | None:
    """确保伴随 FTS 库就绪，返回路径；构建失败返回 None（调用方降级为空结果）。

    重建判据：fts.db 不存在 / core mtime 变化 / force。S0-2：进程内
    `_BUILD_LOCK` + 跨进程 `_BuildXLock` 双保险，取锁后二次校验；临时文件放
    `.fts-build/` 且按进程唯一，构建完成 os.replace 原子落地，异常路径清理。"""
    core = Path(db) if db is not None else resolve_catalog_db(_DB)
    fts = companion_path(core)
    stamp_key = f"core_mtime:{_mtime(core):.3f}|build:{_FTS_BUILD_VERSION}"
    # R65d：companion 有效性进程内缓存——fts_search 每次查询原先进全局锁连
    # fts.db 校验 meta（并发串行点）；core mtime 与 fts 指纹都不变才直接放行。
    fp = _fts_fp(fts)
    st = _fts_state()
    if (not force and st["path"] == fts and st["stamp"] == stamp_key
            and st["fp"] == fp and fp is not None):
        return fts
    with _BUILD_LOCK, _BuildXLock(fts):
        # 锁内二次校验：另一进程可能已经建好同一 core 的伴生库
        if _valid_companion(fts, stamp_key, force, core=core):
            return fts
        # 旧版固定临时文件（<fts>.building）兼容清理；新临时文件按进程唯一，
        # 放 .fts-build/，避免两个进程互删互写同一个文件。
        legacy = fts.with_suffix(".building")
        for suf in ("", "-wal", "-shm", "-journal"):
            try:
                Path(str(legacy) + suf).unlink()
            except OSError:
                pass
        build_dir = fts.parent / ".fts-build"
        try:
            build_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            build_dir = fts.parent
        tmp = build_dir / (fts.name + "." + uuid.uuid4().hex + ".building")
        try:
            src = connect_catalog_ro(core)
            try:
                meta_cols = {r[1] for r in src.execute("PRAGMA table_info(meta_build)")}
                if {"key", "value"} <= meta_cols:
                    _built = src.execute(
                        "SELECT value FROM meta_build WHERE key='built_at' LIMIT 1").fetchone()
                elif "built_at" in meta_cols:
                    _built = src.execute("SELECT built_at FROM meta_build LIMIT 1").fetchone()
                else:
                    _built = None
                snapshot_checked_at = str(_built[0])[:10] if _built and _built[0] else None
            except sqlite3.Error:
                snapshot_checked_at = None
            dst = sqlite3.connect(str(tmp))
            try:
                dst.executescript(
                    "CREATE VIRTUAL TABLE chunks USING fts5("
                    " content, school UNINDEXED, year UNINDEXED, checked_at UNINDEXED,"
                    " source_path UNINDEXED, source_url UNINDEXED, tokenize='trigram');"
                    "CREATE TABLE chunks_map(rid INTEGER PRIMARY KEY, school TEXT,"
                    " year INTEGER);"
                    # PERF-FTSIDX：检索按 (school, year) 收窄；缺此索引时 177k 行
                    # chunks_map 会被全表扫描，实测每请求 ~40ms。
                    "CREATE INDEX idx_chunks_map_school_year ON chunks_map(school, year);"
                    "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);")
                # 语料：权威视图行（铁律①——语料与查询同一口径）。
                # OPT-20261120 P2-7：fetchmany(2000) 分批流式写入——分批实测 RSS 32MB。
                # DBOPT2-20261126：省略 13.43MB 冗余 chunks_meta 表（/api/healthz 直接读 meta/chunks_map）。
                fact_cols = {r[1] for r in src.execute("PRAGMA table_info(fact_score_line)")}
                evidence_scope = [
                    "fe.university_id=e.university_id",
                    "fe.year=e.year",
                    "fe.major_code=e.major_code",
                    "fe.value_status IN ('observed','derived')",
                    "fe.evidence IS NOT NULL",
                ]
                if "subject_scheme" in fact_cols:
                    evidence_scope.append("fe.subject_scheme=e.subject_scheme")
                if {"department_key", "line_grain"} <= fact_cols:
                    evidence_scope.append(
                        "(CASE WHEN e.dept_line_max IS NOT NULL"
                        " THEN fe.department_key<>0 AND fe.line_grain<>'校线'"
                        " ELSE fe.department_key=0 AND fe.line_grain='校线' END)")
                if "total" in fact_cols:
                    evidence_expr = (
                        " (SELECT MIN(fe.evidence) FROM fact_score_line fe WHERE "
                        + " AND ".join(evidence_scope)
                        + " AND fe.total=COALESCE(e.dept_line_max, e.school_line)) AS evidence"
                    )
                else:
                    # 兼容已聚合的伴随库/测试底座：无原始 total 列时只能按 key 取证据。
                    evidence_expr = (
                        " (SELECT MIN(fe.evidence) FROM fact_score_line fe WHERE "
                        + " AND ".join(evidence_scope) + ") AS evidence"
                    )
                corpus_cur = src.execute(
                    "SELECT u.name, e.major_code, m.canonical_name, e.year,"
                    " e.subject_scheme, e.caliber,"
                    " COALESCE(e.dept_line_max, e.school_line) AS line_value,"
                    + evidence_expr +
                    " FROM v_score_line_effective e"
                    " JOIN dim_school u ON u.university_id = e.university_id"
                    " LEFT JOIN dim_major m ON m.code = e.major_code")
                caliber_cn = {"dept_line": "院线", "school_line_only": "校线(仅资格线)"}
                n_rows = 0
                ins_chunks = ("INSERT INTO chunks(content, school, year, checked_at,"
                              " source_path, source_url) VALUES(?,?,?,?,?,?)")
                ins_map = "INSERT INTO chunks_map(rid, school, year) VALUES(?,?,?)"

                # R2.2 根治：chunks.source_url 从 evidence 抽官方域直链（白名单外→None）。
                # 排除集含 ;| 及引号/括号/反斜杠——evidence 形态「url=…; quote=…」分号分隔（自测实抓尾部污染）。
                _src_url_re = re.compile(
                    r"https?://[^\s|\"'\);\\]+?\.(?:edu\.cn|ac\.cn|gov\.cn|chsi\.com\.cn)"
                    r"(?:[/?#][^\s|\"'\);\\]*)?")

                def _extract_source_url(evidence: str | None) -> str | None:
                    if not evidence:
                        return None
                    m = _src_url_re.search(evidence)
                    return m.group(0) if m else None

                def _corpus_row(r):
                    (name, code, mname, year, scheme, caliber, value, evidence) = r
                    cal = caliber_cn.get(caliber, caliber or "权威线")
                    ev_head = (evidence or "")[:160]
                    content = (f"{name} {code} {mname or ''} {year}年 {scheme}"
                               f" {cal} {value if value is not None else '未公布'}分"
                               + (f" 证据: {ev_head}" if ev_head else ""))
                    return (content, name, year, snapshot_checked_at,
                            f"v_score_line_effective/{code}",
                            _extract_source_url(evidence), len(content))

                # 语料源②：复试/录取难度（v_admission_difficulty——「计算机 复试」类查询）。
                # R1 P2-6：同样分批流式（方案「两处 fetchall」的另一半）。
                ad_cur = src.execute(
                    "SELECT university_name, year, major_code, major_name,"
                    " department_name, retest_line, n_retest, retest_avg,"
                    " n_admitted, admitted_avg, retest_ratio, line_trust"
                    " FROM v_admission_difficulty")

                def _ad_row(r):
                    (uname, year, code, mname, dept, rline, nrt, ravg,
                     nadm, aavg, ratio, trust) = r
                    content = (f"{uname} {code} {mname or ''} {year}年 {dept or ''}"
                               f" 复试{nrt if nrt is not None else '—'}人"
                               f" 复试线{rline if rline is not None else '—'}"
                               f" 均分{ravg if ravg is not None else '—'}"
                               f" 录取{nadm if nadm is not None else '—'}人"
                               f" 录取均分{aavg if aavg is not None else '—'}"
                               f" 复录比{ratio if ratio is not None else '—'}"
                               f"（{trust or ''}）")
                    return (content, uname, year, snapshot_checked_at,
                            f"v_admission_difficulty/{code}", None, len(content))

                def _flush(batch):
                    nonlocal n_rows
                    if not batch:
                        return
                    dst.executemany(ins_chunks,
                                    [(b[0], b[1], b[2], b[3], b[4], b[5])
                                     for b in batch])
                    base = n_rows
                    n_rows += len(batch)
                    dst.executemany(ins_map,
                                    [(base + i + 1, b[1], b[2])
                                     for i, b in enumerate(batch)])

                while True:
                    batch = [_corpus_row(r) for r in corpus_cur.fetchmany(2000)]
                    if not batch:
                        break
                    _flush(batch)
                corpus_cur.close()
                while True:
                    batch = [_ad_row(r) for r in ad_cur.fetchmany(2000)]
                    if not batch:
                        break
                    _flush(batch)
                ad_cur.close()
                # 与 build_v2_release.py 同款收尾：分批 INSERT 会留下 N 段索引，
                # 未合并时 MATCH 需扫全部段（177k 行实测 p50 13-17ms → optimize 后
                # 8.5ms）。VPS 换库后伴随库由本路径懒建，缺这步线上稳态停在慢档。
                dst.execute("INSERT INTO chunks(chunks) VALUES('optimize')")
                dst.execute("INSERT INTO meta VALUES('core_mtime', ?)", (stamp_key,))
                dst.execute("INSERT INTO meta VALUES('build_version', ?)",
                            (_FTS_BUILD_VERSION,))
                dst.execute("INSERT INTO meta VALUES('built_at', ?)",
                            (time.strftime("%Y-%m-%dT%H:%M:%S"),))
                dst.execute("INSERT INTO meta VALUES('n_rows', ?)", (str(n_rows),))
                dst.commit()
                # optimize 合并倒排段后留有大量 freelist 页（实测 ~5.35MB），VACUUM 回收
                dst.execute("VACUUM")
            finally:
                dst.close()
                src.close()
            try:
                os.replace(str(tmp), str(fts))
            except OSError:
                # Windows：旧 fts.db 仍被外部句柄占用等。本次降级为空结果，
                # 不把 OSError 抛给调用方（下一轮会重建）。
                _fts_cache_reset()
                return None
            _fts_mark(fts, stamp_key, _fts_fp(fts))
            return fts
        finally:
            # 异常/成功都清理本进程的唯一临时文件（成功时已被 os.replace 移走）
            for suf in ("", "-wal", "-shm", "-journal"):
                try:
                    Path(str(tmp) + suf).unlink()
                except OSError:
                    pass


def _like_escape(t: str) -> str:
    """LIKE 字面量转义（%/_/\\）——用户输入里的通配符不得放大成全匹配。"""
    return (str(t).replace("\\", "\\\\").replace("%", "\\%")
            .replace("_", "\\_"))


def _covers(chunks: list[dict], toks: list[str]) -> bool:
    """MATCH 片段是否已覆盖任一 weak 词（已覆盖则无需 LIKE 补充）。"""
    return any(any(t in (c.get("snippet") or "") for t in toks)
               for c in chunks)


def _merge_chunks(primary: list[dict], secondary: list[dict],
                  limit: int) -> tuple[list[dict], bool]:
    """primary 优先，secondary 按 rowid 去重补充，合并后截断到 limit。

    R1：两路 snippet 的定位词不同（MATCH 带「」、LIKE 居中 weak 词），
    不能用文本键去重；`_rid` 缺省时才退回 (source_path, snippet)。
    R2：两路各取 limit，合并不裁剪会放大到 2×limit。
    """
    def _key(c: dict):
        return c.get("_rid") or (c.get("source_path"), c.get("snippet"))

    seen = {_key(c) for c in primary}
    added = False
    for c in secondary:
        key = _key(c)
        if key in seen:
            continue
        primary.append(c)
        seen.add(key)
        added = True
    return primary[:limit], added


def _search(db: Path, school: str, year: int | None, query: str, limit: int,
            weak_toks: list | None = None) -> tuple[list[dict], str]:
    if year is not None and not 1990 <= int(year) <= 2100:   # R23：越界年（含溢出）
        raise ValueError(f"year 超出合理范围: {year}")
    con = _connect_ro(db)
    out: list[dict] = []
    kind = "none"
    try:
        # MATCH 路径：直接列过滤（实测 15–63ms → 0.6–0.9ms）。
        # 不能对这一路径用 chunks_map 子查询——FTS5 的 rowid IN 计划会先扫
        # MATCH 再逐行回查，多短语时 25–63ms。
        base = "school=?"
        base_params: list = [school]
        if year is not None:
            base += " AND year=?"
            base_params.append(year)

        phrases = re.findall(r'"([^"]+)"', query) or [query]
        if len(query) >= 3:
            sql = ("SELECT rowid AS rid, school, year, checked_at,"
                   " source_path, source_url,"
                   " snippet(chunks, 0, '「', '」', '…', 64) AS snip,"
                   " bm25(chunks) AS rank FROM chunks WHERE chunks MATCH ?"
                   f" AND {base} ORDER BY rank LIMIT ?")
            # 多短语 MATCH 空/语法错时逐级 drop 尾部短语重试（最弱短语最后丢）。
            for k in range(len(phrases), 0, -1):
                cand = " ".join(f'"{p}"' for p in phrases[:k])
                try:
                    rows = con.execute(sql, [cand] + base_params
                                       + [limit]).fetchall()
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    out = [_row(r) for r in rows]
                    break
            if out:
                kind = "match"

        # weak 词（2 字）在 trigram MATCH 里无效；仅当 MATCH 片段完全没有
        # weak 词覆盖时才走 LIKE OR 补充（已覆盖则保留 bm25 结果，不加噪声）。
        need_like = (not out) or bool(weak_toks and not _covers(out, weak_toks))
        if need_like:
            toks = ([t for t in (weak_toks or []) if len(t) >= 2][:4]
                    or [t for t in re.findall(r"[一-龥A-Za-z0-9]{2,}", query)
                        if len(t) >= 2][:6] or [query])
            toks = [str(t) for t in toks if str(t)]
            if toks:
                # 仅 LIKE 分支探测 chunks_map（MATCH 热路径零额外查询）。
                try:
                    con.execute("SELECT 1 FROM chunks_map LIMIT 1")
                    has_map = True
                except sqlite3.OperationalError:
                    has_map = False
                if has_map:
                    where = ("chunks.rowid IN (SELECT rid FROM chunks_map"
                             " WHERE school=?")
                    params = [school]
                    if year is not None:
                        where += " AND year=?"
                        params.append(year)
                    where += ")"
                else:
                    where = base
                    params = list(base_params)
                or_clause = " OR ".join("content LIKE ? ESCAPE '\\'"
                                        for _ in toks)
                sql = ("SELECT chunks.rowid AS rid, school, year, checked_at,"
                       " source_path, source_url,"
                       f" content FROM chunks WHERE {where} AND ({or_clause})"
                       " LIMIT ?")
                rows = con.execute(
                    sql, params + [f"%{_like_escape(t)}%" for t in toks]
                    + [limit]).fetchall()
                if rows:
                    like_out = []
                    for r in rows:
                        c = r["content"]
                        i = min((c.find(t) for t in toks if c.find(t) >= 0),
                                default=-1)
                        shown = 10 if i > 10 else 0
                        like_out.append({
                            "_rid": r["rid"],
                            "school": r["school"], "year": r["year"],
                            "checked_at": r["checked_at"],
                            "source_path": r["source_path"],
                            "source_url": r["source_url"],
                            "snippet": ("…" if shown else "")
                                       + c[max(0, i - shown):i + 60] + "…",
                        })
                    if out:
                        # C2：MATCH 已命中但缺 weak 覆盖 → LIKE 优先补入，
                        # MATCH 按 bm25 序去重补位；合并后受 limit 约束。
                        out, added = _merge_chunks(like_out, out, limit)
                        if added:
                            kind = "match+like"
                    else:
                        out = like_out[:limit]
                        kind = "like-or"
            # LIKE 也未命中时保留 MATCH 结果（若有），kind 仍为 match
    finally:
        _close_ro(con, db)
    for _c in out:                       # 内部去重键不外泄到 API/工具返回
        _c.pop("_rid", None)
    return out, kind


def _row(r) -> dict:
    return {
        "_rid": r["rid"],
        "school": r["school"], "year": r["year"], "checked_at": r["checked_at"],
        "source_path": r["source_path"], "source_url": r["source_url"],
        "snippet": r["snip"],
    }


# OPT-20261120 D4：查询侧关键词化（jieba 研究裁定：仅查询侧使用，不碰索引）。
# 失败时回退原正则切词路径——jieba 不可用不阻塞检索。
_FTS_STOP = {"多少", "请问", "一下", "看看", "历年", "走势", "情况", "如何",
             "怎么样", "对比", "区别", "介绍", "还能", "可以", "应该"}
# 校名简称 → 已有 school 全称，无需重复进关键词串
_FTS_SCHOOL_ALIAS = {"华科": "华中科技大学", "上交": "上海交通大学",
                     "东南": "东南大学", "武大": "武汉大学",
                     "中大": "中山大学", "东大": "东南大学",
                     "上大": "上海大学", "北师": "北京师范大学"}
# 时间表达不进关键词（trigram 匹配不到「近三年」连写）
_FTS_TIME_PAT = re.compile(
    r"^近[一二两三四五六七八九十\d]*年?$|^最近[一二两三四五六七八九十\d]+年?$|^历年$|^逐年$")
_JIEBA: dict = {"fn": None}


def _tokenizer():
    """jieba 懒加载（首调 0.73s 词典构建，create_app 预热挡在请求外）；
    不可用时回退正则切词（召回降级、功能不中断）。"""
    if _JIEBA["fn"] is None:
        try:
            import jieba
            jieba.setLogLevel(60)
            _JIEBA["fn"] = jieba.lcut_for_search
        except Exception:
            _JIEBA["fn"] = False
    if _JIEBA["fn"] is False:
        return None
    return _JIEBA["fn"]


def keywords_from_query(question: str, school: str | None,
                        year: int | None = None,
                        major_code: str | None = None,
                        weak_out: list | None = None) -> str:
    """自然语言问句 → FTS5 trigram MATCH 关键词串（引号短语 AND）。

    组成（优先级序）：school 全称 / major_code / 4·6 位数字 / jieba ≥3 字词。
    2 字词只进 LIKE 兜底候选；校名简称、时间词、停用词、与已收词的子串
    重复一律剔除。短语数封顶 6——短语越多 AND 交集越窄且越慢。
    返回形如 '"东南大学" "080300" "2023"'；无可用关键词时返回原文。
    weak_out（R1 P2-5）：传入 list 引用时把 2 字词写进去——调用方把它们
    传给 _search 的 LIKE 兜底（此前 weak 被收集后丢弃，2 字词两头落空）。
    """
    q = str(question or "")
    strong: list[str] = []
    weak: list[str] = []
    for t in (school, major_code, str(year) if year else None):
        if t and t not in strong:
            strong.append(str(t))
    cut = _tokenizer()
    toks = cut(q) if cut else re.findall(r"[一-龥A-Za-z0-9]{2,}", q)
    for raw in toks:
        t = str(raw).strip()
        if not t or t in _FTS_STOP or _FTS_TIME_PAT.match(t):
            continue
        if t == school or (_FTS_SCHOOL_ALIAS.get(t) in strong):
            continue
        if t.isdigit():
            if len(t) in (4, 6) and t not in strong:
                strong.append(t)
            continue
        if len(t) < 2:
            continue
        # 2 字词（含 KEEP2 核心词）不进 MATCH 串：trigram 对 <3 字短语匹配不到，
        # 短语留在串里只是无效占位（实测被 FTS5 忽略、AND 塔缩为其余短语）。
        # 它们只进 LIKE 兜底候选。
        if len(t) == 2:
            if not any(t in x or x in t for x in strong + weak):
                weak.append(t)
            continue
        if not any(t in x or x in t for x in strong):
            strong.append(t)
    # OPT-ALGO-S1：同义词按**原始分词**展开——408 这类 3 位统考码会被下方
    # 数字过滤（非 4/6 位一律丢弃）整段漏掉，事后从过滤 survivors 展开必漏。
    # 展开词只进 weak（LIKE OR 兜底候选），进 strong 会 AND 收窄 MATCH 交集
    # （2 字词塌缩同款风险）；排在既有 weak 之后，不强占 weak_out 前 4 席；
    # 缺/坏 synonyms.json = 原行为。
    for v in synonym_expand(toks):
        if v not in weak:
            weak.append(v)
    if weak_out is not None:
        weak_out.extend(weak[:4])
    if len(strong) >= 2:
        return " ".join(f'"{t}"' for t in strong[:6])
    if strong:
        return f'"{strong[0]}"'
    return q or (school or "")


@register("fts_search")
def fts_search(school: str, year: int | None, query: str,
               db_path: Path | None = None, limit: int = 8,
               weak_toks: list | None = None) -> dict:
    out = {"chunks": [], "tool": "fts_search"}
    if not school:
        out["error"] = "school 过滤强制：缺校名拒绝查询（防跨校串味）"
        return out
    if not query:
        out["error"] = "query 必填"
        return out
    db = Path(db_path) if db_path is not None else resolve_catalog_db(_DB)
    try:
        fts = ensure_fts_companion(db)
        if fts is None:
            out["error"] = "FTS 伴随库构建失败"
            return out
        # query 已是关键词串（含引号短语）则原样用；自然语言问句则先关键词化。
        # weak_toks 允许调用方把已提取的 2 字词传进来（graph 预关键词化路径）。
        weak = list(weak_toks or [])
        q = query if ('"' in query or len(query) < 3) \
            else keywords_from_query(query, school, year, weak_out=weak)
        out["chunks"], out["fts_query_kind"] = _search(
            fts, school, year, q, limit, weak_toks=weak)
        # fts_recall 留痕（D4 判据：检索结果可观测）
        out["fts_recall"] = 1 if out["chunks"] else 0
    except ValueError as e:
        out["error"] = str(e)
    except (sqlite3.Error, OSError) as e:
        _fts_cache_reset()       # fts.db 被删/损坏：fast path 不再放行坏路径
        out["error"] = f"db error: {e}"
    return out


def rerank_chunks(chunks: list[dict], query: str, school: str,
                  year: int | None, limit: int = 3) -> list[dict]:
    """R17 确定性重排：FTS 召回 → 规则打分取 top（600MB 内存红线内
    不引神经 reranker；分数 = 关键词覆盖 + 校名/年份命中 + 摘要信息量）。
    fts_search 的检索纪律（school 强制、year 不跨年）在召回层已保证。"""
    import re as _re
    if not chunks:
        return []
    toks = [t for t in _re.findall(r"[一-龥A-Za-z0-9]{2,}",
                                   query or "") if len(t) >= 2]
    scored = []
    for i, c in enumerate(chunks):
        text = (c.get("snippet") or "") + (c.get("source_path") or "")
        cov = sum(1 for t in toks if t in text)
        bonus = (2 if school and school in text else 0)
        bonus += (1 if year and str(year) in text else 0)
        score = cov * 2 + bonus - i * 0.5      # FTS 原序作微弱 tie-break
        scored.append((score, i, c))
    scored.sort(key=lambda x: -x[0])
    return [c for s, _, c in scored[:limit] if s > 0]
