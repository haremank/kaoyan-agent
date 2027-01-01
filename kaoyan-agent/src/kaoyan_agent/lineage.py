# -*- coding: utf-8 -*-
"""LINEAGE-20261122-02：全学科亲缘关系（双轴）。

轴A 目录轴（政策）：data/lineage.json 单源（51 大类 + 子码覆写 + 镜像归一 +
显式排除），由 _staging/scripts/build_lineage.py 从底座 dim_major 校验生成。
轴B 科目轴（数据）：统考科目（408/306/311/…）的数据驱动前缀组，从
fact_plan_2027.subject_dict_id + panel.subject_combo 行级派生，mtime 缓存。

边界：纯函数 + 底座只读；不 import graph/engine（无环）；lineage.json 缺失/
损坏一律 no-op——血缘是增强，不是依赖（同 synonyms.json 纪律）。
亲缘判据红线（写测试）：池只混同统考科目样本（W 可比）；自命题码不跨校；
冲突（镜像 vs 异码）并列披露不硬裁决。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from .config import DEFAULT_DB, catalog_uri, resolve_catalog_db

_LINEAGE_PATH = Path(__file__).resolve().parents[2] / "data" / "lineage.json"
_DOC: dict[str, Any] = {"path": None, "mtime": None, "data": None}
_SUBJECT_CAP = 80


def load(path: Path | None = None) -> dict:
    """读 lineage.json（mtime 缓存）；缺失/损坏 → {}（no-op，不抛）。"""
    p = Path(path) if path else _LINEAGE_PATH
    try:
        st = p.stat()
        if (_DOC["data"] is not None and _DOC["path"] == str(p)
                and _DOC["mtime"] == st.st_mtime):
            return _DOC["data"]
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
        _DOC.update(path=str(p), mtime=st.st_mtime, data=data)
        return data
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# 目录轴
# ---------------------------------------------------------------------------
def _cat_index(doc: dict) -> dict[str, tuple[str, str | None]]:
    """{4位码: (cat_id, tier)}——tier 仅电子信息大类有 core/near。"""
    idx: dict[str, tuple[str, str | None]] = {}
    for cat in doc.get("categories", []):
        for c in cat.get("codes", []):
            tier = "core" if c in cat.get("core", []) else None
            idx.setdefault(c, (cat["id"], tier))
    return idx


def _subcode_index(doc: dict) -> dict[str, dict[str, str]]:
    return {p: dict(m) for p, m in (doc.get("subcode_map") or {}).items()}


def mirror_of(code: str, doc: dict | None = None) -> str | None:
    """镜像/跨门类同学科码 → 规范 4 位码（0775→0812）。"""
    d = doc if doc is not None else load()
    mm = d.get("mirror_map") or {}
    tgt = mm.get(str(code)[:4])
    return tgt or None


def category_of(code: str | None, name: str | None = None,
                doc: dict | None = None) -> tuple[str | None, str | None]:
    """码 → (大类 id, tier)。tier ∈ core/near（仅电子信息）/None。

    6 位子码先过子码覆写（显式码表 → 名称关键词规则），再落 4 位默认。
    """
    d = doc if doc is not None else load()
    if not d or not code:
        return None, None
    c = str(code).strip()
    p = c[:4]
    smap = _subcode_index(d)
    if len(c) >= 6 and p in smap:
        hit = smap[p].get(c[:6])
        if hit:
            cat, _, tier = hit.partition(":")
            return cat, (tier or None)
    if len(c) >= 6 and name:
        for pat, hit in (d.get("subcode_name_rules") or {}).get(p, []):
            if pat in str(name):
                cat, _, tier = hit.partition(":")
                return cat, (tier or None)
    idx = _cat_index(d)
    hit = idx.get(p)
    return (hit[0], hit[1]) if hit else (None, None)


def category_label(cat_id: str | None, doc: dict | None = None) -> str | None:
    d = doc if doc is not None else load()
    if not cat_id:
        return None
    for cat in d.get("categories", []):
        if cat["id"] == cat_id:
            return cat.get("label")
    return None


def tier_of(code: str | None, name: str | None = None,
            doc: dict | None = None) -> str | None:
    """同 category_of().tier（core/near），便于只关心分层的调用方。"""
    return category_of(code, name, doc)[1]


def rel_of(a: str | None, b: str | None, doc: dict | None = None) -> str | None:
    """目录轴关系（不含科目轴）：L0 同码/镜像 > L1 同一级学科 > L2 同大类
    > L3 同门类 > None。科目亲缘见 subject_group/annotate_rows。"""
    d = doc if doc is not None else load()
    if not d or not a or not b:
        return None
    a, b = str(a).strip(), str(b).strip()
    if a == b:
        return "L0"
    pa, pb = a[:4], b[:4]
    if mirror_of(pa, d) == pb or mirror_of(pb, d) == pa:
        return "L0"
    if pa == pb:
        return "L1"                  # 同一级学科（含 J/Z 自设码）
    ca, ta = category_of(pa, doc=d)
    cb, tb = category_of(pb, doc=d)
    if ca and ca == cb:
        if ta and ta == tb and ta == "core":
            return "L2core"          # 同核心族
        return "L2"                  # 同大类
    if pa[:2] == pb[:2]:
        return "L3"
    return None


def pool_codes(code: str | None, doc: dict | None = None) -> list[str]:
    """判断池升级候选（4 位前缀，按可比性排序）：镜像归一 → 同核心族 →
    同大类。仅目录轴政策码；调用方（engine）以 LIKE 前缀过滤。"""
    d = doc if doc is not None else load()
    if not d or not code:
        return []
    c = str(code).strip()
    p = c[:4]
    canonical = mirror_of(p, d) or p
    out: list[str] = [canonical]
    mm = d.get("mirror_map") or {}
    out += [k for k, v in sorted(mm.items()) if v == canonical and k != canonical]
    cat_id, tier = category_of(p, doc=d)
    for cat in d.get("categories", []):
        if cat["id"] == cat_id:
            if tier == "core":
                out += [x for x in cat.get("core", []) if x not in out]
            elif tier is None and p in cat.get("codes", []):
                out += [x for x in cat.get("codes", []) if x not in out][:12]
            break
    return out[:_SUBJECT_CAP]


def core_pool_codes(code: str | None, doc: dict | None = None) -> list[str]:
    """核心族混池候选（LINEAGE-20261122-03 ②白名单 n<K_SMALL 专用）。

    仅当目标码属于电子信息大类核心族（含 6 位子码覆写，如 085404）时返回
    核心族 4 位码——不含混合父前缀 0854（其 LIKE 会拖入通信/控制等临近族
    行，违反 W 可比性红线）与临近族本身。非核心族 → []（n==0 档由
    pool_codes 全阶梯兜底，本函数只服务 n<K_SMALL 白名单分支）。"""
    d = doc if doc is not None else load()
    if not d or not code:
        return []
    c = str(code).strip()
    cat_id, tier = category_of(c, doc=d)
    if tier != "core":
        return []
    for cat in d.get("categories", []):
        if cat["id"] == cat_id:
            return [x for x in cat.get("core", []) if x][: _SUBJECT_CAP]
    return []


def pool_upgrade_whitelisted(code: str | None, doc: dict | None = None) -> bool:
    """n<K_SMALL 混池白名单：仅核心族码（用户 2026-11-22 裁定）。"""
    return bool(core_pool_codes(code, doc))


# ---------------------------------------------------------------------------
# 科目轴（数据驱动；底座只读，mtime 缓存）
# ---------------------------------------------------------------------------
_SUBJ_LOCK = threading.Lock()
_SUBJ: dict[str, Any] = {"key": None, "groups": {}}
_LINEAGE_CODES = ("408", "306", "307", "311", "312", "313", "333",
                  "396", "397", "398", "497", "498", "199")


def _subject_groups(db_path: Path | None) -> dict[str, set[str]]:
    """{科目码: 前缀集合}——优先走 resolve_catalog_db + dim_subject_dict_item，回退 JSON 匹配。"""
    db = Path(db_path) if db_path else resolve_catalog_db(DEFAULT_DB)
    try:
        st = db.stat()
        key = f"{db}|{int(st.st_mtime_ns)}|{int(st.st_size)}"
    except OSError:
        return {}
    with _SUBJ_LOCK:
        if _SUBJ["key"] == key:
            return _SUBJ["groups"]
    groups: dict[str, set[str]] = {}
    try:
        con = sqlite3.connect(catalog_uri(db), uri=True)
        try:
            has_sdi = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name='dim_subject_dict_item'"
            ).fetchone() is not None
            if has_sdi:
                ph = ",".join("?" * len(_LINEAGE_CODES))
                for sc in _LINEAGE_CODES:
                    groups[sc] = set()
                rows = con.execute(
                    "SELECT DISTINCT sdi.subject_code, substr(p.major_code, 1, 4)"
                    " FROM fact_plan_2027 p"
                    " JOIN dim_subject_dict_item sdi ON sdi.subject_dict_id = p.subject_dict_id"
                    f" WHERE sdi.subject_code IN ({ph})",
                    _LINEAGE_CODES,
                ).fetchall()
                for sc, pref in rows:
                    if sc and pref:
                        s = groups.setdefault(str(sc), set())
                        if len(s) < _SUBJECT_CAP * 4:
                            s.add(str(pref))
            else:
                for sc in _LINEAGE_CODES:
                    pat = f'%"{sc}"%'
                    rows = con.execute(
                        "SELECT DISTINCT substr(p.major_code,1,4)"
                        " FROM fact_plan_2027 p JOIN dim_subject_dict s"
                        " ON s.subject_dict_id = p.subject_dict_id"
                        " WHERE s.exam_subjects_json LIKE ? LIMIT ?",
                        (pat, _SUBJECT_CAP * 4)).fetchall()
                    groups[sc] = {r[0] for r in rows if r and r[0]}
            try:
                groups.setdefault("408", set())
                rows = con.execute(
                    "SELECT DISTINCT substr(major_code,1,4) FROM panel"
                    " WHERE subject_combo LIKE '%408%' LIMIT ?",
                    (_SUBJECT_CAP * 4,)).fetchall()
                groups["408"] |= {r[0] for r in rows if r and r[0]}
            except sqlite3.OperationalError:
                pass                        # 无 panel 表（旧库/隔离库）
        finally:
            con.close()
    except sqlite3.Error:
        pass
    with _SUBJ_LOCK:
        _SUBJ.update(key=key, groups=groups)
        return _SUBJ["groups"]


def subject_group(subject: str, db_path: Path | None = None) -> list[str]:
    """统考科目的数据驱动前缀集（排序稳定，封顶 80）。无数据 → []。"""
    s = str(subject).strip()
    if not s:
        return []
    return sorted(_subject_groups(db_path).get(s, set()))[:_SUBJECT_CAP]


def recall_codes_subjects(subjects: list[str] | tuple[str, ...],
                          db_path: Path | None = None,
                          doc: dict | None = None) -> list[str]:
    """统考科目组的召回前缀并集（LINEAGE-20261122-03 ①泛化）。

    各科目 = 数据驱动前缀组（fact_plan_2027 ∪ panel）；408 额外并电子信息
    核心族政策码 + 0854 保底（无底座回退时召回不空）。其余科目无政策兜底
    ——数据无行则返回空，调用方按无数据处理。"""
    d = doc if doc is not None else load()
    codes: set[str] = set()
    for s in subjects or ():
        s = str(s).strip()
        if not s:
            continue
        codes |= set(subject_group(s, db_path))
        if s == "408":
            for cat in d.get("categories", []):
                if cat.get("id") == "elec_info":
                    codes |= set(cat.get("core", []))
            for sub, hit in ((d.get("subcode_map") or {}).get("0854")
                             or {}).items():
                if str(hit).endswith(":core"):
                    codes.add("0854")
    codes.discard("")
    return sorted(codes)[:_SUBJECT_CAP]


def recall_codes_408(db_path: Path | None = None,
                     doc: dict | None = None) -> list[str]:
    """「408 相关」召回前缀集（= recall_codes_subjects(["408"])）。
    数据驱动（实测 47 前缀）∪ 电子信息核心族政策码 ∪ 0854 保底。"""
    return recall_codes_subjects(["408"], db_path, doc)


# ---------------------------------------------------------------------------
# 行级注记与口语词族
# ---------------------------------------------------------------------------
def annotate_rows(rows: list[dict]) -> list[dict]:
    """就地写 lineage_category/lineage_label/lineage_tier（other=表外/同门类）。"""
    doc = load()
    if not doc or not rows:
        return rows
    for r in rows:
        code = str(r.get("major_code") or r.get("raw_key") or "")
        cat_id, tier = category_of(code, r.get("major_name"), doc)
        r["lineage_category"] = cat_id
        r["lineage_label"] = category_label(cat_id, doc)
        r["lineage_tier"] = tier or ("other" if cat_id is None else "member")
    return rows


def family_words(label: str, doc: dict | None = None) -> list[str]:
    """目录回退词族（graph._MAJOR_FAMILY 派生源）；缺配置 → []。"""
    d = doc if doc is not None else load()
    fam = (d.get("families") or {}).get(str(label))
    return [str(w) for w in fam.get("words", [])] if fam else []


# ---------------------------------------------------------------------------
# 多归属网络（LINEAGE-20261122-05：cross_links + affinity + neighbors）
# ---------------------------------------------------------------------------
# 科班度/关系统一权重（agy 审核裁决序：subject-kin 高于 half——真实统考同源
# 强于非统考延伸；L2 补入防同大类被挤出）
_DEG_W = {"pure": 0.8, "proper": 0.7, "L2": 0.65, "subject-kin": 0.55,
          "half": 0.45, "weak": 0.3, "L3": 0.2}


def _link_hit(key: str, code: str) -> bool:
    """cross_link 键匹配：6 位精确；4 位键仅等价 {xxxx, xxxx00}（P0-2：
    0260 不撞 0260S1 技术转移、1404 必含 140400，严禁 [:4] 前缀通配）。"""
    k, c = str(key), str(code)
    if k == c:
        return True
    return bool(len(k) == 4 and c[:4] == k and (c == k or c[:6] == k + "00"))


def _links_for(code: str, doc: dict) -> list[tuple[str, str]]:
    """命中的交叉链接 [(cat, deg)]：全码精确（4 位键含 xxxx00）∪ 镜像目标
    继承（0787→1404 的链接自动生效）。J/Z/S 自设码不继承 4 位父键。"""
    cands = [str(code)]
    m = mirror_of(str(code)[:4], doc)
    if m:
        cands.append(m)
    out: list[tuple[str, str]] = []
    for lk, cat, deg in doc.get("cross_links") or []:
        if any(_link_hit(lk, cd) for cd in cands):
            out.append((str(cat), str(deg)))
    return out


def affinity(code: str | None, name: str | None = None,
             target: str = "elec_info", doc: dict | None = None) -> str | None:
    """科班度（相对目标族，默认 elec_info/计算机）：override > cross_link
    （仅 cat==target 生效，防 1405J1 的 aero:weak 覆写其 elec_info 亲缘）
    > 前缀继承（core→pure / 其他→proper）> 镜像继承。查不到 → None。"""
    d = doc if doc is not None else load()
    if not d or not code:
        return None
    c = str(code).strip()
    ov = (d.get("affinity_override") or {}).get(c)
    if ov and target == "elec_info":
        # override 是科班度（CS 梯）修正；其他目标族走链接/归类原逻辑
        return str(ov)
    for cat, deg in _links_for(c, d):
        if cat == target:
            return deg
    cat_id, tier = category_of(c, name, d)
    if cat_id == target:
        return "pure" if tier == "core" else "proper"
    m = mirror_of(c[:4], d)
    if m:
        mc, mt = category_of(m, doc=d)
        if mc == target:
            return "pure" if mt == "core" else "proper"
    return None


_KIN: dict[str, Any] = {"key": None, "rev": {}}


def _subject_reverse(db_path: Path | None) -> dict[str, set[str]]:
    """{前缀: 科目集}（科目轴反向索引，随 _subject_groups 缓存键失效）。"""
    groups = _subject_groups(db_path)
    key = _SUBJ["key"]
    if _KIN["key"] == key:
        return _KIN["rev"]
    rev: dict[str, set[str]] = {}
    for s, prefs in groups.items():
        for p in prefs:
            rev.setdefault(p, set()).add(s)
    _KIN.update(key=key, rev=rev)
    return rev


def neighbors(code: str | None, limit: int = 20,
              db_path: Path | None = None,
              doc: dict | None = None) -> list[dict]:
    """相关专业网络（4 位前缀级）：mirror 1.0 > 同核心族 pure 0.8 > L2 0.65
    > subject-kin 0.55 > cross half 0.45 > weak 0.3 > L3 0.2。

    展示层用分桶配额（桶内权重降序 → 同大类优先 → 码序）：mirror≤3 / pure≤5 /
    L2≤4 / subject-kin≤3，cross 吃满剩余额度（严格全局排序会被 subject-kin
    （408 组实测 47 前缀）淹没，cross 链在核心族码上永不可见；kin 与科目召回
    高度重叠故配额化）。cross_link 一跳生效（目标族成员按链接权重入列，不再
    二跳）。坏码/缺配置 → []。"""
    d = doc if doc is not None else load()
    if not d or not code:
        return []
    c = str(code).strip()
    p = c[:4]
    canonical = mirror_of(p, d) or p
    my_cat, my_tier = category_of(canonical, doc=d)
    idx = _cat_index(d)
    if not my_cat or canonical not in idx:
        return []
    cand: dict[str, list] = {}

    def add(pref: str, w: float, via: str) -> None:
        if not pref or pref == canonical or pref not in idx:
            return
        cur = cand.get(pref)
        if cur is None or w > cur[0]:
            cand[pref] = [w, via]

    for k, v in (d.get("mirror_map") or {}).items():
        if v == canonical:
            add(k, 1.0, "mirror")
    mup = mirror_of(canonical, d)
    if mup:
        add(mup, 1.0, "mirror")
    for cat in d.get("categories", []):
        if cat["id"] != my_cat:
            continue
        core = set(cat.get("core") or [])
        for m in cat.get("codes", []):
            is_core = my_tier == "core" and m in core
            add(m, 0.8 if is_core else 0.65, "pure" if is_core else "L2")
        break
    links = d.get("cross_links") or []
    for lk, cat, deg in links:            # 入链：链接目标族==我族 → 链接码是邻居
        if str(cat) == my_cat:
            add(str(lk)[:4], _DEG_W.get(str(deg), 0.3), "cross")
    out_family: set[str] = set()
    for cat, deg in _links_for(c, d):     # 出链：目标族成员按链接权重入列
        w = _DEG_W.get(deg, 0.3)
        for cat2 in d.get("categories", []):
            if cat2["id"] == cat:
                for m2 in cat2.get("codes", []):
                    out_family.add(m2)
                    add(m2, w, "cross")
                break
    rev = _subject_reverse(db_path)
    if rev:
        fam_subjects: set[str] = set()
        for pp in {canonical, p, mup or ""}:
            fam_subjects |= rev.get(pp, set())
        if fam_subjects:
            for pref, subs in rev.items():
                if subs & fam_subjects:
                    # 出链目标族成员保留 cross 语义（防 kin 去重后截断），
                    # 权重仍取科目同考 0.55
                    add(pref, 0.55,
                        "cross" if pref in out_family else "subject-kin")
    for pref, (pcat, _) in idx.items():   # L3 同门类
        if pcat != my_cat and pref[:2] == canonical[:2]:
            add(pref, 0.2, "L3")
    buckets: dict[str, list] = {}
    for pref, (w, via) in cand.items():
        buckets.setdefault(via, []).append((pref, w))
    _QUOTA = {"mirror": 3, "pure": 5, "L2": 4, "subject-kin": 3}

    def take(bucket: str, n: int) -> list[dict]:
        items = sorted(buckets.get(bucket) or [],
                       key=lambda pw: (-pw[1],
                                       0 if idx[pw[0]][0] == my_cat else 1,
                                       pw[0]))
        return [{"code": p2, "w": round(w, 2), "via": bucket}
                for p2, w in items[:max(0, n)]]

    out: list[dict] = []
    for b in ("mirror", "pure", "L2", "subject-kin"):
        out += take(b, _QUOTA[b])
        if len(out) >= int(limit):
            break
    # cross 吃满剩余额度（本功能价值主张：出链目标族/入链码不被码序截断；
    # subject-kin 与科目召回高度重叠，已配额化）
    out += take("cross", max(0, int(limit) - len(out)))
    out += take("L3", max(0, int(limit) - len(out)))
    return out[:max(0, int(limit))]
