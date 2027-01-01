# -*- coding: utf-8 -*-
"""FEAT-20261125-01 P2/P3：院校专业可比性分组与跨专业/科目差异标注引擎。

核心原则：
- 优先把考试制式可比的院校分在同一组内对比（如 11408 组 vs 22408 组 vs 自命题）；
- 当用户主动要求跨专业、跨科目或跨区对比时，由确定性代码计算出具体差异项
  （数学一 vs 二、英语一 vs 二、统考 408 vs 自命题、学硕 vs 专硕、300 vs 500 分制、
  A 区 vs B 区国家线差异），注入数据区和兜底模板，避免模型混排不可比总分。
"""
from __future__ import annotations

from collections import OrderedDict

_PUBLIC_EXAM_CODES = {"101", "201", "202", "203", "204", "301", "302", "303"}
_GROUP_ORDER = {
    "11408": 0,
    "22408": 1,
    "408_301": 2,
    "408_302": 3,
    "408_301_eng_unk": 4,
    "408_302_eng_unk": 5,
    "408_other": 6,
    "self": 7,
    "199": 8,
    "300": 9,
    "unknown": 10,
}


def _subject_codes_of(row: dict) -> set[str]:
    codes: set[str] = set()
    ps = row.get("plan_subjects") or ""
    if isinstance(ps, str) and ps.strip():
        for tok in ps.split(","):
            t = tok.strip()
            if t:
                codes.add(t)
    for item in row.get("subjects") or ():
        if isinstance(item, dict) and item.get("code"):
            codes.add(str(item["code"]).strip())
    return codes


def classify_exam_scheme(row: dict) -> tuple[str, str]:
    """根据 plan_subjects / subjects / subject_combo 识别考试科目制式。"""
    codes = _subject_codes_of(row)
    combo = str(row.get("subject_combo") or "")
    if "199" in codes or "199" in combo or "管理类" in combo or "管综" in combo:
        return "199", "199 管理类联考（300分制）"
    if "300分制" in combo or "300分" in combo or row.get("full_score_scale") == 300:
        return "300", "300分制单科"
    has_408 = ("408" in codes) or ("408" in combo)
    if has_408:
        if ("11408" in combo) or ("201" in codes and "301" in codes) or ("数一" in combo and "英一" in combo):
            return "11408", "11408（数一·英一·408）"
        if ("22408" in combo) or ("204" in codes and "302" in codes) or ("数二" in combo and "英二" in combo):
            return "22408", "22408（数二·英二·408）"
        if ("201" in codes and "302" in codes) or ("数二" in combo and "英一" in combo):
            return "408_302", "数二·英一·408"
        if ("204" in codes and "301" in codes) or ("数一" in combo and "英二" in combo):
            return "408_301", "数一·英二·408"
        if ("301" in codes) or ("数一" in combo):
            return "408_301_eng_unk", "数一·408（英语待核）"
        if ("302" in codes) or ("数二" in combo):
            return "408_302_eng_unk", "数二·408（英语待核）"
        return "408_other", "含 408（数英组合待核）"
    spec = sorted(c for c in codes if c not in _PUBLIC_EXAM_CODES)
    if spec:
        return "self", f"自命题专业课（{'/'.join(spec[:3])}）"
    if "自命题" in combo:
        return "self", "自命题专业课"
    if str(row.get("subject_combo") or "").startswith("2027计划"):
        return "unknown", "科目待核（2027计划未采集明细）"
    try:
        ry = int(row.get("year") or 0)
    except (TypeError, ValueError):
        ry = 0
    if ry and ry < 2027:
        return "unknown", "科目待核（暂无明细）"
    return "unknown", "科目待核（2027计划未覆盖）"


def degree_kind_of(major_code: str | None) -> str:
    c = str(major_code or "").strip()
    if len(c) >= 4 and c[2].isdigit():
        return "专硕" if c[2] == "5" else "学硕"
    return "未知"


def annotate_comparability(rows: list[dict]) -> list[dict]:
    """就地为结果行补充 exam_scheme_key / exam_scheme_label / degree_kind。"""
    for r in rows or ():
        key, label = classify_exam_scheme(r)
        r["exam_scheme_key"] = key
        r["exam_scheme_label"] = label
        r["degree_kind"] = degree_kind_of(r.get("major_code") or r.get("raw_key"))
    return rows


def _latest_per_program(rows: list[dict]) -> list[dict]:
    """同一 校×专业码 取最新年份代表行（用于横向分组对比排序与去重统计）。"""
    best: dict[tuple[str, str], dict] = {}
    for r in rows:
        k = (str(r.get("school") or ""), str(r.get("major_code") or r.get("raw_key") or ""))
        prev = best.get(k)
        if prev is None or int(r.get("year") or 0) > int(prev.get("year") or 0):
            best[k] = r
    return list(best.values())


