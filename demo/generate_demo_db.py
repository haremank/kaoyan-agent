#!/usr/bin/env python3
"""Generate a 100% synthetic, deterministic demo SQLite + FTS5 database.

Contains ONLY fictional universities and synthetic score lines/plans so the
public showcase repository carries zero real scraped databases or PII.
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

SCHOOLS = [
    ("90001", "星辰大学", "Xingchen Univ", "北京", "A", "985"),
    ("90002", "海湾理工大学", "Bay Tech", "上海", "A", "985"),
    ("90003", "云湖师范大学", "Cloudlake Normal", "江苏", "A", "211"),
    ("90004", "青峰科技大学", "Greenpeak SciTech", "湖北", "A", "211"),
    ("90005", "松原财经大学", "Pinefield Finance", "浙江", "A", "双一流"),
    ("90006", "北极星信息大学", "Polaris Info", "陕西", "A", "普通本科"),
    ("90007", "南湾工程大学", "Southbay Eng", "广东", "A", "普通本科"),
    ("90008", "西岭交通大学", "Westridge Jiaotong", "四川", "A", "211"),
    ("90009", "朔风航空大学", "Northwind Aero", "辽宁", "A", "211"),
    ("90010", "澜沧综合大学", "Lancang Univ", "云南", "B", "211"),
]

MAJORS = [
    ("081200", "计算机科学与技术", "学硕", "101/201/301/408", 355),
    ("083500", "软件工程", "学硕", "101/201/301/408", 342),
    ("085404", "计算机技术", "专硕", "101/204/302/408", 336),
    ("085410", "人工智能", "专硕", "101/204/302/408", 348),
    ("025100", "金融", "专硕", "101/204/396/431", 362),
]

SCHEMA = """
CREATE TABLE dim_school (
    school_code TEXT PRIMARY KEY,
    school_name TEXT NOT NULL,
    short_name TEXT,
    province TEXT NOT NULL,
    province_area TEXT NOT NULL,
    tier_label TEXT NOT NULL
);
CREATE TABLE fact_score_line (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    school TEXT NOT NULL,
    year INTEGER NOT NULL,
    major_code TEXT NOT NULL,
    major_name TEXT NOT NULL,
    degree_type TEXT NOT NULL,
    exam_combo TEXT NOT NULL,
    total_score REAL NOT NULL,
    retest_ratio REAL,
    source_url TEXT NOT NULL
);
CREATE TABLE fact_plan_2027 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    school TEXT NOT NULL,
    major_code TEXT NOT NULL,
    major_name TEXT NOT NULL,
    degree_type TEXT NOT NULL,
    study_mode TEXT NOT NULL,
    plan_count INTEGER NOT NULL,
    exam_subject_codes TEXT NOT NULL,
    source_url TEXT NOT NULL
);
CREATE VIRTUAL TABLE demo_docs_fts USING fts5(
    content, school UNINDEXED, year UNINDEXED, source_url UNINDEXED
);
"""


def build_demo_db(out_path: Path) -> dict[str, int]:
    if out_path.exists():
        out_path.unlink()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(out_path))
    try:
        con.executescript(SCHEMA)
        con.executemany("INSERT INTO dim_school VALUES (?, ?, ?, ?, ?, ?)", SCHOOLS)
        n_scores = 0
        n_plans = 0
        for s_idx, (code, sname, _, prov, area, tier) in enumerate(SCHOOLS):
            url = f"https://admissions.example.invalid/{code}/2026-notice.html"
            for m_idx, (mcode, mname, deg, combo, base) in enumerate(MAJORS):
                tier_adj = {"985": 18, "211": 6, "双一流": 2, "普通本科": -16}[tier]
                for yr_idx, year in enumerate((2024, 2025, 2026)):
                    delta = ((s_idx * 7 + m_idx * 3 + yr_idx * 5) % 13) - 6
                    score = float(base + tier_adj + delta)
                    ratio = round(1.15 + ((s_idx + m_idx) % 5) * 0.08, 2)
                    con.execute(
                        "INSERT INTO fact_score_line(school,year,major_code,major_name,degree_type,exam_combo,total_score,retest_ratio,source_url)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (sname, year, mcode, mname, deg, combo, score, ratio, url),
                    )
                    n_scores += 1
                plan_n = 12 + ((s_idx * 5 + m_idx * 11) % 35)
                con.execute(
                    "INSERT INTO fact_plan_2027(school,major_code,major_name,degree_type,study_mode,plan_count,exam_subject_codes,source_url)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (sname, mcode, mname, deg, "全日制", plan_n, combo, f"https://admissions.example.invalid/{code}/2027-plan.html"),
                )
                n_plans += 1
            con.execute(
                "INSERT INTO demo_docs_fts(content, school, year, source_url) VALUES (?, ?, ?, ?)",
                (
                    f"{sname}（{prov}，{area}区，{tier}）2026年合成示例公告：计算机相关专业初试考408，复试比例约1.2左右。本条目为演示用虚构数据。",
                    sname,
                    2026,
                    url,
                ),
            )
        con.commit()
    finally:
        con.close()
    return {"schools": len(SCHOOLS), "scores": n_scores, "plans": n_plans}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("/tmp/kaoyan_demo.db"))
    args = ap.parse_args()
    stats = build_demo_db(args.out)
    print(f"DEMO_DB_OK path={args.out} size={args.out.stat().st_size} {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
