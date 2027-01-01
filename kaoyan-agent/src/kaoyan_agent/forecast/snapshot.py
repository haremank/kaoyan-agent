# -*- coding: utf-8 -*-
"""P0-B 离线 forecast_snapshot 生成器与独立 forecast.db 持久化。

核心原则：
- 与 catalog.db / runtime.db / ephemeral.db 物理隔离，仅以 mode=ro 读取源库；
- 输出分位数区间（w_q10/q50/q90 + 参考裸分）、5 级离散风险档位、
  规则门控弃权原因（k<=10 / n_hist<2 / 无有效院线）、完备度与证据指针；
- 不输出未校准的精确小数录取/调剂概率。
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


from .backtest import (
    M1RollingMedian,
    M2NumpyQuantileCQR,
    M3LightGBMQuantileCQR,
    M4AnchorResidualCQR,
    M5RegimeCQRTail,
    M6HierNonlinearCQRTail,
    M7CompactSplitCQRTail,
    build_transitions,
)
from .contract import (
    FEATURE_VERSION,
    TARGET_CONTRACT_VERSION,
    build_pit_features,
    extract_target_panel,
)
from .identity import catalog_identity

RISK_TIERS = (
    "高波动/高位风险",
    "震荡观察",
    "中位稳健",
    "低位回补观察",
    "数据不足弃权",
)

_FORECAST_DDL = """
CREATE TABLE IF NOT EXISTS forecast_meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS forecast_backtest_runs(
  run_id TEXT PRIMARY KEY,
  model_version TEXT NOT NULL,
  window_id TEXT NOT NULL,
  train_max_year INTEGER NOT NULL,
  eval_year INTEGER NOT NULL,
  n_eval INTEGER NOT NULL,
  mae REAL NOT NULL,
  hit10 REAL NOT NULL,
  cov80 REAL NOT NULL,
  width80 REAL NOT NULL,
  subgroups_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS forecast_snapshots(
  target_year INTEGER NOT NULL,
  university_id INTEGER NOT NULL,
  school_name TEXT NOT NULL,
  major_code TEXT NOT NULL,
  major_name TEXT NOT NULL,
  subject_scheme TEXT NOT NULL,
  line_type TEXT NOT NULL,
  nat_line_region TEXT NOT NULL,
  nat_line_ref INTEGER,
  as_of_date TEXT NOT NULL,
  data_snapshot_id TEXT NOT NULL,
  feature_version TEXT NOT NULL,
  model_version TEXT NOT NULL,
  w_q10 REAL,
  w_q50 REAL,
  w_q90 REAL,
  w_iqr REAL,
  raw_q10_ref REAL,
  raw_q50_ref REAL,
  raw_q90_ref REAL,
  nat_line_ref_year INTEGER,
  risk_tier TEXT NOT NULL,
  abstain_reason TEXT,
  n_hist_years INTEGER NOT NULL,
  hist_years_json TEXT NOT NULL,
  latest_year INTEGER,
  latest_w REAL,
  plan_count_latest INTEGER,
  completeness_score REAL NOT NULL,
  completeness_flags_json TEXT NOT NULL,
  evidence_refs_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  full_score_scale INTEGER NOT NULL DEFAULT 500,
  qualitative_signal TEXT,
  shock_drivers_json TEXT,
  national_line_pegged INTEGER NOT NULL DEFAULT 0,
  retest_ratio REAL,
  admitted_avg REAL,
  plan_count_next INTEGER,
  exempt_ratio REAL,
  subj_change_2027 TEXT,
  mcda_forbid_safe INTEGER NOT NULL DEFAULT 0,
  p_boom REAL,
  p_bust REAL,
  w_q25 REAL,
  w_q75 REAL,
  raw_q25_ref REAL,
  raw_q75_ref REAL,
  w_base_med REAL,
  w_sigma_eb REAL,
  raw_base_ref REAL,
  reversion_tag TEXT,
  z_pred_vs_base REAL,
  exam_type TEXT,
  discipline_grade TEXT,
  first_choice_ratio REAL,
  is_new_prior INTEGER NOT NULL DEFAULT 0,
  new_prog_class TEXT,
  p_yoy_boom REAL,
  p_yoy_bust REAL,
  PRIMARY KEY (target_year, university_id, major_code, subject_scheme, model_version)
);
CREATE INDEX IF NOT EXISTS idx_fs_school_major
  ON forecast_snapshots(school_name, major_code, target_year);
CREATE INDEX IF NOT EXISTS idx_fs_risk_tier
  ON forecast_snapshots(risk_tier, target_year);
CREATE INDEX IF NOT EXISTS idx_fs_rank_bust
  ON forecast_snapshots(target_year, abstain_reason, p_bust DESC);
CREATE INDEX IF NOT EXISTS idx_fs_rank_boom
  ON forecast_snapshots(target_year, abstain_reason, p_boom DESC);
CREATE INDEX IF NOT EXISTS idx_fs_rank_iqr
  ON forecast_snapshots(target_year, abstain_reason, w_iqr DESC);
"""


def _classify_risk_and_abstain(
    feat: dict[str, Any],
    q10: float,
    q50: float,
    q90: float,
    *,
    p_boom: float | None = None,
    p_bust: float | None = None,
    allow_mid_small_pool: bool = False,
) -> tuple[str, str | None, str, bool]:
    """四门禁规则弃权 + 5 级风险档 + C 端四档定性信号（不暴露裸小数概率）+ 禁保开关。"""
    n_hist = int(feat["n_hist"])
    pk = feat.get("plan_count_latest")
    pk_next = feat.get("plan_count_next")
    ex_ratio = feat.get("exempt_ratio")
    subj_next = str(feat.get("subj_change_next_type") or "")
    scale = int(feat.get("full_score_scale") or 500)
    sc = 0.6 if scale == 300 else 1.0

    # 门禁 0：停招/陈旧专业（最新有效年 <= cutoff_year - 3 且不在 2027 活跃招生计划内）
    if int(feat.get("latest_year") or 9999) <= int(feat.get("_cutoff_year") or 2026) - 3 and feat.get("_in_plan_next") is False:
        return "数据不足弃权", "stale_inactive_major", "近三年无新线暂不出具", True
    # 门禁 1：小样本/小招考池硬弃权（保持契约与 MCDA 禁保一致，但 snapshot 仍保留已算出的区间供前端「小名额参考」展示）
    small_pool_wide = False
    if pk_next is not None and int(pk_next) <= 3:
        return "数据不足弃权", "plan_next<=3", "小名额参考（拟招≤3人·禁保）", True
    if pk is not None and int(pk) <= 10 and (pk_next is None or int(pk_next) <= 10):
        can_release = allow_mid_small_pool and int(pk) >= 5 and n_hist >= 4 and (pk_next is None or int(pk_next) >= 5)
        if not can_release:
            return "数据不足弃权", "small_pool_k<=10", "小名额参考（计划≤10人·禁保）", True
        small_pool_wide = True
    # 门禁 2：历史有效年份 < 2（新建专业三分类先验仍保留区间并标明禁保）
    new_cls_g = str(feat.get("new_prog_class") or "mature")
    if n_hist < 2:
        if n_hist == 1 and new_cls_g == "true_new_hot":
            return "数据不足弃权", "new_program_prior", "热门新设（双尾高波动·禁保）", True
        if n_hist == 1 and new_cls_g == "true_new_std":
            return "数据不足弃权", "new_program_prior", "新建参考（低分观察·禁保）", True
        return "数据不足弃权", "n_hist<2", "数据不足暂不出具区间", True
    # 门禁 3：跨大类「换课」改考（历史可比口径断裂，实证 80% 极端剧烈波动）
    if subj_next == "换课":
        return "高波动/高位风险", "subject_change_huanke", "剧烈波动预警", True

    width = float(q90 - q10)
    dw = float(feat.get("dw_lag1") or 0.0)
    is_pegged = bool(feat.get("national_line_pegged"))
    if q50 >= 90.0 * sc or width >= 35.0 * sc or q90 >= 110.0 * sc:
        tier = "高波动/高位风险"
    elif q50 <= 15.0 * sc and width < 30.0 * sc and (
        not is_pegged or dw <= -8.0 * sc or (p_bust is not None and float(p_bust) >= 0.25)
    ):
        tier = "低位回补观察"
    elif (
        width >= 24.0 * sc
        or abs(dw) >= 15.0 * sc
        or feat.get("has_subj_change_past")
        or bool(subj_next)
    ):
        tier = "震荡观察"
    else:
        tier = "中位稳健"

    # C 端定性信号（不裸露小数概率；严格区分真爆冷、高位击穿下沿、高位回调回归均值）
    rev_tag = str(feat.get("_reversion_tag") or "")
    new_cls = str(feat.get("new_prog_class") or "mature")
    if new_cls == "true_new_hot" and n_hist <= 1:
        qual = "热门新设（双尾高波动·禁保）"
    elif new_cls == "true_new_std" and n_hist <= 1:
        qual = "新建参考（低分观察·禁保）"
    elif p_boom is not None and p_bust is not None:
        pb_f, pu_f = float(p_boom), float(p_bust)
        if rev_tag:
            if subj_next in ("真改考", "408改自命题", "换课") or (pb_f >= 0.28 and pu_f >= 0.28):
                qual = "剧烈波动预警"
            elif rev_tag == "revert_break_low":
                qual = "高位击穿下沿（观察捡漏）"
            elif rev_tag == "revert_down" and pu_f < 0.30:
                qual = "高位回调（回归均值）"
            elif rev_tag == "true_bust" or (pu_f >= 0.30 and pu_f >= pb_f + 0.05):
                qual = "潜在爆冷机会"
            elif rev_tag == "true_boom" or (pb_f >= 0.30 and pb_f >= pu_f + 0.05):
                qual = "涨分高风险"
            elif width >= 26.0 * sc or small_pool_wide or bool(subj_next):
                qual = "剧烈波动预警"
            else:
                qual = "历年走势平稳"
        else:
            if subj_next in ("真改考", "408改自命题", "换课") or (pb_f >= 0.22 and pu_f >= 0.20):
                qual = "剧烈波动预警"
            elif (pb_f >= 0.18 and pb_f >= pu_f + 0.03) or (
                q50 >= 90.0 * sc and dw >= -5.0 * sc and pu_f < 0.22
            ):
                qual = "涨分高风险"
            elif (pu_f >= 0.22 and pu_f >= pb_f + 0.02) or (tier == "低位回补观察" and dw <= -5.0 * sc):
                qual = "潜在爆冷机会"
            elif width >= 26.0 * sc or small_pool_wide or bool(subj_next):
                qual = "剧烈波动预警"
            else:
                qual = "历年走势平稳"
    else:
        qual = {
            "高波动/高位风险": "涨分高风险",
            "震荡观察": "剧烈波动预警",
            "低位回补观察": "潜在爆冷机会",
            "中位稳健": "历年走势平稳",
        }.get(tier, "历年走势平稳")

    forbid_safe = bool(
        small_pool_wide
        or (pk_next is not None and int(pk_next) <= 5)
        or (ex_ratio is not None and float(ex_ratio) >= 0.75)
        or (subj_next in ("真改考", "408改自命题", "改考408"))
        or (p_boom is not None and float(p_boom) >= 0.45)
    )
    return tier, None, qual, forbid_safe


def _completeness(feat: dict[str, Any]) -> tuple[float, list[str]]:
    flags: list[str] = []
    n_hist = int(feat["n_hist"])
    score = 0.0
    if n_hist >= 3:
        score += 0.45
    elif n_hist == 2:
        score += 0.25
        flags.append("short_history_2y")
    else:
        score += 0.10
        flags.append("single_year_only")

    lt = str(feat["line_type"])
    if lt == "dept_line":
        score += 0.25
    elif lt == "school_line_only":
        score += 0.15
        flags.append("school_line_only")
    else:
        score += 0.10
        flags.append("dept0_line")

    if int(feat.get("n_dept_lines") or 0) > 1 and float(feat.get("dept_spread") or 0.0) > 0:
        flags.append("multi_dept_min_collapsed")
    else:
        score += 0.10

    if feat.get("plan_count_latest") is not None:
        score += 0.20
    else:
        flags.append("missing_plan_count")

    return round(min(1.0, max(0.0, score)), 3), flags


def _instantiate_model(model_version: str):
    if model_version == M7CompactSplitCQRTail.name:
        return M7CompactSplitCQRTail()
    if model_version == M6HierNonlinearCQRTail.name:
        return M6HierNonlinearCQRTail()
    if model_version == M5RegimeCQRTail.name:
        return M5RegimeCQRTail()
    if model_version == M4AnchorResidualCQR.name:
        return M4AnchorResidualCQR()
    if model_version == M3LightGBMQuantileCQR.name and M3LightGBMQuantileCQR.available():
        return M3LightGBMQuantileCQR()
    if model_version == M2NumpyQuantileCQR.name:
        return M2NumpyQuantileCQR()
    return M1RollingMedian()


def _catalog_snapshot_id(con: sqlite3.Connection) -> str:
    try:
        rows = dict(con.execute("SELECT key, value FROM meta_build").fetchall())
        built = rows.get("built_at") or rows.get("schema_version") or "unknown"
        return str(built)
    except sqlite3.Error:
        return "unknown"


def _source_catalog_path(con: sqlite3.Connection) -> Path | None:
    """从只读连接反推 main 库文件路径；内存库返回 None。"""
    try:
        for _seq, name, file in con.execute("PRAGMA database_list").fetchall():
            if name == "main" and file:
                return Path(file)
    except sqlite3.Error:
        pass
    return None


def generate_forecast_snapshot(
    source_con: sqlite3.Connection,
    out_db_path: Path,
    *,
    target_year: int = 2027,
    cutoff_year: int = 2026,
    model_version: str = M1RollingMedian.name,
    backtest_report: dict[str, Any] | None = None,
    major_prefix: str = "08",
    as_of_date: str | None = None,
    catalog_path: str | Path | None = None,
    catalog_sha256: str | None = None,
    catalog_built_at: str | None = None,
) -> dict[str, Any]:
    """读取只读源库，训练截至 cutoff_year 的模型并生成离线 forecast.db。

    F1：快照必须携带源目录库的不可变身份。优先使用显式 catalog_path；
    否则从连接反推 main 库文件。无法取得指纹时仍生成，但查询侧会判 version_unknown。
    """
    as_of = as_of_date or time.strftime("%Y-%m-%d")
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    snap_id = _catalog_snapshot_id(source_con)

    resolved_catalog = Path(catalog_path) if catalog_path is not None else _source_catalog_path(source_con)
    cid = catalog_identity(resolved_catalog) if resolved_catalog is not None else {
        "available": False,
        "sha256": None,
        "size": None,
        "built_at": None,
        "release_version": None,
    }
    if catalog_sha256 is None:
        catalog_sha256 = cid.get("sha256")
    if catalog_built_at is None:
        catalog_built_at = cid.get("built_at") or snap_id

    valid_rows, abstain_rows = extract_target_panel(
        source_con, major_prefix=major_prefix, max_year=cutoff_year
    )
    use_shocks = (
        str(model_version) in (
            M5RegimeCQRTail.name,
            M6HierNonlinearCQRTail.name,
            M7CompactSplitCQRTail.name,
        )
        or str(major_prefix).lower() in ("all", "*")
    )
    feats_map = build_pit_features(
        valid_rows,
        source_con,
        cutoff_year=cutoff_year,
        include_known_shocks_for_year=(target_year if use_shocks else None),
    )

    # 严格 PIT 训练：fit <= cutoff_year - 1，Conformal 校准 == cutoff_year
    all_trans = build_transitions(
        valid_rows,
        source_con,
        max_target_year=cutoff_year,
        include_known_shocks=use_shocks,
    )
    train_s = [s for s in all_trans if s["eval_year"] < cutoff_year]
    cal_s = [s for s in all_trans if s["eval_year"] == cutoff_year]

    model = _instantiate_model(model_version)
    model.fit(train_s, cal_s)
    used_model_version = model.name

    keys = sorted(feats_map)
    feats_list = [feats_map[k] for k in keys]
    if hasattr(model, "predict_full"):
        full_pred = model.predict_full(feats_list)
        q10_arr, q50_arr, q90_arr = full_pred["q10"], full_pred["q50"], full_pred["q90"]
        q25_arr = full_pred.get("q25")
        q75_arr = full_pred.get("q75")
        p_boom_arr = full_pred.get("p_boom")
        p_bust_arr = full_pred.get("p_bust")
        p_yoy_boom_arr = full_pred.get("p_yoy_boom")
        p_yoy_bust_arr = full_pred.get("p_yoy_bust")
        rev_tags_list = full_pred.get("reversion_tag") or ["" for _ in feats_list]
        z_base_list = full_pred.get("z_pred_vs_base") or [None for _ in feats_list]
        drivers_list = full_pred.get("drivers") or [[] for _ in feats_list]
    else:
        q10_arr, q50_arr, q90_arr = model.predict(feats_list)
        q25_arr, q75_arr = None, None
        p_boom_arr, p_bust_arr = None, None
        p_yoy_boom_arr, p_yoy_bust_arr = None, None
        rev_tags_list = ["" for _ in feats_list]
        z_base_list = [None for _ in feats_list]
        drivers_list = [[] for _ in feats_list]

    disc_scope = "all" if str(major_prefix).strip().lower() in ("all", "*") else f"{major_prefix}*"

    out_db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_db_path.with_suffix(".db.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    con = sqlite3.connect(str(tmp_path))
    try:
        con.executescript(_FORECAST_DDL)
        con.executemany(
            "INSERT OR REPLACE INTO forecast_meta(key, value) VALUES(?, ?)",
            [
                ("schema_version", "4"),
                ("discipline_scope", disc_scope),
                ("target_contract_version", TARGET_CONTRACT_VERSION),
                ("feature_version", FEATURE_VERSION),
                ("model_version", used_model_version),
                ("data_snapshot_id", snap_id),
                ("catalog_sha256", catalog_sha256 or ""),
                ("catalog_content_sha256", str(cid.get("content_sha256") or "")),
                ("catalog_built_at", str(catalog_built_at or "")),
                ("catalog_file_size", str(cid.get("size") or "")),
                ("as_of_date", as_of),
                ("cutoff_year", str(cutoff_year)),
                ("target_year", str(target_year)),
                ("generated_at", now_iso),
            ],
        )

        if backtest_report and backtest_report.get("windows"):
            bt_rows = []
            for w in backtest_report["windows"]:
                m_res = w["models"].get(used_model_version) or next(iter(w["models"].values()))
                all_m = m_res["all"]
                sg_payload = dict(m_res["subgroups"])
                if m_res.get("tail_metrics"):
                    sg_payload["_tail_metrics"] = m_res["tail_metrics"]
                bt_rows.append((
                    f"{used_model_version}:{w['window_id']}",
                    used_model_version,
                    w["window_id"],
                    int(w["train_max_year"]),
                    int(w["eval_year"]),
                    int(all_m["n"]),
                    float(all_m["mae"]),
                    float(all_m["hit10"]),
                    float(all_m["cov80"]),
                    float(all_m["width80"]),
                    json.dumps(sg_payload, ensure_ascii=False),
                    now_iso,
                ))
            con.executemany(
                "INSERT OR REPLACE INTO forecast_backtest_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                bt_rows,
            )

        snap_rows = []
        valid_pairs_seen: set[tuple[int, str, str]] = set()
        tier_counts: dict[str, int] = {t: 0 for t in RISK_TIERS}

        active_plan_next: set[tuple[int, str]] | None = None
        try:
            if source_con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_plan_2027'"
            ).fetchone() and int(target_year) == 2027:
                active_plan_next = {
                    (int(u), str(m))
                    for u, m in source_con.execute(
                        "SELECT DISTINCT university_id, major_code FROM fact_plan_2027"
                    ).fetchall()
                }
        except sqlite3.Error:
            active_plan_next = None

        for idx_f, (f, q10, q50, q90) in enumerate(zip(feats_list, q10_arr, q50_arr, q90_arr)):
            f["_cutoff_year"] = int(cutoff_year)
            if active_plan_next is not None:
                f["_in_plan_next"] = (int(f["university_id"]), str(f["major_code"])) in active_plan_next
            q10_f = round(float(q10), 2)
            q50_f = round(float(q50), 2)
            q90_f = round(float(q90), 2)
            if not (q10_f <= q50_f <= q90_f):
                q10_f = min(q10_f, q50_f)
                q90_f = max(q90_f, q50_f)
            nat_ref = int(round(float(f["nat_line_ref_latest"])))
            pb = float(p_boom_arr[idx_f]) if p_boom_arr is not None else None
            pu = float(p_bust_arr[idx_f]) if p_bust_arr is not None else None
            q25_f = round(float(q25_arr[idx_f]), 2) if q25_arr is not None else None
            q75_f = round(float(q75_arr[idx_f]), 2) if q75_arr is not None else None
            if q25_f is not None:
                q25_f = max(q10_f, min(q50_f, q25_f))
            if q75_f is not None:
                q75_f = min(q90_f, max(q50_f, q75_f))
            drv = drivers_list[idx_f] if idx_f < len(drivers_list) else []
            f["_reversion_tag"] = rev_tags_list[idx_f] if idx_f < len(rev_tags_list) else ""
            # 对真正的新建专业（n_hist==1 且非拆码/非停招），附加三分类经验先验区间（仍严格 forbid_safe=True）
            _is_new_prior = 0
            _new_cls = str(f.get("new_prog_class") or "mature")
            if int(f["n_hist"]) == 1 and _new_cls in ("true_new_std", "true_new_hot") and f.get("_in_plan_next") is not False:
                _peer_w = float(f.get("peer_w_school") or f["w_lag1"])
                _sc_p = 0.6 if int(f.get("full_score_scale") or 500) == 300 else 1.0
                _is_new_prior = 1
                if _new_cls == "true_new_hot":
                    q50_f = round(max(0.0, 0.55 * float(f["w_lag1"]) + 0.45 * (_peer_w + 5.0 * _sc_p)), 2)
                    q10_f = round(max(0.0, min(q50_f - 10.0 * _sc_p, _peer_w - 19.0 * _sc_p)), 2)
                    q90_f = round(max(q50_f + 10.0 * _sc_p, _peer_w + 24.0 * _sc_p), 2)
                    drv = list(drv) + ["热门新设方向（首年双尾分化大，次年常见高涨 +18.7，禁保）"]
                else:
                    q50_f = round(max(0.0, 0.55 * float(f["w_lag1"]) + 0.45 * (_peer_w - 5.0 * _sc_p)), 2)
                    q10_f = round(max(0.0, min(q50_f - 10.0 * _sc_p, _peer_w - 22.5 * _sc_p)), 2)
                    q90_f = round(max(q50_f + 10.0 * _sc_p, _peer_w + 13.0 * _sc_p), 2)
                    drv = list(drv) + ["新建专业先验参考（首年较同校成熟专业中位约低 5 分，次年易反弹 +8.4，禁保）"]
                q25_f = round(0.5 * (q10_f + q50_f), 2)
                q75_f = round(0.5 * (q50_f + q90_f), 2)
            _w_base_f = round(float(f["w_base_med"]), 2) if f.get("w_base_med") is not None else round(float(f["w_med3"]), 2)
            _w_sig_f = round(float(f["w_sigma_eb"]), 2) if f.get("w_sigma_eb") is not None else None
            _pybo = float(p_yoy_boom_arr[idx_f]) if p_yoy_boom_arr is not None else None
            _pybu = float(p_yoy_bust_arr[idx_f]) if p_yoy_bust_arr is not None else None
            risk_tier, abstain_reason, qual_sig, forbid_safe = _classify_risk_and_abstain(
                f,
                q10_f,
                q50_f,
                q90_f,
                p_boom=pb,
                p_bust=pu,
                allow_mid_small_pool=(used_model_version in (
                    M5RegimeCQRTail.name,
                    M6HierNonlinearCQRTail.name,
                    M7CompactSplitCQRTail.name,
                )),
            )
            allow_tail_prob = abstain_reason in (None, "subject_change_huanke")
            pb_store = round(pb, 4) if (pb is not None and allow_tail_prob) else None
            pu_store = round(pu, 4) if (pu is not None and allow_tail_prob) else None
            comp_score, comp_flags = _completeness(f)
            tier_counts[risk_tier] = tier_counts.get(risk_tier, 0) + 1
            valid_pairs_seen.add((int(f["university_id"]), str(f["major_code"]), str(f["subject_scheme"])))
            snap_rows.append((
                int(target_year),
                int(f["university_id"]),
                str(f["school_name"]),
                str(f["major_code"]),
                str(f["major_name"]),
                str(f["subject_scheme"]),
                str(f["line_type"]),
                str(f["nat_line_region"]),
                nat_ref,
                as_of,
                snap_id,
                FEATURE_VERSION,
                used_model_version,
                q10_f,
                q50_f,
                q90_f,
                round(q90_f - q10_f, 2),
                round(nat_ref + q10_f, 2),
                round(nat_ref + q50_f, 2),
                round(nat_ref + q90_f, 2),
                int(f["latest_year"]),
                risk_tier,
                abstain_reason,
                int(f["n_hist"]),
                json.dumps(f["hist_years"]),
                int(f["latest_year"]),
                float(f["w_lag1"]),
                int(f["plan_count_latest"]) if f["plan_count_latest"] is not None else None,
                comp_score,
                json.dumps(comp_flags, ensure_ascii=False),
                json.dumps(f["evidence_refs"], ensure_ascii=False),
                now_iso,
                int(f.get("full_score_scale") or 500),
                qual_sig,
                json.dumps(drv, ensure_ascii=False),
                1 if f.get("national_line_pegged") else 0,
                round(float(f["retest_ratio"]), 3) if f.get("retest_ratio") is not None else None,
                round(float(f["admitted_avg"]), 2) if f.get("admitted_avg") is not None else None,
                int(f["plan_count_next"]) if f.get("plan_count_next") is not None else None,
                round(float(f["exempt_ratio"]), 4) if f.get("exempt_ratio") is not None else None,
                str(f.get("subj_change_next_type") or "") or None,
                1 if forbid_safe else 0,
                pb_store,
                pu_store,
                q25_f,
                q75_f,
                round(nat_ref + q25_f, 2) if q25_f is not None else None,
                round(nat_ref + q75_f, 2) if q75_f is not None else None,
                _w_base_f,
                _w_sig_f,
                round(nat_ref + _w_base_f, 2),
                str(f.get("_reversion_tag") or "") or None,
                float(z_base_list[idx_f]) if z_base_list[idx_f] is not None else None,
                str(f.get("exam_type") or "") or None,
                str(f.get("discipline_grade") or "") or None,
                float(f["first_choice_ratio"]) if f.get("first_choice_ratio") is not None else None,
                _is_new_prior,
                _new_cls if _new_cls != "mature" else None,
                round(_pybo, 4) if (_pybo is not None and allow_tail_prob) else None,
                round(_pybu, 4) if (_pybu is not None and allow_tail_prob) else None,
            ))

        # 对于最新年份处于 ambiguous_only / no_visible_line 且无任何有效历史线的组合，显式入弃权快照
        abstain_latest: dict[tuple[int, str, str], dict[str, Any]] = {}
        for ar in abstain_rows:
            k = (int(ar["university_id"]), str(ar["major_code"]), str(ar["subject_scheme"]))
            if k in valid_pairs_seen:
                continue
            prev = abstain_latest.get(k)
            if prev is None or int(ar["year"]) > int(prev["year"]):
                abstain_latest[k] = ar

        for k, ar in sorted(abstain_latest.items()):
            tier_counts["数据不足弃权"] += 1
            ev = [{
                "table": "v_score_line_effective",
                "university_id": ar["university_id"],
                "major_code": ar["major_code"],
                "year": ar["year"],
                "caliber": ar["line_type"],
            }]
            snap_rows.append((
                int(target_year),
                int(ar["university_id"]),
                str(ar["school_name"]),
                str(ar["major_code"]),
                str(ar["major_name"]),
                str(ar["subject_scheme"]),
                str(ar["line_type"]),
                str(ar["nat_line_region"]),
                None,
                as_of,
                snap_id,
                FEATURE_VERSION,
                used_model_version,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                "数据不足弃权",
                "ambiguous_or_no_visible_line",
                0,
                "[]",
                int(ar["year"]),
                None,
                None,
                0.0,
                json.dumps([ar["line_type"]], ensure_ascii=False),
                json.dumps(ev, ensure_ascii=False),
                now_iso,
                int(ar.get("full_score_scale") or 500),
                "数据不足暂不出具区间",
                "[]",
                0,
                None,
                None,
                None,
                None,
                None,
                1,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                0,
                None,
                None,
                None,
            ))

        con.executemany(
            "INSERT OR REPLACE INTO forecast_snapshots VALUES("
            + ",".join("?" * 60) + ")",
            snap_rows,
        )
        con.commit()
    finally:
        con.close()

    if out_db_path.exists():
        out_db_path.unlink()
    tmp_path.replace(out_db_path)

    return {
        "db_path": str(out_db_path),
        "model_version": used_model_version,
        "catalog_sha256": catalog_sha256,
        "catalog_built_at": catalog_built_at,
        "catalog_file_size": cid.get("size"),
        "total_snapshots": len(snap_rows),
        "valid_snapshots": len(feats_list),
        "abstain_only_snapshots": len(abstain_latest),
        "tier_counts": tier_counts,
    }
