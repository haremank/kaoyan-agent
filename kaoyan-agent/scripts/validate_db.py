"""validate_db.py — system.db 门禁（V1–V14 裁剪版）【staging 开发件，待用户落位 scripts/】

每道门禁对应 skill 面板校验器（series/validate_panel.py）已发生的事故；本脚本把可
映射到 DB 的规则落成 SQL/对账检查。全部为阻断门（PASS/FAIL 二值，无 WARN）。

V1-V14 → DB 约束映射清单:
  V1 三表键集合一致     → panel(raw_key∪raw_key_alt) 与 溯源cell/科目口径键 双向一致 [需源]
  V2 值域与类型         → score_w∈[0,200] 整数; year∈[2019,2027]; natline∈[200,500];
                           school/school_abbr 非空
  V3 键内年份连续/缺因  → 无重复 (raw_key, year); year∈[2021,2026];
                           缺测年即"无行"（缺因记采集件 缺口 字段，不入库不造行）
  V4 W 算术             → score_raw 非空 ⇒ score_w == score_raw − natline;
                           natline == SPEC 国家线基准（A 区；B 区校 −10，基准表内嵌）
  V5 零值已登记语义     → score_w=0 的 (raw_key, year) ∈ _零值语义.json [需源]
  V6 校名白名单         → school_abbr ∈ 别名表 且 school ∈ 别名表值域 [需源]
  V7 预登记对象有归属   → N/A（Phase 0 DB 无预登记表；P1-P20 归属在 skill 层维护）
  V8 merge 脚本无src==dst → N/A（DB 唯一写入口 import_panel.py；链外写由 V13-meta 对账兜底）
  V9 科目层自洽         → subject_combo ∈ 口径枚举；面板期可用=false 键不得取组合_面板期 [需源]
  V10 科目覆盖率 ≥20%   → subject_combo 非空率 ≥ 0.20（全模式可跑）
  V11 面板↔溯源逐格比对 → score_w == cell['值'] 全量值级比对（防洗白：不信任 import）；
                           双向枚举（DB↔cell 完备）；无来源类型 '无' [需源]
  V12 序列重复不变量    → 合并后无 (school, major_code, year) 重复
  V13 指纹对账          → import_meta.stats 计数与 DB 实况一致（防链外手改）
  V14 历史面板独立锚点  → [历史面板] 行 score_w 必须在 _panel_full/_panel_v2/_w_new 同
                           (键,年) 找到等值（值级独立验证，不信任溯源登记）[需源]
  V15 证据链召回对账    → evidence_ref 全量非空（部署态可查）；evidence_url 与按
                           采集件来源键重推导的 URL 逐格一致——不漏（有据必入库）
                           不造（无据不留链）[需源]（GOAL-DECISIONS D4）

用法:
    python scripts/validate_db.py                 # 本地全门禁（db=data/system.db）
    python scripts/validate_db.py --db <path>     # 指定 db
    python scripts/validate_db.py --selftest      # 副本注入已知污染，断言对应门禁 FAIL

停点语义: 任一 FAIL → exit 1。VPS 部署态（无源目录）自动 SKIP 需源门禁——SKIP
不计 PASS 也不计 FAIL，绝不把 SKIP 报成绿。
"""
import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

def _project_root() -> Path:
    p = Path(__file__).resolve().parent
    for _ in range(4):
        if (p / "pyproject.toml").exists():
            return p
        p = p.parent
    return Path(__file__).resolve().parent.parent


def _default_series_dir() -> Path:
    env = (os.environ.get("KAUYAN_SERIES_DIR") or "").strip()
    return Path(env) if env else _project_root() / "data" / "series"


SERIES_DIR = _default_series_dir()
CODE_RE = re.compile(r"([0-9]{4}[0-9A-Z]{2})$")


DEFAULT_DB = _project_root() / "data" / "system.db"

# 国家线基准（A 区工学/电子信息 2021-2026 同值；B 区 = A − 10；与 collect SPEC.md 一致）
NATLINE_A = {2021: 263, 2022: 273, 2023: 273, 2024: 273, 2025: 260, 2026: 264}
B_SCHOOLS = {"兰州大学", "新疆农业大学"}  # 面板内 B 区校（甘肃/新疆）

SUBJECT_ENUM = {"11408", "22408", "自命题", "408未定", "混合", "无", "待核"}