def compute_diff_annotations(rows: list[dict], *, cross_requested: bool = False) -> list[str]:
    """计算跨组/跨专业/跨科目/跨区的确定性差异说明。"""
    if not rows:
        return []
    annotate_comparability(rows)
    keys = {r["exam_scheme_key"] for r in rows}
    degrees = {r["degree_kind"] for r in rows if r.get("degree_kind") != "未知"}
    majors = {str(r.get("major_code") or "")[:4] for r in rows if r.get("major_code")}
    areas = {str(r.get("province_area") or "").strip() for r in rows if r.get("province_area")}
    notes: list[str] = []

    if "11408" in keys and "22408" in keys:
        notes.append(
            "科目差异（11408 vs 22408）：11408（数学一+英语一+408）考察范围大于 22408"
            "（数学二+英语二+408，不含概率论且英二阅读难度通常低于英一），"
            "两者总分不可简单等值，已优先拆成两组各自分别对比。"
        )
    has_408 = any(k == "11408" or k == "22408" or k.startswith("408") for k in keys)
    if has_408 and "self" in keys:
        notes.append(
            "命题差异（统考 408 vs 院校自命题）：全国统考 408 与自命题专业课的题量、"
            "压分尺度不同，跨组对照时请结合超国家线分差和招生名额综合评估。"
        )
    if len(degrees) > 1:
        notes.append(
            "学位类型差异：结果同时包含学硕与专硕（代码第 3 位为 5），两者培养定位、"
            "学制学费及数一/数二配置往往不同。"
        )
    if len(majors) > 1 and (cross_requested or len(keys) > 1):
        notes.append(
            f"跨专业差异：当前对比覆盖 {len(majors)} 个一级学科方向（{'/'.join(sorted(majors)[:6])}），"
            "不同学科国家线基准与招生盘子差异较大。"
        )
    if ("300" in keys or "199" in keys) and (len(keys - {"300", "199"}) > 0):
        notes.append(
            "分制差异：包含 300 分制（管综/医学单科）与 500 分制（或待核制式）专业，总分绝对值不可直接比高低。"
        )
    if "A" in areas and "B" in areas:
        notes.append(
            "国家线分区差异：包含 A 区与 B 区院校（B 区国家线通常低 10 分左右），"
            "跨区比较建议直接看超国家线分差。"
        )
    return notes


def group_for_comparison(rows: list[dict], *, cross_subject_requested: bool = False) -> dict:
    """按可比性分组（同制式≥2条优先置顶）并生成差异标注与 Markdown 摘要。"""
    if not rows:
        return {
            "groups": [],
            "diff_annotations": [],
            "comparable_pairs": 0,
            "markdown_summary": "",
        }
    annotate_comparability(rows)
    buckets: dict[str, dict] = {}
    for r in rows:
        k = r["exam_scheme_key"]
        if k not in buckets:
            buckets[k] = {
                "key": k,
                "label": r["exam_scheme_label"],
                "rows": [],
            }
        buckets[k]["rows"].append(r)

    # 排序规则：先放“组内可比条数 ≥ 2”的桶，再按 11408 > 22408 > 408其他 > 自命题 > 待核
    def _sort_key(b: dict) -> tuple[int, int, str]:
        progs = _latest_per_program(b["rows"])
        is_multi = 0 if len(progs) >= 2 else 1
        return (is_multi, _GROUP_ORDER.get(b["key"], 99), b["key"])

    ordered = sorted(buckets.values(), key=_sort_key)
    groups: list[dict] = []
    comparable_pairs = 0
    md_parts: list[str] = []

    for b in ordered:
        progs = _latest_per_program(b["rows"])
        progs.sort(key=lambda x: (
            -(x.get("score_w") if x.get("score_w") is not None else -999),
            -(x.get("yuanxian") if x.get("yuanxian") is not None else -999),
            str(x.get("school") or ""),
        ))
        n_items = len(progs)
        if n_items >= 2 and b["key"] != "unknown":
            comparable_pairs += n_items
        group_entry = OrderedDict([
            ("key", b["key"]),
            ("label", b["label"]),
            ("n_programs", n_items),
            ("comparable", n_items >= 2 and b["key"] != "unknown"),
            ("items", progs),
            ("rows", b["rows"]),
        ])
        groups.append(dict(group_entry))

        tag = "同口径直接可比" if group_entry["comparable"] else "单列/待核参考"
        if b["key"] == "self":
            head_label = "自命题 / 非408专业课"
        else:
            head_label = b["label"]
        md_parts.append(f"### {head_label}（{n_items} 个院校专业 · {tag}）")
        md_parts.append("| 院校 | 专业 | 学位 | 年份 | 院线 | 超国家线 | 名额 | 分区 |")
        md_parts.append("|---|---|---|---|---|---|---|---|")
        for r in progs[:20]:
            yx = f"{r['yuanxian']}分" if r.get("yuanxian") is not None else ("暂无院线(2027计划)" if r.get("year") == 2027 else "—")
            sw = f"{'+' if (r.get('score_w') or 0) > 0 else ''}{r['score_w']}" if r.get("score_w") is not None else "—"
            qt = f"{r['quota']}人" if r.get("quota") is not None else "—"
            area = f"{r.get('province') or ''}{('/' + r['province_area'] + '区') if r.get('province_area') else ''}" or "—"
            mname = f"{r.get('major_code') or ''} {r.get('major_name') or ''}".strip()
            md_parts.append(
                f"| {r.get('school') or ''} | {mname} | {r.get('degree_kind') or '—'} "
                f"| {r.get('year') or '—'} | {yx} | {sw} | {qt} | {area} |"
            )

    diffs = compute_diff_annotations(rows, cross_requested=cross_subject_requested)
    if diffs:
        md_parts.append("### 跨组 / 跨科目 / 跨区差异标注")
        for d in diffs:
            md_parts.append(f"- {d}")

    if md_parts:
        md_parts.insert(0, "按考试科目制式分组对比结果如下：\n")
    return {
        "groups": groups,
        "diff_annotations": diffs,
        "comparable_pairs": comparable_pairs,
        "markdown_summary": "\n".join(md_parts),
    }
