# -*- coding: utf-8 -*-
"""W5-B 管理台三 tab 后端（PLAN-W5-REMAINING-20261130-01 阶段 B）。

只挂到独立管理台 `admin.create_admin_app`（127.0.0.1:8796 / tailscale 8451），
主站 `api.py` 不注册本模块任何路由——公网面零新增（沿用既有鉴权：admin token
+ CIDR 边界 + 独立限流）。

- **B1 数据中台** `/api/admin/data/overview`（GET，只读）：releases 台账、
  validate_db（meta_check）最近结果、check_freshness 六域、eval 走势、
  分区行数。本地 `kaoyan-data` 仓存在时展示台账；不存在（生产 VPS）自动
  降级为 catalog 元数据视图（meta_build/import_meta/meta_check）。
- **B2 爬取监控** `/api/admin/crawl/overview`（GET，只读）+ `/api/admin/crawl/draft`
  （POST，门控草稿）：产线台账（pipeline-data 批次目录）只读；草稿生成受
  新建 env `KAUYAN_ADMIN_LOCAL_DATA_OPS`（**默认 0 = 关闭**）门控，草稿只在
  响应体返回、零落盘、不跨机触发执行——执行永远由人持确认去 kaoyan-data 仓做。
- **B3 运维增强** `/api/admin/opsx/summary`（GET，只读）：备份产物清单、
  soak 水位（本地对应物或摘要，不 ssh 生产）、fast/deep lane 占比
  （ask_metrics_daily）、assets 存储水位。

数据源边界：`kaoyan-data` 只读访问（ro 连接/只列表），绝不写该仓；所有
聚合 fail-open（缺表/缺目录返回空 + 注记，不抛 500）。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import Form, HTTPException, Request

_TZ8 = timezone(timedelta(hours=8))
# routers/admin_w5.py → kaoyan-agent 仓库根（比 admin.py 深一层）
_ROOT = Path(__file__).resolve().parents[3]
_OV_LOCK = threading.Lock()
_OV_CACHE: dict[tuple, tuple[float, dict]] = {}
_SHA_CACHE: dict[tuple[str, float, int], str] = {}
_OV_TTL_S = 60.0

# ---------- 路径解析（全部请求期读 env，保留测试注入面） ----------


def local_data_dir() -> Path:
    """本地数据工程仓根（kaoyan-data）。缺省 ~/kaoyan-data；生产 VPS 不存在 → 降级。"""
    raw = (os.environ.get("KAUYAN_ADMIN_LOCAL_DATA_DIR") or "").strip()
    if raw:
        return Path(raw)
    return Path.home() / "kaoyan-data"


def backups_dir() -> Path:
    raw = (os.environ.get("KAUYAN_ADMIN_BACKUP_DIR")
           or os.environ.get("KAUYAN_BACKUP_DIR")
           or "/opt/kaoyan/data/backups").strip()
    return Path(raw)


def soak_log_path() -> Path:
    raw = (os.environ.get("KAUYAN_ADMIN_SOAK_LOG")
           or os.environ.get("KAUYAN_SOAK_LOG")
           or "/opt/kaoyan/soak/soak.log").strip()
    return Path(raw)


def eval_runs_dir() -> Path:
    raw = (os.environ.get("KAUYAN_ADMIN_EVAL_DIR") or "").strip()
    if raw:
        return Path(raw)
    return _ROOT / "_staging" / "eval_runs"


def catalog_db() -> Path:
    """catalog 库路径：请求期解析（KAUYAN_CATALOG_DB > KAUYAN_DB > data/system.db）。"""
    from ..config import catalog_db_path
    return catalog_db_path()


def _ops_gate_on() -> bool:
    """B2 草稿门控：默认关闭；只有显式 `1` 打开（保守白名单，非 0 即开的
    语义太宽，这里反着来——宁可默认关）。"""
    return (os.environ.get("KAUYAN_ADMIN_LOCAL_DATA_OPS", "0") or "0").strip() == "1"


def _ro(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True,
                          timeout=5)
    con.row_factory = sqlite3.Row
    return con


def _iso_now() -> str:
    return datetime.now(_TZ8).isoformat(timespec="seconds")


# ---------- B1：releases 台账 / validate / freshness / eval / 分区行数 ----------

_PARTITION_TABLES = (
    ("fact_plan_2027", "招生计划 2027"),
    ("fact_score_line", "院线分数"),
    ("fact_special_line", "专项线"),
    ("fact_retest_unit", "复试线（院系粒度）"),
    ("fact_admission_unit", "拟录取（院系粒度）"),
    ("fact_enrollment", "招生人数"),
    ("fact_enrollment_site", "招生人数（站点）"),
    ("fact_line_policy", "分数线政策"),
    ("fact_program_event", "专业事件"),
    ("fact_subject_change", "科目变更"),
    ("dim_school", "学校维表"),
    ("dim_major", "专业维表"),
    ("panel", "面板物化"),
)


def _releases_local(data_dir: Path) -> list[dict]:
    from .. import datahub
    return datahub.scan_manifests(data_dir)


def _integrity_local(data_dir: Path) -> list[dict]:
    out: list[dict] = []
    for p in sorted((data_dir / "manifests").glob("integrity_counts_*.txt")):
        try:
            lines = [ln[:160] for ln in p.read_text(
                encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        except OSError:
            continue
        out.append({"name": p.stem, "lines": lines[:40]})
    return out[-3:]


def _catalog_metadata(con: sqlite3.Connection) -> dict:
    """生产态降级视图：catalog 元数据（meta_build / import_meta / meta_check 汇总）。"""
    meta_build, import_meta = {}, {}
    try:
        meta_build = {r["key"]: str(r["value"])[:200] for r in con.execute(
            "select key, value from meta_build")}
    except sqlite3.OperationalError:
        pass
    try:
        import_meta = {r["key"]: str(r["value"])[:200] for r in con.execute(
            "select key, value from import_meta")}
    except sqlite3.OperationalError:
        pass
    return {"meta_build": meta_build, "import_meta": import_meta}


def _validate_rows(con: sqlite3.Connection) -> dict:
    """validate_db 最近结果：优先读 meta_check；新 catalog 包无 meta_check 时回退解析 meta_build 门禁。"""
    rows: list[dict] = []
    source = "meta_check"
    try:
        rows = [dict(r) for r in con.execute(
            "select check_id, check_name, status, substr(detail,1,200) detail,"
            " run_at from meta_check order by check_id")]
    except sqlite3.OperationalError:
        source = "meta_build"
        try:
            mb = {r["key"]: str(r["value"]) for r in con.execute(
                "select key, value from meta_build")}
        except sqlite3.OperationalError:
            mb = {}
        run_at = mb.get("built_at")
        if mb.get("integrity_check") or mb.get("gates"):
            if "integrity_check" in mb:
                ic = mb["integrity_check"]
                rows.append({"check_id": "MB_INTEGRITY", "check_name": "PRAGMA integrity_check",
                             "status": "PASS" if ic == "ok" else "FAIL",
                             "detail": ic, "run_at": run_at})
            if "quick_check" in mb:
                qc = mb["quick_check"]
                rows.append({"check_id": "MB_QUICK", "check_name": "PRAGMA quick_check",
                             "status": "PASS" if qc == "ok" else "FAIL",
                             "detail": qc, "run_at": run_at})
            try:
                gates = json.loads(mb.get("gates") or "{}")
            except Exception:
                gates = {}
            if isinstance(gates, dict):
                for idx, (k, v) in enumerate(sorted(gates.items()), 1):
                    if isinstance(v, bool):
                        rows.append({
                            "check_id": f"MB_G{idx:02d}",
                            "check_name": k,
                            "status": "PASS" if v else "FAIL",
                            "detail": f"{k}={v}",
                            "run_at": run_at,
                        })
        if not rows:
            return {"available": False, "items": [],
                    "note": "库内无 meta_check（旧库未记录 validate 结果）"}
    status = {"PASS": 0, "FAIL": 0, "INFO": 0, "SKIP": 0}
    for r in rows:
        status[r["status"]] = status.get(r["status"], 0) + 1
    return {"available": True, "items": rows, "summary": status, "source": source,
            "last_run_at": max((r["run_at"] or "" for r in rows), default=None)}


_FRESHNESS_CACHE: tuple[int, object] | None = None


def _freshness(db: Path) -> dict:
    """check_freshness 六域：复用 scripts/check_freshness.py 的 check()（只读
    ro 连接），单源不复制 SLA 矩阵。脚本缺失/异常 → error 行，不抛 500。"""
    global _FRESHNESS_CACHE
    script = _ROOT / "scripts" / "check_freshness.py"
    try:
        mtime_ns = script.stat().st_mtime_ns
        if _FRESHNESS_CACHE is not None and _FRESHNESS_CACHE[0] == mtime_ns:
            mod = _FRESHNESS_CACHE[1]
        else:
            spec = importlib.util.spec_from_file_location(
                "kaoyan_check_freshness_w5", script)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)          # 模块体只定义常量/函数，无副作用
            _FRESHNESS_CACHE = (mtime_ns, mod)
        rep = mod.check(Path(db), date.today())
        domains = rep.get("domains") or []
        return {"available": True, "as_of": rep.get("as_of"),
                "stale_count": len(rep.get("stale") or []),
                "domains": domains}
    except Exception as e:                    # noqa: BLE001 — fail-open 聚合
        return {"available": False, "domains": [],
                "note": f"freshness 巡检不可用：{type(e).__name__}"}


def _relevance_trend() -> dict:
    """O2/O7：确定性 relevance 报告走势（eval_relevance.py 产物）。"""
    d = eval_runs_dir()
    if not d.is_dir():
        return {"available": False, "items": [],
                "note": "eval_runs 目录不存在"}
    items: list[dict] = []
    for p in sorted(d.glob("*_relevance_report.json")):
        try:
            rep = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        overall = rep.get("overall") or {}
        if not isinstance(overall, dict) or "answer_relevance_det" not in overall:
            continue
        items.append({
            "stamp": rep.get("generated_at") or p.stem.split("_")[0],
            "file": p.name,
            "n": overall.get("n"),
            "must_answer_coverage": overall.get("must_answer_coverage"),
            "constraint_satisfaction": overall.get("constraint_satisfaction"),
            "answer_relevance_det": overall.get("answer_relevance_det"),
        })
    items.sort(key=lambda x: str(x["stamp"]))
    return {"available": bool(items), "items": items[-20:],
            "note": None if items else "无 relevance 报告"}


def _eval_trend() -> dict:
    """eval 走势：_staging/eval_runs/*_report.json（judge 双口径报告）。生产
    VPS 无 _staging → available=false（本仓本地中间产物，不部署）。"""
    d = eval_runs_dir()
    if not d.is_dir():
        return {"available": False, "items": [],
                "relevance": {"available": False, "items": []},
                "note": "eval_runs 目录不存在（生产态无 judge 报告）"}
    items: list[dict] = []
    for p in sorted(d.glob("*_report.json")):
        if p.name.endswith("_relevance_report.json"):
            continue
        try:
            rep = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        main = rep.get("main") or {}
        if not isinstance(main, dict) or "all_pass" not in main:
            continue
        variants = rep.get("variants") or {}
        items.append({
            "stamp": rep.get("stamp") or p.stem.split("_")[0],
            "file": p.name,
            "n": main.get("n"),
            "all_pass": main.get("all_pass"),
            "faithfulness": main.get("faithfulness"),
            "citation_precision": main.get("citation_precision"),
            "answer_relevance": main.get("answer_relevance"),
            "variants_caught": variants.get("caught"),
            "variants_n": variants.get("n"),
        })
    items.sort(key=lambda x: str(x["stamp"]))
    return {"available": bool(items), "items": items[-20:],
            "relevance": _relevance_trend(),
            "note": None if items else "无含 main 口径的 judge 报告"}


def _partitions(con: sqlite3.Connection) -> dict:
    out = []
    for table, label in _PARTITION_TABLES:
        try:
            n = con.execute(f"select count(*) from {table}").fetchone()[0]
            out.append({"table": table, "label": label, "rows": int(n),
                        "error": None})
        except sqlite3.OperationalError as e:
            if table == "panel":
                for alt in ("mv_score_panel", "v_score_line_effective"):
                    try:
                        n = con.execute(f"select count(*) from {alt}").fetchone()[0]
                        out.append({"table": table, "label": f"{label} ({alt})",
                                    "rows": int(n), "error": None})
                        break
                    except sqlite3.OperationalError:
                        continue
                else:
                    out.append({"table": table, "label": label, "rows": None,
                                "error": f"missing: {e}"[:80]})
            else:
                out.append({"table": table, "label": label, "rows": None,
                            "error": f"missing: {e}"[:80]})
    return {"items": out}


def build_data_overview() -> dict:
    data_dir = local_data_dir()
    has_repo = (data_dir / "manifests").is_dir()
    db = catalog_db()
    con = _ro(db) if db.is_file() else None
    try:
        validate = _validate_rows(con) if con else {
            "available": False, "items": [], "note": "catalog 库不存在"}
        partitions = _partitions(con) if con else {"items": []}
        catalog_meta = _catalog_metadata(con) if con else {}
        freshness = _freshness(db)
        return {
            "generated_at": _iso_now(),
            "mode": "local" if has_repo else "catalog_only",
            "data_dir": str(data_dir),
            "catalog_db": str(db),
            "releases": _releases_local(data_dir) if has_repo else [],
            "integrity": _integrity_local(data_dir) if has_repo else [],
            "degraded": None if has_repo else (
                "生产态：本地 kaoyan-data 仓不在本机，releases/integrity/eval "
                "降级为 catalog 元数据视图"),
            "validate": validate,
            "freshness": freshness,
            "eval": _eval_trend(),
            "partitions": partitions,
            "catalog_meta": catalog_meta,
        }
    finally:
        if con:
            con.close()


# ---------- B2：产线台账（只读）+ 门控草稿 ----------

_BATCH_KINDS = (
    ("backfill", "补抓"), ("purification", "提纯"), ("normalize", "规范化"),
    ("verify", "验收"), ("collect", "采集"), ("audit", "审计"),
    ("repair", "修复"), ("bench", "基准"), ("gaps", "缺口"),
    ("pitfalls", "复盘"), ("dp", "去重"), ("fts", "索引"),
    ("skill", "演练"), ("algo", "算法"),
)


def _classify_batch(name: str) -> str:
    low = name.lower()
    for prefix, label in _BATCH_KINDS:
        if low.startswith(prefix) or f"_{prefix}" in low:
            return label
    return "其他"


def _read_batch_summary(batch_dir: Path) -> dict | None:
    sfile = batch_dir / "summary.json"
    if not sfile.is_file():
        return None
    try:
        if sfile.stat().st_size > 262144:
            return None
        raw = json.loads(sfile.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return {k: raw[k] for k in ("status", "total", "ok", "done", "errors", "updated_at") if k in raw}
    except (OSError, ValueError):
        return None


def build_crawl_overview() -> dict:
    data_dir = local_data_dir()
    has_repo = data_dir.is_dir()
    batches: list[dict] = []
    if has_repo:
        pdir = data_dir / "pipeline-data"
        if pdir.is_dir():
            for p in sorted(pdir.iterdir()):
                if not p.is_dir():
                    continue
                try:
                    children = list(p.iterdir())
                except OSError:
                    continue
                top_bytes = 0
                for c in children:
                    try:
                        if c.is_file():
                            top_bytes += c.stat().st_size
                    except OSError:
                        continue
                entry = {
                    "name": p.name, "kind": _classify_batch(p.name),
                    "entries": len(children),
                    "top_mb": round(top_bytes / 1048576, 1),
                    "updated_at": datetime.fromtimestamp(
                        p.stat().st_mtime).isoformat(timespec="seconds"),
                }
                bs = _read_batch_summary(p)
                if bs:
                    entry["summary"] = bs
                batches.append(entry)
            batches.sort(key=lambda x: x["updated_at"], reverse=True)
            batches = batches[:40]
    summary: dict[str, int] = {}
    for b in batches:
        summary[b["kind"]] = summary.get(b["kind"], 0) + 1
    return {
        "generated_at": _iso_now(),
        "mode": "local" if has_repo else "catalog_only",
        "data_dir": str(data_dir) if has_repo else None,
        "note": None if has_repo else (
            "生产态：数据产线在本地 kaoyan-data 仓，本机（VPS）只保留只读说明，"
            "不做跨机访问"),
        "pipeline": batches,
        "summary": summary,
        "draft_gate": {"env": "KAUYAN_ADMIN_LOCAL_DATA_OPS",
                       "enabled": _ops_gate_on(), "default": "0"},
    }


_DRAFT_KINDS = {"gapfill": "缺口补抓", "refresh": "域数据刷新",
                "audit": "审计复核"}


def build_crawl_draft(kind: str, domain: str, school: str, major_code: str,
                      year: str, note: str) -> dict:
    """草稿生成：只组装文本草稿放进响应体，零落盘、零执行、零跨机调用。"""
    data_dir = local_data_dir()
    stamp = datetime.now(_TZ8).strftime("%Y%m%d")
    batch_hint = f"collect_{(domain or 'domain')}_{stamp}"
    params = {k: (v or "").strip()[:60]
              for k, v in (("domain", domain), ("school", school),
                           ("major_code", major_code), ("year", year),
                           ("note", note))}
    params = {k: v for k, v in params.items() if v}
    return {
        "draft_id": "d:" + uuid.uuid4().hex[:12],
        "created_at": _iso_now(),
        "kind": kind,
        "kind_label": _DRAFT_KINDS.get(kind, kind),
        "status": "draft",
        "requires_confirmation": True,
        "executed": False,
        "params": params,
        "suggested_batch": batch_hint,
        "data_dir": str(data_dir) if data_dir.is_dir() else None,
        "command_hint": (
            "人工确认后到 kaoyan-data 仓按其 WORKFLOW-AND-GATES 执行；"
            "本管理台仅生成草稿，不跨机触发、不代执行。"),
    }


# ---------- B3：备份 / soak / lane / assets ----------

def _backups() -> dict:
    d = backups_dir()
    if not d.is_dir():
        return {"available": False, "dir": str(d), "items": [],
                "note": "备份目录不在本机（生产在 VPS /opt/kaoyan/data/backups；"
                        "本接口不跨机读取）"}
    items = []
    for p in sorted(d.glob("*.zst")):
        try:
            st = p.stat()
        except OSError:
            continue
        items.append({"name": p.name,
                      "bytes": st.st_size,
                      "mb": round(st.st_size / 1048576, 1),
                      "modified": datetime.fromtimestamp(
                          st.st_mtime).isoformat(timespec="seconds"),
                      "kind": "full" if p.name.startswith("system")
                              else "runtime"})
    items.sort(key=lambda x: x["modified"], reverse=True)
    return {"available": True, "dir": str(d), "items": items[:20],
            "total": len(items)}


def _soak() -> dict:
    """soak 水位：只读本地对应物（env 可指到本地拉回的摘要文件）；绝不 ssh
    生产。解析口径与 scripts/check_soak.py 一致（JSONL：ts/rss_mb）。"""
    p = soak_log_path()
    if not p.is_file():
        return {"available": False, "path": str(p), "samples": None,
                "note": "soak 日志不在本机（生产 /opt/kaoyan/soak/soak.log；"
                        "本接口不 ssh 生产，可用本地摘要文件经 "
                        "KAUYAN_ADMIN_SOAK_LOG 注入）"}
    samples: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    samples.append(json.loads(line))
                except ValueError:
                    continue
    except OSError as e:
        return {"available": False, "path": str(p),
                "note": f"读取失败：{type(e).__name__}"}
    ts = [s.get("ts") for s in samples if s.get("ts")]
    rss = [float(s["rss_mb"]) for s in samples
           if isinstance(s.get("rss_mb"), (int, float))]
    out: dict = {"available": True, "path": str(p), "samples": len(samples),
                 "first_ts": ts[0] if ts else None,
                 "last_ts": ts[-1] if ts else None,
                 "rss_max_mb": max(rss) if rss else None,
                 "rss_last_mb": rss[-1] if rss else None}
    # 泄漏启发（同 check_soak：后半段均值 - 前半段均值）
    if len(rss) >= 24:
        half = len(rss) // 2
        early, late = rss[:half], rss[half:]
        drift = (sum(late) / len(late)) - (sum(early) / len(early))
        out["drift_mb"] = round(drift, 1)
        out["leak"] = drift > max(50.0, 0.2 * (sum(early) / len(early)))
    else:
        out["leak"] = None
        out["note"] = f"样本 {len(rss)} < 24：未满 24h，不做泄漏判定"
    # 最近 24h 采样数（窗口方向用 Python 算，不用 date('now')）
    try:
        cutoff = (datetime.now(_TZ8) - timedelta(hours=24)).isoformat()
        out["samples_24h"] = sum(1 for t in ts if str(t) >= cutoff)
    except Exception:                        # noqa: BLE001 — fail-open
        out["samples_24h"] = None
    return out


_LANE_TABLE = "ask_metrics_daily"


def _lane(db: Path, days: int) -> dict:
    """fast/deep lane 占比（W5b 双轨）：SUM(lane_fast_count/lane_deep_count)。"""
    day_from = (datetime.now(_TZ8) - timedelta(days=days - 1)).strftime(
        "%Y-%m-%d")
    if not db.is_file():
        return {"available": False, "fast": None, "deep": None,
                "note": "runtime 库不存在"}
    con = _ro(db)
    try:
        cols = {r[1] for r in con.execute(f"pragma table_info({_LANE_TABLE})")}
        if "lane_fast_count" not in cols or "lane_deep_count" not in cols:
            return {"available": False, "fast": None, "deep": None,
                    "note": "旧库无 lane_*_count 列（W5b 前的库）"}
        row = con.execute(
            f"select coalesce(sum(lane_fast_count),0),"
            f" coalesce(sum(lane_deep_count),0) from {_LANE_TABLE}"
            f" where day >= ?", (day_from,)).fetchone()
        series = [{"day": r["day"], "fast": int(r["fast"] or 0),
                   "deep": int(r["deep"] or 0)}
                  for r in con.execute(
                      f"select day, sum(lane_fast_count) fast,"
                      f" sum(lane_deep_count) deep from {_LANE_TABLE}"
                      f" where day >= ? group by day order by day",
                      (day_from,))]
    finally:
        con.close()
    fast, deep = int(row[0]), int(row[1])
    total = fast + deep
    return {"available": True, "days": days, "fast": fast, "deep": deep,
            "total": total,
            "deep_ratio": round(deep / total, 3) if total else None,
            "series": series}


def _assets(db: Path) -> dict:
    from ..assets_store import assets_root
    root = assets_root()
    rows = files = 0
    expired = None
    total_bytes = 0
    if db.is_file():
        con = _ro(db)
        try:
            rows = con.execute("select count(*) from assets").fetchone()[0]
            try:
                expired = con.execute(
                    "select count(*) from assets"
                    " where expires_at is not null and expires_at <= ?",
                    (_iso_now(),)).fetchone()[0]
            except sqlite3.OperationalError:
                expired = None
        except sqlite3.OperationalError:
            rows = 0
        finally:
            con.close()
    if root.is_dir():
        for p in root.rglob("*"):
            try:
                if p.is_file():
                    files += 1
                    total_bytes += p.stat().st_size
            except OSError:
                continue
            if files >= 200000:              # 防御上限
                break
    return {"available": True, "root": str(root), "rows": int(rows),
            "expired_rows": int(expired) if expired is not None else None,
            "files": files, "mb": round(total_bytes / 1048576, 1)}


def _cached_overview(key_parts: tuple, builder):
    now = time.monotonic()
    with _OV_LOCK:
        hit = _OV_CACHE.get(key_parts)
        if hit and (now - hit[0]) < _OV_TTL_S:
            return hit[1]
    val = builder()
    with _OV_LOCK:
        _OV_CACHE[key_parts] = (time.monotonic(), val)
    return val


def _cached_sha256(p: Path) -> str | None:
    try:
        st = p.stat()
    except OSError:
        return None
    ck = (str(p), st.st_mtime, st.st_size)
    with _OV_LOCK:
        if ck in _SHA_CACHE:
            return _SHA_CACHE[ck]
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    dig = h.hexdigest()
    with _OV_LOCK:
        _SHA_CACHE[ck] = dig
    return dig


def build_quality_overview() -> dict:
    """只读质量审计聚合（meta_quality / meta_build / 轻量卫生覆盖率，60s 懒缓存）。"""
    cat = catalog_db()
    try:
        st = cat.stat()
        mtime, size = st.st_mtime, st.st_size
    except OSError:
        return {"available": False, "generated_at": _iso_now(),
                "catalog_db": str(cat), "error": "catalog 库不存在"}

    def _compute() -> dict:
        con = _ro(cat)
        try:
            try:
                mb_rows = con.execute("SELECT key, value FROM meta_build").fetchall()
                mb = {r["key"]: r["value"] for r in mb_rows}
            except sqlite3.Error:
                mb = {}
            hygiene = None
            if mb.get("v10_9r1_hygiene"):
                try:
                    hygiene = json.loads(mb["v10_9r1_hygiene"])
                except Exception:
                    hygiene = None

            issues_summary: list[dict] = []
            recent_issues: list[dict] = []
            total_issues = 0
            try:
                for r in con.execute(
                    "SELECT issue_type, severity, COUNT(*) AS n FROM meta_quality GROUP BY 1,2 ORDER BY 3 DESC"
                ).fetchall():
                    n = int(r["n"])
                    total_issues += n
                    issues_summary.append({"issue_type": r["issue_type"],
                                           "severity": r["severity"], "count": n})
                for r in con.execute(
                    "SELECT issue_id, issue_type, severity, university_name, year, major_code, detail, suggested_action "
                    "FROM meta_quality ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, year DESC LIMIT 30"
                ).fetchall():
                    recent_issues.append(dict(r))
            except sqlite3.Error:
                pass

            def _q1(sql: str) -> int | None:
                try:
                    row = con.execute(sql).fetchone()
                    return int(row[0]) if row and row[0] is not None else 0
                except sqlite3.Error:
                    return None

            cov = {
                "total_schools": _q1("SELECT COUNT(*) FROM dim_school"),
                "schools_with_plan2027": _q1("SELECT COUNT(DISTINCT university_id) FROM fact_plan_2027"),
                "schools_with_retest": _q1("SELECT COUNT(DISTINCT university_id) FROM fact_retest_unit"),
                "plan2027_total": _q1("SELECT COUNT(*) FROM fact_plan_2027"),
                "plan2027_with_url": _q1("SELECT COUNT(*) FROM fact_plan_2027 WHERE COALESCE(source_url,'')<>''"),
                "province_area_nulls": _q1("SELECT COUNT(*) FROM dim_school WHERE province_area IS NULL"),
                "natline_dirty_status": _q1("SELECT COUNT(*) FROM dim_national_line WHERE value_status LIKE '%#%'"),
                "invalid_code_citable1": _q1("SELECT COUNT(*) FROM fact_score_line WHERE (major_code='000000' OR major_code LIKE '19%') AND citable=1"),
                "plan2027_degree_nulls": _q1("SELECT COUNT(*) FROM fact_plan_2027 WHERE degree_type IS NULL OR degree_type=''"),
            }
        finally:
            con.close()
        return {
            "available": True,
            "generated_at": _iso_now(),
            "catalog_db": str(cat),
            "release_version": mb.get("release_version"),
            "built_at": mb.get("built_at"),
            "backfill_tag": mb.get("backfill_tag"),
            "hygiene": hygiene,
            "coverage": cov,
            "total_issues": total_issues,
            "issues_summary": issues_summary,
            "recent_issues": recent_issues,
        }

    return _cached_overview(("quality", str(cat), mtime, size), _compute)


def build_forecast_overview() -> dict:
    """只读预测快照与回测监控（forecast.db + catalog SHA 对账，60s 懒缓存）。"""
    from ..config import forecast_db_path
    fdb = forecast_db_path()
    cat = catalog_db()
    try:
        fst = fdb.stat()
        fm, fs = fst.st_mtime, fst.st_size
    except OSError:
        return {"available": False, "generated_at": _iso_now(),
                "forecast_db": str(fdb), "error": "forecast.db 不存在"}
    try:
        cst = cat.stat()
        cm, cs = cst.st_mtime, cst.st_size
    except OSError:
        cm, cs = 0.0, 0

    def _compute() -> dict:
        con = _ro(fdb)
        try:
            try:
                meta = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM forecast_meta").fetchall()}
            except sqlite3.Error:
                meta = {}
            tier_counts: dict[str, int] = {}
            total_snapshots = 0
            try:
                for r in con.execute("SELECT COALESCE(risk_tier,'未知') AS t, COUNT(*) AS n FROM forecast_snapshots GROUP BY 1").fetchall():
                    n = int(r["n"])
                    tier_counts[str(r["t"])] = n
                    total_snapshots += n
            except sqlite3.Error:
                pass
            backtest_runs: list[dict] = []
            try:
                for r in con.execute(
                    "SELECT run_id, model_version, window_id, train_max_year, eval_year, n_eval, "
                    "mae, hit10, cov80, width80, created_at FROM forecast_backtest_runs "
                    "ORDER BY window_id, model_version"
                ).fetchall():
                    backtest_runs.append(dict(r))
            except sqlite3.Error:
                pass
        finally:
            con.close()

        cat_sha = _cached_sha256(cat) if cm else None
        exp_sha = meta.get("catalog_sha256")
        identity_match = bool(cat_sha and exp_sha and cat_sha == exp_sha)
        return {
            "available": True,
            "generated_at": _iso_now(),
            "forecast_db": str(fdb),
            "catalog_db": str(cat),
            "meta": meta,
            "identity": {
                "match": identity_match,
                "catalog_sha256": cat_sha,
                "forecast_catalog_sha256": exp_sha,
            },
            "total_snapshots": total_snapshots,
            "tier_counts": tier_counts,
            "backtest_runs": backtest_runs,
        }

    return _cached_overview(("forecast", str(fdb), fm, fs, str(cat), cm, cs), _compute)


def build_opsx_summary(db: Path, days: int) -> dict:
    days = max(1, min(int(days), 90))
    return {"generated_at": _iso_now(), "days": days,
            "backups": _backups(), "soak": _soak(),
            "lane": _lane(Path(db), days), "assets": _assets(Path(db))}


# ---------- 路由注册（只读为主；唯一 POST 是门控草稿，零副作用） ----------


def register_admin_w5_routes(app, db, limiter):
    from .. import admin as admin_mod          # 延迟导入防循环；保 monkeypatch 面
    api_limit = os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute")

    @app.get("/api/admin/data/overview")
    @limiter.limit(api_limit)
    def data_overview(request: Request):
        admin_mod._require_admin(request)
        return build_data_overview()

    @app.get("/api/admin/crawl/overview")
    @limiter.limit(api_limit)
    def crawl_overview(request: Request):
        admin_mod._require_admin(request)
        return build_crawl_overview()

    @app.post("/api/admin/crawl/draft")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    def crawl_draft(request: Request,
                    kind: str = Form(default="gapfill"),
                    domain: str = Form(default=""),
                    school: str = Form(default=""),
                    major_code: str = Form(default=""),
                    year: str = Form(default=""),
                    note: str = Form(default="")):
        admin_mod._require_admin(request)
        if not _ops_gate_on():
            raise HTTPException(
                status_code=403,
                detail="草稿通道未启用（KAUYAN_ADMIN_LOCAL_DATA_OPS 默认 0）；"
                       "本管理台不跨机触发执行")
        if kind not in _DRAFT_KINDS:
            raise HTTPException(status_code=400,
                                detail="kind 仅支持 " + "/".join(_DRAFT_KINDS))
        return build_crawl_draft(kind, domain, school, major_code, year, note)

    @app.get("/api/admin/opsx/summary")
    @limiter.limit(api_limit)
    def opsx_summary(request: Request, days: int = 14):
        admin_mod._require_admin(request)
        return build_opsx_summary(Path(db), days)

    @app.get("/api/admin/quality/overview")
    @limiter.limit(api_limit)
    def quality_overview(request: Request):
        admin_mod._require_admin(request)
        return build_quality_overview()

    @app.get("/api/admin/forecast/overview")
    @limiter.limit(api_limit)
    def forecast_overview(request: Request):
        admin_mod._require_admin(request)
        return build_forecast_overview()


def register_admin_hub_routes(app, db, limiter, require_admin):
    """W6 升级路由：DuckDB DataHub 与 httpx+trafilatura Crawl Monitor（新前缀不破坏 W5 契约）。"""
    api_limit = os.environ.get("KAUYAN_ADMIN_API_LIMIT", "30/minute")
    write_limit = os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute")

    def _fts_path() -> Path | None:
        raw = (os.environ.get("KAUYAN_OFFICIAL_FTS") or "").strip()
        if raw:
            return Path(raw)
        try:
            from ..tools import rag_engine as _re
            p = _re.resolve_official_fts_db()
            if p.is_file():
                return p
        except Exception:
            pass
        return Path(db).parent / "official_docs_v12.fts.db"

    def _fc_path() -> Path | None:
        raw = (os.environ.get("KAUYAN_FORECAST_DB") or "").strip()
        if raw:
            return Path(raw)
        return Path(db).parent / "forecast.db"

    @app.get("/api/admin/datahub/overview")
    @limiter.limit(api_limit)
    def datahub_overview(request: Request):
        require_admin(request)
        from .. import datahub, llm
        from ..tools import rag_engine
        out = datahub.build_datahub_overview(
            catalog_db(),
            forecast_db=_fc_path(),
            fts_db=_fts_path(),
            data_dir=local_data_dir(),
            rag_url=os.environ.get("KAUYAN_RAG_SIDECAR_URL"),
        )
        out["cache_telemetry"] = {
            "llm": llm.get_cache_metrics(),
            "rag": rag_engine.get_rag_cache_stats(),
        }
        return out

    @app.get("/api/admin/datahub/gaps")
    @limiter.limit(api_limit)
    def datahub_gaps(request: Request, province: str = "",
                     limit: int = 50, offset: int = 0):
        require_admin(request)
        from .. import datahub
        return datahub.query_school_gaps(
            catalog_db(), fts_db=_fts_path(), runtime_db=Path(db),
            province=province, limit=limit, offset=offset,
        )

    @app.get("/api/admin/datahub/coverage-matrix")
    @limiter.limit(api_limit)
    def datahub_coverage_matrix(request: Request):
        require_admin(request)
        from .. import datahub
        return datahub.query_coverage_matrix(catalog_db(), fts_db=_fts_path())

    @app.post("/api/admin/datahub/sql")
    @limiter.limit(write_limit)
    def datahub_readonly_sql(request: Request, sql: str = Form(default=""), max_rows: int = Form(default=200)):
        require_admin(request)
        from .. import datahub
        try:
            return datahub.run_readonly_sql(
                catalog_db(), sql,
                forecast_db=_fc_path(),
                fts_db=_fts_path(),
                max_rows=max_rows,
                timeout_s=2.0,
            )
        except TimeoutError as exc:
            raise HTTPException(status_code=408, detail=str(exc)) from exc
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/admin/monitor/overview")
    @limiter.limit(api_limit)
    def monitor_overview(request: Request):
        require_admin(request)
        from .. import crawl_monitor
        return crawl_monitor.build_monitor_overview(crawl_monitor.resolve_crawl_db())

    @app.post("/api/admin/monitor/targets")
    @limiter.limit(write_limit)
    def monitor_add_target(request: Request,
                           school: str = Form(default=""),
                           url: str = Form(...),
                           kind: str = Form(default="official"),
                           parser_mode: str = Form(default="html_links"),
                           interval_min: int = Form(default=360)):
        require_admin(request)
        from .. import crawl_monitor
        try:
            item = crawl_monitor.add_target(
                crawl_monitor.resolve_crawl_db(),
                school=school, url=url, kind=kind,
                parser_mode=parser_mode, interval_min=interval_min,
            )
            return {"ok": True, "item": item}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/admin/monitor/targets/batch")
    @limiter.limit(write_limit)
    def monitor_batch_targets(request: Request,
                              lines: str = Form(default=""),
                              kind: str = Form(default="official"),
                              parser_mode: str = Form(default="html_links"),
                              interval_min: int = Form(default=360)):
        """批量导入监控目标（每行 `学校|URL` 或纯 `URL`，限单次最多 200 条）。"""
        require_admin(request)
        from .. import crawl_monitor
        added = 0
        errors: list[str] = []
        raw_lines = [ln.strip() for ln in (lines or "").splitlines() if ln.strip()][:200]
        cdb = crawl_monitor.resolve_crawl_db()
        for ln in raw_lines:
            if "|" in ln:
                sch, u = ln.split("|", 1)
            elif "\t" in ln:
                sch, u = ln.split("\t", 1)
            else:
                sch, u = "", ln
            try:
                crawl_monitor.add_target(
                    cdb, school=sch.strip(), url=u.strip(),
                    kind=kind, parser_mode=parser_mode, interval_min=interval_min,
                )
                added += 1
            except ValueError as exc:
                errors.append(f"{ln[:80]}: {exc}")
        return {"ok": True, "added": added, "errors": errors[:20]}

    @app.post("/api/admin/monitor/targets/seed")
    @limiter.limit(write_limit)
    def monitor_seed_targets(request: Request, limit: int = Form(default=1500)):
        require_admin(request)
        from .. import crawl_monitor
        return crawl_monitor.seed_from_catalog(
            crawl_monitor.resolve_crawl_db(),
            catalog_db(), _fts_path(), limit=limit, runtime_db=Path(db),
        )

    @app.delete("/api/admin/monitor/targets/{target_id}")
    @limiter.limit(write_limit)
    def monitor_delete_target(request: Request, target_id: int):
        require_admin(request)
        from .. import crawl_monitor
        deleted = crawl_monitor.delete_target(
            crawl_monitor.resolve_crawl_db(), target_id,
        )
        if not deleted:
            raise HTTPException(status_code=404, detail="监控目标不存在")
        return {"ok": True}

    @app.post("/api/admin/monitor/probe")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "30/minute"))
    async def monitor_probe_now(request: Request,
                                limit: int = Form(default=5),
                                target_id: int | None = Form(default=None)):
        require_admin(request)
        from .. import crawl_monitor
        return await crawl_monitor.run_due_probes_async(
            crawl_monitor.resolve_crawl_db(),
            limit=limit,
            target_id=target_id,
            runtime_db=Path(db),
            concurrency=5,
        )

    @app.post("/api/admin/monitor/probe-rust")
    @limiter.limit(os.environ.get("KAUYAN_ADMIN_WRITE_LIMIT", "10/minute"))
    async def monitor_probe_rust(request: Request, limit: int = Form(default=60)):
        """调用本地 crawl-rs.exe (Strategy S) 并发抓取到期监控目标并回灌 Link-Set Diff。"""
        require_admin(request)
        from starlette.concurrency import run_in_threadpool
        from .. import crawl_monitor
        return await run_in_threadpool(
            crawl_monitor.run_crawl_rs_single_cycle,
            crawl_monitor.resolve_crawl_db(),
            runtime_db=Path(db),
            limit=limit,
        )

    @app.get("/api/admin/monitor/fleet-plan")
    @limiter.limit(api_limit)
    def monitor_fleet_plan(request: Request, limit: int = 5000):
        """生成 5-VPS 集群编排清单（调用 crawl-rs ctl plan，只输出清单不连 SSH）。"""
        require_admin(request)
        from .. import crawl_monitor
        return crawl_monitor.build_fleet_dispatch_plan(
            crawl_monitor.resolve_crawl_db(), limit=limit,
        )

    @app.get("/api/admin/monitor/fleet-telemetry")
    @limiter.limit(api_limit)
    def monitor_fleet_telemetry(request: Request):
        """只读返回 5-VPS 舰队节点规格、固定域绑定数量与异常分布。"""
        require_admin(request)
        from .. import crawl_monitor
        return crawl_monitor.get_fleet_telemetry(crawl_monitor.resolve_crawl_db())

    @app.post("/api/admin/monitor/dispatch-fleet")
    @limiter.limit(write_limit)
    async def monitor_dispatch_fleet(
        request: Request,
        limit: int = Form(default=2000),
        dry_run: bool = Form(default=True),
    ):
        """通过原生 HTTP POST /v1/tasks 向 5-VPS Rust Controller 派发任务（默认 dry_run 预览）。"""
        require_admin(request)
        from starlette.concurrency import run_in_threadpool
        from .. import crawl_monitor
        return await run_in_threadpool(
            crawl_monitor.dispatch_to_fleet_controller,
            crawl_monitor.resolve_crawl_db(),
            limit=limit,
            dry_run=dry_run,
        )

    @app.post("/api/admin/monitor/apply-seasonal")
    @limiter.limit(write_limit)
    async def monitor_apply_seasonal(
        request: Request,
        dry_run: bool = Form(default=False),
    ):
        """按当前考研月份为所有启用监控目标应用季节性自适应轮询间隔。"""
        require_admin(request)
        from starlette.concurrency import run_in_threadpool
        from .. import crawl_monitor
        return await run_in_threadpool(
            crawl_monitor.apply_seasonal_intervals,
            crawl_monitor.resolve_crawl_db(),
            dry_run=dry_run,
        )

    @app.post("/api/admin/monitor/heal")
    @limiter.limit(write_limit)
    async def monitor_heal(request: Request, dry_run: bool = Form(default=False)):
        """分级自愈连续异常的监控目标（403/412→VPS节点，404/失联→备选URL替换/退避/归档）。"""
        require_admin(request)
        from starlette.concurrency import run_in_threadpool
        from .. import crawl_monitor
        return await run_in_threadpool(
            crawl_monitor.heal_failing_targets,
            crawl_monitor.resolve_crawl_db(),
            catalog_db=catalog_db(),
            fts_db=_fts_path(),
            dry_run=dry_run,
        )