URL_RE = re.compile(r"https?://[^\s（）()，,；;]+")
COLLECT_DIR = Path((os.environ.get("KAUYAN_COLLECT_DIR") or "").strip() or (_project_root() / "data" / "collect"))


def _derive_url(src: dict, code: str | None, year: str) -> str | None:
    """与 import_panel.resolve_url 同规则重推导（召回对账基线）。"""
    cands = ([f"{code}.{year}"] if code else []) + [year, f"校线.{year}"]
    cands += [k for k in src if k.endswith("." + str(year))]
    for k in cands:
        sv = src.get(k)
        if isinstance(sv, str):
            m = URL_RE.search(sv)
            if m:
                return m.group(0)
    return None

# legacy 历史面板文件的键名别名（skill validate_panel.py V14 原表移植；legacy 文件
# 保留 D2 歧义修正前的旧简写，如 山大085404）
LEGACY_ALIAS = {
    "山东大学": "山大", "中国科学技术大学": "中科大", "哈尔滨工业大学": "哈工大",
    "北京航空航天大学": "北航", "华东师范大学": "华东师大", "西安电子科技大学": "西电",
    "南京航空航天大学": "南航", "上海交通大学": "上交", "上海大学": "上大",
}


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _is_core_db(con: sqlite3.Connection) -> bool:
    return con.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table'"
        " AND name='dim_school'").fetchone()[0] > 0


def validate_core(db_path: Path):
    """AGENT-CORE 形态校验：panel 世界退役后，门禁对象改为 core 底座
    （校/行基数、关键口径视图、meta_build 构建门禁、值域抽查）。
    返回与 validate() 同结构 (results, all_pass)。"""
    results = []

    def check(vid, name, status, detail=""):
        results.append((vid, name, status, detail))

    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        try:
            n_school = con.execute("SELECT count(*) FROM dim_school").fetchone()[0]
            n_line = con.execute("SELECT count(*) FROM fact_score_line").fetchone()[0]
        except sqlite3.Error as e:
            check("C1", "core 底座基数", "FAIL", f"底座表不可读: {e}")
            return results, False
        check("C1", "core 底座基数",
              "PASS" if (n_school >= 1000 and n_line >= 100000) else "FAIL",
              f"dim_school={n_school} fact_score_line={n_line}")

        views = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='view'")}
        need = {"v_score_line_effective", "v_enrollment_effective",
                "v_admission_difficulty"}
        miss = sorted(need - views)
        check("C2", "关键口径视图", "FAIL" if miss else "PASS",
              f"缺失 {miss}" if miss else "3/3 存在")

        try:
            mb = dict(con.execute("SELECT key, value FROM meta_build").fetchall())
        except sqlite3.Error:
            mb = {}
        try:
            qc = con.execute("PRAGMA quick_check").fetchone()[0]
        except sqlite3.Error as e:
            qc = f"err:{e}"
        ok_c3 = mb.get("integrity_check") == "ok" and qc == "ok"
        check("C3", "meta_build 构建门禁",
              "PASS" if ok_c3 else "FAIL",
              f"integrity_check={mb.get('integrity_check')} quick_check={qc}"
              f" built_at={mb.get('built_at')}")

        try:
            n_view = con.execute(
                "SELECT count(*) FROM v_score_line_effective").fetchone()[0]
            bad = con.execute(
                "SELECT count(*) FROM v_score_line_effective"
                " WHERE (dept_line_max IS NOT NULL AND NOT (0 <= dept_line_max <= 500))"
                " OR (dept_line_min IS NOT NULL AND NOT (0 <= dept_line_min <= 500))"
                " OR (school_line IS NOT NULL AND NOT (0 <= school_line <= 500))"
                " OR year IS NULL OR year < 2010 OR year > 2030").fetchone()[0]
        except sqlite3.Error as e:
            bad = -1
            n_view = 0
            check("C4", "值域抽查", "FAIL", f"视图不可读: {e}")
        else:
            if n_view == 0:
                check("C4", "值域抽查", "FAIL", "视图 0 行（语料面为空）")
            else:
                check("C4", "值域抽查", "FAIL" if bad else "PASS",
                      f"越界 {bad} / 视图 {n_view} 行")

        # C5：score_w 与 total-国家线一致性（抽样，视图口径）
        try:
            w_bad = con.execute(
                "SELECT count(*) FROM fact_score_line"
                " WHERE w_value IS NOT NULL AND total IS NOT NULL"
                " AND national_total_ref IS NOT NULL"
                " AND w_value != total - national_total_ref").fetchone()[0]
        except sqlite3.Error as e:
            check("C5", "W=总分-国家线一致性", "FAIL", f"不可读: {e}")
        else:
            check("C5", "W=总分-国家线一致性", "FAIL" if w_bad else "PASS",
                  f"不一致 {w_bad}")

        # C6：视图键唯一（校×年×码 不得重复）
        try:
            # 唯一键含口径维度：同校同年同码可有 常规/300分制单科 × caliber
            # 多行（视图设计），五元组才应唯一（C6 初版按三元组误报 837 组，
            # 判据自测修正）。
            dup = con.execute(
                "SELECT count(*) FROM (SELECT university_id, year, major_code,"
                " subject_scheme, caliber"
                " FROM v_score_line_effective GROUP BY 1,2,3,4,5"
                " HAVING count(*) > 1)").fetchone()[0]
        except sqlite3.Error as e:
            check("C6", "视图键唯一", "FAIL", f"不可读: {e}")
        else:
            check("C6", "视图键唯一", "FAIL" if dup else "PASS", f"重复键 {dup}")

        # C7：外键完整性
        try:
            fk = con.execute("PRAGMA foreign_key_check").fetchall()
        except sqlite3.Error as e:
            fk = [("err",)]
            check("C7", "外键完整性", "FAIL", f"检查失败: {e}")
        else:
            check("C7", "外键完整性", "FAIL" if fk else "PASS",
                  f"违例 {len(fk)}")

        # C8：名额视图值域（plan_count 非负）
        try:
            en_bad = con.execute(
                "SELECT count(*) FROM v_enrollment_effective"
                " WHERE plan_count IS NOT NULL AND plan_count < 0").fetchone()[0]
        except sqlite3.Error as e:
            check("C8", "名额值域", "FAIL", f"视图不可读: {e}")
        else:
            check("C8", "名额值域", "FAIL" if en_bad else "PASS",
                  f"负值 {en_bad}")

        # C9：物化表-源视图一致（KAOYAN-CLEANUP-MVFIX-20261228-01 + O1 扩面/重复行加固）
        # mv_* 是物化派生表，生产读取路径优先读它；源表修订后若未重建 mv，主路径读到旧数据。
        # 同时校验 COUNT(*) 防 EXCEPT 集合去重掩盖重复写入；mv_admission_difficulty 用显式列交集防列序漂移。
        try:
            mv_tables = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'mv_%'")}
            view_names = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='view'")}

            def _pair_diff(label: str, mv_sql: str, src_sql: str,
                           mv_cnt_sql: str, src_cnt_sql: str) -> tuple[str, int, int, int, int]:
                a = int(con.execute(f"SELECT count(*) FROM ({mv_sql} EXCEPT {src_sql})").fetchone()[0])
                b = int(con.execute(f"SELECT count(*) FROM ({src_sql} EXCEPT {mv_sql})").fetchone()[0])
                mc = int(con.execute(mv_cnt_sql).fetchone()[0])
                sc = int(con.execute(src_cnt_sql).fetchone()[0])
                return (label, a, b, mc, sc)

            pairs = []
            if "mv_score_panel" in mv_tables and "v_score_line_effective" in view_names:
                vcols = [r[1] for r in con.execute("PRAGMA table_info(v_score_line_effective)")]
                mcols = {r[1] for r in con.execute("PRAGMA table_info(mv_score_panel)")}
                common = [c for c in vcols if c in mcols]
                if not common:
                    raise sqlite3.Error("mv_score_panel 与 v_score_line_effective 无共有列")
                kc = ", ".join('"%s"' % c for c in common)
                pairs.append(_pair_diff(
                    "mv_score_panel",
                    f"SELECT {kc} FROM mv_score_panel",
                    f"SELECT {kc} FROM v_score_line_effective",
                    "SELECT count(*) FROM mv_score_panel",
                    "SELECT count(*) FROM v_score_line_effective",
                ))
            if "mv_admission_difficulty" in mv_tables and "v_admission_difficulty" in view_names:
                vcols = [r[1] for r in con.execute("PRAGMA table_info(v_admission_difficulty)")]
                mcols = {r[1] for r in con.execute("PRAGMA table_info(mv_admission_difficulty)")}
                common = [c for c in vcols if c in mcols]
                if not common:
                    raise sqlite3.Error("mv_admission_difficulty 与 v_admission_difficulty 无共有列")
                kc = ", ".join('"%s"' % c for c in common)
                pairs.append(_pair_diff(
                    "mv_admission_difficulty",
                    f"SELECT {kc} FROM mv_admission_difficulty",
                    f"SELECT {kc} FROM v_admission_difficulty",
                    "SELECT count(*) FROM mv_admission_difficulty",
                    "SELECT count(*) FROM v_admission_difficulty",
                ))
            if "mv_catalog_majors" in mv_tables and "v_enrollment_effective" in view_names:
                src_q = (
                    "SELECT DISTINCT university_id, university_name, major_code,"
                    " major_name, degree_level, study_mode"
                    " FROM v_enrollment_effective"
                    " WHERE university_name IS NOT NULL AND major_code IS NOT NULL"
                )
                mv_q = (
                    "SELECT university_id, school_name, major_code,"
                    " major_name, degree_level, study_mode FROM mv_catalog_majors"
                )
                pairs.append(_pair_diff(
                    "mv_catalog_majors",
                    mv_q, src_q,
                    "SELECT count(*) FROM mv_catalog_majors",
                    f"SELECT count(*) FROM ({src_q})",
                ))
            if "mv_school_stats" in mv_tables and "v_score_line_effective" in view_names:
                has_enr = "v_enrollment_effective" in view_names
                enr_join = (
                    "LEFT JOIN (SELECT DISTINCT university_id FROM v_enrollment_effective) eu"
                    " ON eu.university_id = u.university_id"
                    if has_enr else ""
                )
                enr_expr = "CASE WHEN MAX(eu.university_id) IS NOT NULL THEN 1 ELSE 0 END" if has_enr else "0"
                src_q = (
                    f"SELECT u.university_id, COALESCE(u.name, ''), u.short_name, u.province,"
                    f" MIN(p.year), MAX(p.year), COUNT(p.year), {enr_expr}"
                    f" FROM dim_school u"
                    f" LEFT JOIN v_score_line_effective p ON p.university_id = u.university_id"
                    f" {enr_join}"
                    f" GROUP BY u.university_id, u.name, u.short_name, u.province"
                )
                mv_q = (
                    "SELECT university_id, name, short_name, province,"
                    " min_year, max_year, n_effective_rows, has_enrollment"
                    " FROM mv_school_stats"
                )
                pairs.append(_pair_diff(
                    "mv_school_stats",
                    mv_q, src_q,
                    "SELECT count(*) FROM mv_school_stats",
                    f"SELECT count(*) FROM ({src_q})",
                ))
            if ("mv_program_subject_summary" in mv_tables
                    and con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_plan_2027'").fetchone()
                    and con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dim_subject_dict_item'").fetchone()
                    and con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dim_subject_dict_meta'").fetchone()):
                src_q = (
                    "SELECT fp.university_id, fp.major_code, u.name,"
                    " MAX(COALESCE(m.has_11408, 0)), MAX(COALESCE(m.has_22408, 0)),"
                    " MAX(COALESCE(m.has_408, 0)), MAX(COALESCE(m.has_199, 0))"
                    " FROM fact_plan_2027 fp"
                    " JOIN dim_school u ON u.university_id = fp.university_id"
                    " JOIN dim_subject_dict_item sdi ON sdi.subject_dict_id = fp.subject_dict_id"
                    " AND sdi.subject_code <> ''"
                    " LEFT JOIN dim_subject_dict_meta m ON m.subject_dict_id = fp.subject_dict_id"
                    " GROUP BY fp.university_id, fp.major_code"
                )
                mv_q = (
                    "SELECT university_id, major_code, school_name,"
                    " has_11408, has_22408, has_408, has_199"
                    " FROM mv_program_subject_summary"
                )
                pairs.append(_pair_diff(
                    "mv_program_subject_summary",
                    mv_q, src_q,
                    "SELECT count(*) FROM mv_program_subject_summary",
                    f"SELECT count(*) FROM ({src_q})",
                ))
        except sqlite3.Error as e:
            check("C9", "物化表-源视图一致", "FAIL", f"不可读: {e}")
        else:
            if not pairs:
                check("C9", "物化表-源视图一致", "SKIP", "无 mv_* 物化表")
            else:
                bad = [p for p in pairs if p[1] or p[2] or p[3] != p[4]]
                detail = "; ".join(
                    "%s mv-only=%d view-only=%d count=%d/%d" % p for p in pairs)
                check("C9", "物化表-源视图一致", "FAIL" if bad else "PASS", detail)

        all_pass = all(r[2] != "FAIL" for r in results)
        return results, all_pass
    finally:
        con.close()


def validate(db_path: Path, sources_dir: Path | None):
    """返回 (results, all_pass)。results: [(vid, name, status, detail)]"""
    results = []
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    if _is_core_db(con):        # AGENT-CORE：panel 退役 → core 校验分支
        con.close()
        return validate_core(db_path)
    rows = con.execute(
        "SELECT school, school_abbr, major_code, raw_key, raw_key_alt, year, score_w,"
        " score_raw, natline, evidence_url, evidence_ref, grade, subject_combo"
        " FROM panel"
    ).fetchall()
    n_subj = con.execute(
        "SELECT count(*) FROM panel WHERE subject_combo IS NOT NULL"
    ).fetchone()[0]
    meta = dict(con.execute("SELECT key, value FROM import_meta").fetchall())

    def check(vid, name, status, detail=""):
        results.append((vid, name, status, detail))

    # ---- V2 值域与类型 ----
    bad = [
        f"{r['raw_key']}|{r['year']}"
        for r in rows
        if not isinstance(r["score_w"], int)
        or not (0 <= r["score_w"] <= 200)
        or not (2019 <= r["year"] <= 2027)
        or (r["natline"] is not None and not (200 <= r["natline"] <= 500))
        or not r["school"] or not r["school_abbr"]
    ]
    check("V2", "值域与类型", "FAIL" if bad else "PASS", f"违例 {len(bad)}: {bad[:3]}")

    # ---- V3 年份连续/无重复 ----
    seen = set()
    dups = []
    for r in rows:
        k = (r["raw_key"], r["year"])
        if k in seen:
            dups.append(str(k))
        seen.add(k)
    bad_year = [f"{r['raw_key']}|{r['year']}" for r in rows if not (2021 <= r["year"] <= 2026)]
    check("V3", "键内年份连续/缺因不入库",
          "FAIL" if dups or bad_year else "PASS",
          f"重复 {len(dups)} 越界 {len(bad_year)}")

    # ---- V4 W 算术 ----
    v4_bad = []
    for r in rows:
        if r["score_raw"] is not None and r["natline"] is not None:
            if r["score_w"] != r["score_raw"] - r["natline"]:
                v4_bad.append(f"{r['raw_key']}|{r['year']}: {r['score_w']}!={r['score_raw']}-{r['natline']}")
        base = NATLINE_A.get(r["year"])
        if base is not None and r["natline"] is not None:
            want = base - 10 if r["school"] in B_SCHOOLS else base
            if r["natline"] != want:
                v4_bad.append(f"{r['raw_key']}|{r['year']} natline {r['natline']}!={want}")
    check("V4", "W 算术", "FAIL" if v4_bad else "PASS", f"违例 {len(v4_bad)}: {v4_bad[:3]}")

    # ---- V10 科目覆盖率 ----
    ratio = n_subj / len(rows) if rows else 0
    check("V10", "科目口径覆盖率≥20%", "PASS" if ratio >= 0.20 else "FAIL",
          f"{n_subj}/{len(rows)} = {ratio:.1%}")

    # ---- V12 合并不变量 ----
    slot = {}
    v12_bad = []
    for r in rows:
        k = (r["school"], r["major_code"], r["year"])
        if k in slot:
            v12_bad.append(f"{slot[k]} vs {r['raw_key']} → {k}")
        slot[k] = r["raw_key"]
    check("V12", "序列重复合并不变量", "FAIL" if v12_bad else "PASS",
          f"slot 重复 {len(v12_bad)}: {v12_bad[:3]}")

    # ---- V13 import_meta 对账 ----
    stats = {}
    try:
        stats = json.loads(meta.get("stats", "{}"))
    except Exception:
        pass
    v13_bad = []
    if stats.get("collapsed", 0) + len(rows) != stats.get("cells_total"):
        v13_bad.append(
            f"rows {len(rows)}+collapsed {stats.get('collapsed')} != cells {stats.get('cells_total')}"
        )
    if "imported_at" not in meta:
        v13_bad.append("缺 imported_at")
    check("V13", "import_meta 指纹对账", "FAIL" if v13_bad else "PASS",
          "; ".join(v13_bad) or f"rows={len(rows)}")

    # ---- 需源门禁 ----
    have_src = sources_dir is not None and (sources_dir / "_provenance_cells.json").exists()
    if not have_src:
        for vid, name in [
            ("V1", "三表键集合一致[需源]"), ("V5", "零值已登记[需源]"),
            ("V6", "校名白名单[需源]"), ("V9", "科目层自洽[需源]"),
            ("V11", "面板↔溯源逐格[需源]"), ("V14", "历史面板锚点[需源]"),
            ("V15", "证据链召回对账[需源]"),
        ]:
            check(vid, name, "SKIP", "部署态无源目录")
        con.close()
        return results, all(s == "PASS" for s in (st for _, _, st, _ in results if st != "SKIP"))

    cells = load_json(sources_dir / "_provenance_cells.json").get("单元格", {})
    subj = load_json(sources_dir / "_科目口径.json")
    alias = subj.get("别名表", {})
    subj_keys = subj.get("键", {})
    zero_sem = load_json(sources_dir / "_零值语义.json")
    legacy = [load_json(sources_dir / "_panel_full.json")]
    for fn in ("_panel_v2.json", "_w_new.json"):
        p = sources_dir / fn
        if p.exists():
            try:
                legacy.append(load_json(p))
            except Exception:
                pass

    # ---- V1 键集合（双向） ----
    db_keys = set()
    for r in rows:
        db_keys.add(r["raw_key"])
        if r["raw_key_alt"]:
            db_keys.update(r["raw_key_alt"].split("|"))
    cell_keys = {k.rsplit("|", 1)[0] for k in cells}
    subj_k = set(subj_keys)
    v1_bad = []
    if db_keys != cell_keys:
        v1_bad.append(f"panel↔cells 键差: only-db={sorted(db_keys - cell_keys)[:3]} only-cell={sorted(cell_keys - db_keys)[:3]}")
    if db_keys != subj_k:
        v1_bad.append(f"panel↔科目口径 键差: only-db={sorted(db_keys - subj_k)[:3]} only-subj={sorted(subj_k - db_keys)[:3]}")
    check("V1", "三表键集合一致", "FAIL" if v1_bad else "PASS",
          f"键数 db={len(db_keys)} cells={len(cell_keys)} subj={len(subj_k)}; " + "; ".join(v1_bad))

    # ---- V5 零值已登记 ----
    v5_bad = []
    for r in rows:
        if r["score_w"] == 0:
            reg = zero_sem.get(r["raw_key"], {})
            if str(r["year"]) not in reg and r["raw_key"] not in zero_sem:
                v5_bad.append(f"{r['raw_key']}|{r['year']} W=0 未登记零值语义")
    check("V5", "零值已登记语义", "FAIL" if v5_bad else "PASS", f"违例 {len(v5_bad)}: {v5_bad[:3]}")

    # ---- V6 校名白名单 ----
    v6_bad = [
        r["school_abbr"] for r in rows
        if alias.get(r["school_abbr"]) != r["school"]
    ]
    check("V6", "校名白名单归一", "FAIL" if v6_bad else "PASS",
          f"违例 {len(v6_bad)}: {sorted(set(v6_bad))[:3]}")

    # ---- V9 科目层自洽 ----
    v9_bad = []
    for r in rows:
        sc = r["subject_combo"]
        if sc is not None and sc not in SUBJECT_ENUM:
            v9_bad.append(f"{r['raw_key']}|{r['year']} 非法口径 {sc!r}")
        sk = subj_keys.get(r["raw_key"], {})
        if (sc and not sk.get("面板期可用") and sc == sk.get("组合_面板期")
                and sk.get("逐年", {}).get(str(r["year"])) is None):
            v9_bad.append(f"{r['raw_key']}|{r['year']} 取组合_面板期但面板期不可用")
    check("V9", "科目口径层自洽", "FAIL" if v9_bad else "PASS", f"违例 {len(v9_bad)}: {v9_bad[:3]}")

    # ---- V11 面板↔溯源逐格（值级 + 双向） ----
    v11_bad = []
    db_slots = set()
    for r in rows:
        db_slots.add((r["raw_key"], r["year"]))
        if r["raw_key_alt"]:
            for a in r["raw_key_alt"].split("|"):
                db_slots.add((a, r["year"]))
        cell = cells.get(f"{r['raw_key']}|{r['year']}")
        if cell is None:
            v11_bad.append(f"{r['raw_key']}|{r['year']} 无溯源格")
        elif cell.get("值") != r["score_w"]:
            v11_bad.append(f"{r['raw_key']}|{r['year']} 值 {r['score_w']}≠cell {cell.get('值')}")
        elif cell.get("来源类型") == "无":
            v11_bad.append(f"{r['raw_key']}|{r['year']} 来源类型=无")
    for ck in cells:
        k, y = ck.rsplit("|", 1)
        if (k, int(y)) not in db_slots:
            v11_bad.append(f"cell {ck} 无 DB 行")
    check("V11", "面板↔溯源逐格比对（双向）", "FAIL" if v11_bad else "PASS",
          f"违例 {len(v11_bad)}: {v11_bad[:3]}")

    # ---- V14 历史面板独立锚点 ----
    v14_bad, v14_n = [], 0
    for r in rows:
        if r["evidence_ref"] and "[历史面板]" in r["evidence_ref"]:
            v14_n += 1
            cands = [r["raw_key"]] + (r["raw_key_alt"].split("|") if r["raw_key_alt"] else [])
            abbr = CODE_RE.sub("", r["raw_key"])
            if abbr in LEGACY_ALIAS:
                cands.append(r["raw_key"].replace(abbr, LEGACY_ALIAS[abbr], 1))
            hit = False
            for src in legacy:
                for k in cands:
                    abbr = CODE_RE.sub("", k)
                    yv = src.get(k, {}).get(str(r["year"]))
                    if yv is None:
                        yv = src.get(abbr, {}).get(str(r["year"]))
                    if yv == r["score_w"]:
                        hit = True
                        break
                if hit:
                    break
            if not hit:
                v14_bad.append(f"{r['raw_key']}|{r['year']}={r['score_w']} 无历史面板等值锚点")
    check("V14", "历史面板独立锚点", "FAIL" if v14_bad else "PASS",
          f"{v14_n} 格; 违例 {len(v14_bad)}: {v14_bad[:3]}")


    # ---- V15 证据链召回对账 ----
    v15_bad = []
    ref_null = sum(1 for r in rows if not r["evidence_ref"])
    if ref_null:
        v15_bad.append(f"evidence_ref 缺失 {ref_null} 行")
    collect2 = {}
    if COLLECT_DIR.exists():
        for fn in os.listdir(COLLECT_DIR):
            if fn.endswith(".json") and not fn.startswith("_"):
                try:
                    collect2[fn] = load_json(COLLECT_DIR / fn)
                except Exception:
                    pass
    if collect2:
        for r in rows:
            cell = cells.get(f"{r['raw_key']}|{r['year']}")
            if not cell or cell.get("来源类型") != "采集JSON":
                continue
            fn = cell.get("源文件", "").split("/")[-1]
            f = collect2.get(fn)
            if not f:
                continue
            sk = cell.get("源键")
            code_k = sk if sk and CODE_RE.fullmatch(str(sk)) else r["major_code"]
            want = _derive_url(f.get("来源") or {}, code_k, str(r["year"]))
            if want != r["evidence_url"]:
                v15_bad.append(f"{r['raw_key']}|{r['year']} url {r['evidence_url']} != 重推导 {want}")
    check("V15", "证据链召回对账（不漏不造）", "FAIL" if v15_bad else "PASS",
          f"违例 {len(v15_bad)}: {v15_bad[:3]}")

    con.close()
    return results, all(s == "PASS" for s in (st for _, _, st, _ in results if st != "SKIP"))


def selftest(db_path: Path, sources_dir: Path):
    """副本注入已知污染，断言对应门禁 FAIL。任一断言不成立 = 门禁退化（阳性自测）。"""
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    zero_keys = [k for k in load_json(sources_dir / "_零值语义.json") if k != "_meta"]
    # 选一个 W≠0 且不在零值语义登记的行做假零值注入
    v5_row = con.execute(
        "SELECT raw_key, year FROM panel WHERE score_w != 0 AND raw_key NOT IN (%s)"
        " ORDER BY rowid LIMIT 1" % ",".join("?" * len(zero_keys)),
        zero_keys,
    ).fetchone()
    con.close()

    injections = [
        ("V1", "整键删行", lambda c: c.execute("DELETE FROM panel WHERE raw_key='软微金融科技'")),
        ("V2", "值越界", lambda c: c.execute("UPDATE panel SET score_w=99999 WHERE rowid=1")),
        ("V3", "年份重复", lambda c: c.execute(
            "INSERT INTO panel(school,school_abbr,major_code,raw_key,raw_key_alt,year,score_w)"
            " SELECT school,school_abbr,major_code,raw_key,raw_key_alt,year,score_w"
            " FROM panel WHERE rowid=1")),
        ("V4", "natline 篡改", lambda c: c.execute(
            "UPDATE panel SET natline=natline+5 WHERE rowid="
            "(SELECT min(rowid) FROM panel WHERE score_raw IS NOT NULL)")),
        ("V5", "假零值", lambda c: c.execute(
            "UPDATE panel SET score_w=0 WHERE raw_key=? AND year=?", v5_row)),
        ("V6", "校名白名单外", lambda c: c.execute(
            "UPDATE panel SET school_abbr='野鸡', school='野鸡大学' WHERE rowid=1")),
        ("V9", "非法口径", lambda c: c.execute(
            "UPDATE panel SET subject_combo='99999' WHERE rowid="
            "(SELECT min(rowid) FROM panel WHERE subject_combo IS NOT NULL)")),
        ("V10", "覆盖率清零", lambda c: c.execute("UPDATE panel SET subject_combo=NULL")),
        ("V11", "值污染", lambda c: c.execute("UPDATE panel SET score_w=score_w+1 WHERE rowid=1")),
        ("V12", "slot 重复", lambda c: c.execute(
            "INSERT INTO panel(school,school_abbr,major_code,raw_key,raw_key_alt,year,score_w)"
            " SELECT school,school_abbr,major_code,'武大假键',NULL,year,score_w FROM panel"
            " WHERE raw_key='武大网安083900' AND year=2022")),
        ("V13", "meta 篡改", lambda c: c.execute(
            "UPDATE import_meta SET value='{}' WHERE key='stats'")),
        ("V14", "历史值篡改", lambda c: c.execute(
            "UPDATE panel SET score_w=score_w+7 WHERE rowid="
            "(SELECT min(rowid) FROM panel WHERE evidence_ref LIKE '%[历史面板]%')")),
        ("V15", "URL 漏报", lambda c: c.execute(
            "UPDATE panel SET evidence_url=NULL WHERE rowid="
            "(SELECT min(rowid) FROM panel WHERE evidence_url IS NOT NULL)")),
    ]
    if v5_row is None:
        injections = [(v, l, f) for v, l, f in injections if v != "V5"]
    ok = True
    for vid, label, inject in injections:
        tmp = Path(tempfile.mkdtemp()) / "t.db"
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(tmp)
        src.backup(dst)
        src.close()
        try:
            inject(dst)
            dst.commit()
        except sqlite3.Error as e:
            print(f"selftest {vid} {label}: 注入失败 {e}")
            ok = False
        finally:
            dst.close()
        results, _all = validate(tmp, sources_dir)
        target = [r for r in results if r[0] == vid]
        rejected = any(r[2] == "FAIL" for r in target)
        print(f"selftest {vid} {label}: {'REJECTED ✓' if rejected else 'NOT-REJECTED ✗ 门禁退化'}")
        if not rejected:
            for t in target:
                print("   ", t)
            ok = False
        shutil.rmtree(tmp.parent, ignore_errors=True)
    print("SELFTEST:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.environ.get("KAUYAN_CATALOG_DB") or str(DEFAULT_DB))
    ap.add_argument("--sources-dir", default=str(SERIES_DIR) if SERIES_DIR.exists() else "")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    db_path = Path(args.db)
    sources = Path(args.sources_dir) if args.sources_dir and Path(args.sources_dir).exists() else None
    if args.selftest:
        if sources is None:
            print("SELFTEST 需要源目录（需源门禁参与注入断言）")
            return 2
        return selftest(db_path, sources)
    results, all_pass = validate(db_path, sources)
    for vid, name, status, detail in results:
        print(f"{status:5s} {vid:4s} {name}  {detail}")
    n_fail = sum(1 for r in results if r[2] == "FAIL")
    n_skip = sum(1 for r in results if r[2] == "SKIP")
    print(f"GATE: {'PASS' if all_pass else 'FAIL'} (FAIL {n_fail} / SKIP {n_skip})")
    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
