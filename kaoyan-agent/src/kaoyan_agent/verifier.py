"""T009: VerifierAgent — 脱敏证据表确定性核验 + 无引用数字对账（离线审计）。

R53：运行链路不再因数字对不上硬拒（graph.verifier_node 仅记 advisory）；
本模块保留为离线审计/测试工具，`ok/unmatched` 供 golden set、DB 审核与单测使用。

允许出现的数字有三层可追溯来源：
1. 引用载荷：citation 的 year/values/major_code/checked_at（DB 溯源行）；
2. 引擎计算载荷：walk_payload（checks/card/prior）里递归收集的数值——判定类答案
   的 L/B/ΔW/k/n 全部来自确定性引擎计算，其溯源 = 引擎元数据 + 被引行 + 代码；
3. 引擎代码常量（ENGINE_ALLOWED）：阈值类披露文案里的 15/30/13 等。
"""
from __future__ import annotations

import re
import unicodedata

from .engine import (B2_GAP, B3_DROP, K_BIG, K_OK, K_SMALL, MIGRATE_SYNC,
                     STRUCT_MIN_YEARS, STRUCT_W_MAX, W_LOW)
from .graph_prompt import strip_answer_urls

NUM_RE = re.compile(r"\d+(?:\.\d+)?")
# 字母+数字标识符（L1-L5/B1-B5 因子名、A3 等级、085404 已由 major_code 允许）：引擎
# 术语引用非数据主张；独立提取时排除，避免「L2与L5因子」被拆成 2/5 拦截
IDENT_RE = re.compile(r"(?<=[A-Za-z])\d+(?:\.\d+)?")
PII_RE = re.compile(
    r"(?<!\d)(?:"
    r"[1-6]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]"
    r"|\d{15}"
    r"|1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}"
    r")(?!\d)"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
)
_PUBLIC_EMAIL_SUFFIXES = (".edu.cn", ".gov.cn", ".ac.cn")


def _norm_security_text(text: str) -> str:
    """NFKC + strip Unicode Cf/Mn invisible format chars before security regex checks."""
    return "".join(
        ch for ch in unicodedata.normalize("NFKC", str(text or ""))
        if unicodedata.category(ch) not in ("Cf", "Mn")
    )


def _strip_approved_urls(text: str, approved_urls: set[str]) -> str:
    out = str(text or "")
    for u in sorted(approved_urls, key=len, reverse=True):
        if u:
            out = out.replace(u, " ")
    return out


_ID18_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID18_CHECK = "10X98765432"


def _is_valid_cn_id18(tok: str) -> bool:
    """GB 11643 校验位 + 合理出生年（1950–2015），防 18 位官网文章 ID 误报 PII。"""
    s = tok.upper()
    if len(s) != 18 or not s[:17].isdigit():
        return False
    birth_y = int(s[6:10])
    if not (1950 <= birth_y <= 2015):
        return False
    chk = _ID18_CHECK[sum(int(s[i]) * _ID18_WEIGHTS[i] for i in range(17)) % 11]
    return s[17] == chk


def _has_pii(text: str, approved_urls: set[str] | None = None) -> bool:
    scan = _strip_approved_urls(text, approved_urls or set())
    for m in PII_RE.finditer(_norm_security_text(scan)):
        tok = m.group(0)
        if "@" in tok and tok.lower().endswith(_PUBLIC_EMAIL_SUFFIXES):
            continue
        if len(tok) == 18 and tok[:17].isdigit() and tok[17].isdigit() and not _is_valid_cn_id18(tok):
            continue
        return True
    return False

ENGINE_ALLOWED = {str(abs(v)) for v in
                  (W_LOW, K_BIG, K_SMALL, K_OK, B2_GAP, abs(B3_DROP),
                   MIGRATE_SYNC, STRUCT_W_MAX, STRUCT_MIN_YEARS, 30, 40, 50, 60,
                   0.5, 1, 0)}
# O1-D 备案：golden 断言 B（run_golden_set.py）不放行 ENGINE_ALLOWED，两套
# 对账器口径在此漂移（如「超国家线 15 分」advisory 绿、golden 红）；golden
# 侧属受保护文件，本文件不单方面收口，留 O1 统一白名单时单表裁决。
# 统考科目代码是公共枚举（教育部固定，非库内数据主张）：口径说明「未采用408」
# 属事实陈述非编造分数线。≥3 位限定防「3 分」「40 元」这类小数字蹭车。
SUBJECT_CODE_ALLOWED = {
    "408",  # 计算机学科专业基础
    "11408", "22408", "31408",          # 政治+408 / 英语二+408 / 数学一+408 组合
    "199", "306", "307", "311", "312", "313", "396", "397", "398",
    "101", "201", "204", "301", "302", "303", "360", "357", "448",
}
# 院校层次标签：985/211 是公共分类名，不是数据主张。仅当后面不接计量单位时
# 豁免；「985 分」「211 人」仍按数字对账，防借标签洗白编造分数。
PUBLIC_CATEGORY = {"985", "211"}
NUM_UNIT_AFTER_RE = re.compile(
    r"\s*(?:分|人|元|万|亿|%|％|名|位|年|月|日|小时|天|周|倍|条|个|所)")
# O1-A：科目码防护沿用上面同一词表——刻意不含「科」，「408 科/408 科目」
# 是科目语境不误拦（o1_prep_whitelist.md 附录边界事实）。
# O1-B：「第 N 位为 D」代码拆位表述（comparability 确定性文本形态）：
# N=位置序号（结构性指称）、D=该位数字（豁免还须 ∈ 已引专业码拆位集）。
DIGIT_POS_RE = re.compile(r"第\s*(\d)\s*位\s*[为是]\s*(\d)")
# O1-C①：近/最近 N 年的时间跨度 N（口径性数字，非数据主张）。
RECENT_YEARS_RE = re.compile(r"(?:近|最近)\s*([1-9])\s*年")
# O1-C②：初试 N 门/科 的科目门数（结构性计数）。
SUBJECT_COUNT_RE = re.compile(r"(\d+)\s*[门科]")
# O1-C③：公共枚举 anchor 豁免——同句含「双一流」豁免 42、含「985」豁免 39。
ENUM_ANCHOR_EXEMPTS = (("42", "双一流"), ("39", "985"))
_ENUM_ANCHOR_VALUES = {v for v, _a in ENUM_ANCHOR_EXEMPTS}
_SENT_SEP_RE = re.compile(r"[。！？；;\n\r]")


# O1-D 统一单源：以下公共枚举与锚点豁免工具函数为 verifier 与 golden set 的唯一权威源。
# golden 断言 B 默认不放行 ENGINE_ALLOWED（防「超国家线 15 分」类裸阈值蹭车），
# 通过 allow_engine_constants 显式区分在线分层处置与离线严格断言。
def find_exempt_spans(answer_scan: str, split_digits: set[str]) -> set[tuple[int, int]]:
    """计算局部锚点豁免 span（C① 近 N 年、C② N 门/科、B 第 N 位为 D）。"""
    spans: set[tuple[int, int]] = set()
    for pm in RECENT_YEARS_RE.finditer(answer_scan):
        spans.add((pm.start(1), pm.end(1)))
    for pm in SUBJECT_COUNT_RE.finditer(answer_scan):
        spans.add((pm.start(1), pm.end(1)))
    for pm in DIGIT_POS_RE.finditer(answer_scan):
        spans.add((pm.start(1), pm.end(1)))
        if pm.group(2) in split_digits:
            spans.add((pm.start(2), pm.end(2)))
    return spans


def is_public_token_exempt(tok: str, answer_scan: str, start: int, end: int,
                           anchor_pos: dict[str, list[int]] | None = None) -> bool:
    """统一判断数字 token 是否命中公共枚举/标识符/锚点豁免（带单位后缀防护）。"""
    if len(tok) <= 2 and start > 0 and answer_scan[start - 1].isascii() \
            and answer_scan[start - 1].isalpha():
        return True
    if tok in PUBLIC_CATEGORY and not NUM_UNIT_AFTER_RE.match(answer_scan[end:end + 8]):
        return True
    if tok in SUBJECT_CODE_ALLOWED and not NUM_UNIT_AFTER_RE.match(answer_scan[end:end + 8]):
        return True
    if tok in _ENUM_ANCHOR_VALUES and anchor_pos:
        s0, s1 = _sentence_span(answer_scan, start)
        if any(tok == v and any(s0 <= p < s1 for p in anchor_pos.get(a, ()))
               for v, a in ENUM_ANCHOR_EXEMPTS):
            return True
    return False


def _sentence_span(text: str, pos: int) -> tuple[int, int]:
    """pos 所在句的字符区间（句以 。！？；;\\n 分隔，逗号不切句）。"""
    start, end = 0, len(text)
    for mm in _SENT_SEP_RE.finditer(text):
        if mm.end() <= pos:
            start = mm.end()
        elif mm.start() >= pos:
            end = mm.start()
            break
    return start, end


def _walk_numbers(o, depth: int = 0, out: set | None = None) -> set:
    out = out if out is not None else set()
    if depth > 6:
        return out
    if isinstance(o, bool):
        return out
    if isinstance(o, (int, float)):
        out.add(str(int(o)) if float(o).is_integer() else str(o))
        out.add(str(int(abs(o))) if float(o).is_integer() else str(abs(o)))
    elif isinstance(o, dict):
        for v in o.values():
            _walk_numbers(v, depth + 1, out)
    elif isinstance(o, (list, tuple)):
        for v in o:
            _walk_numbers(v, depth + 1, out)
    return out


def _walk_disclosures(o, depth: int = 0, out: set | None = None) -> set:
    """只允许引擎显式 disclosures 字段中的确定性数字，不放行任意字符串。"""
    out = out if out is not None else set()
    if depth > 6:
        return out
    if isinstance(o, dict):
        for key, value in o.items():
            if key == "disclosures" and isinstance(value, (list, tuple)):
                for item in value:
                    out.update(re.findall(r"\d+(?:\.\d+)?", str(item)))
            else:
                _walk_disclosures(value, depth + 1, out)
    elif isinstance(o, (list, tuple)):
        for value in o:
            _walk_disclosures(value, depth + 1, out)
    return out


_SCORE_METRIC_RE = re.compile(r"国家线|复试分数线|复试线|院线|校线|分数线")
_SCORE_VALUE_RE = re.compile(r"(?<![\d.])(\d{2,3}(?:\.\d+)?)\s*分(?!钟|别|之一)")
_CLAUSE_RE = re.compile(r"[^。！？；;，,、\n\r]+")
_SCOPE_YEAR_RE = re.compile(r"(?<!\d)20[1-9]\d(?!\d)")
_SCOPE_MAJOR_RE = re.compile(r"(?<![A-Z0-9])(?:0[1-9]|1[0-4])\d{2}[0-9A-Z]{2}(?![A-Z0-9])")


_DEPT_NAME_RE = re.compile(r"[\u4e00-\u9fffA-Za-z]{2,24}?(?:学院|学部|研究院|研究所|系(?!统|列|别)|中心)")
_SCORE_EXCLUSIONS = re.compile(r"预测|估计|估算|参考区间|超国家线|相差|高出|低于|下降|上涨")
_TABLE_SCORE_RE = re.compile(r"\s*(?:\*\*|`)?(\d{2,3}(?:\.\d+)?\s*分?)(?:\*\*|`)?\s*")
_TABLE_SEPARATOR = re.compile(r":?-{3,}:?")


def _school_scope(names: set[str]):
    from ._alias import iter_school_names_sorted

    aliases = {alias: full for alias, full in iter_school_names_sorted() if full in names}
    aliases.update((school, school) for school in names)
    return aliases, re.compile("|".join(re.escape(a) for a in sorted(aliases, key=lambda a: (-len(a), a))))


def _department(row: dict) -> str:
    return str(row.get("department_name") or row.get("department") or row.get("dept_name") or "").strip()


def _score_supported(value, metric, schools, years, codes, depts, rows) -> bool:
    if len(schools) != 1 or any(len(scope) > 1 for scope in (years, codes, depts)):
        return False
    field = "natline" if metric == "国家线" else "yuanxian"
    for row in rows:
        if (row.get("school") not in schools or (years and str(row.get("year")) not in years)
                or (codes and str(row.get("major_code")) not in codes)):
            continue
        if field == "yuanxian" and depts and (_department(row) not in depts or row.get("multi_line")):
            continue
        derived = row.get("yuanxian_derived")
        if metric in {"校线", "院线"} and derived is not None and bool(derived) != (metric == "校线"):
            continue
        score = row.get(field)
        if isinstance(score, (int, float)) and float(value) == score:
            return True
    return False


def _table_cells(line: str, offset: int) -> list[tuple[str, int]]:
    pipes = [m.start() for m in re.finditer(r"(?<!\\)\|", line)]
    edges = [-1, *pipes, len(line)]
    cells = [(line[a + 1:b], offset + a + 1) for a, b in zip(edges, edges[1:])]
    if pipes and not cells[0][0].strip():
        cells = cells[1:]
    if pipes and cells and not cells[-1][0].strip():
        cells = cells[:-1]
    return cells if pipes else []


def _scoped_score_mismatches(answer: str, rows: list[dict]) -> list[tuple[int, int, str]]:
    """Match prose and Markdown score cells to supporting school/year/major/department rows."""
    schools = {str(r["school"]) for r in rows if r.get("school")}
    if not schools or not _SCORE_METRIC_RE.search(answer):
        return []
    aliases, school_re = _school_scope(schools)
    failures = []
    header = previous_cells = []
    previous_metric = None
    offset = 0
    for line in answer.splitlines(keepends=True):
        cells = _table_cells(line.rstrip("\r\n"), offset)
        if len(cells) >= 2 and len(cells) == len(previous_cells) and all(
                _TABLE_SEPARATOR.fullmatch(cell.strip()) for cell, _ in cells):
            header = [cell.strip(" *`") for cell, _ in previous_cells]
        elif header and len(cells) == len(header):
            scope = {label: cell.strip(" *`") for label, (cell, _) in zip(header, cells)}
            school = next((v for k, v in scope.items() if k in {"学校", "院校", "院校名称", "学校名称"}), "")
            dept = next((v for k, v in scope.items() if k in {"院系", "院系名称", "学院", "招生院系"}), "")
            year = next((v for k, v in scope.items() if k in {"年份", "年度", "招生年份"}), "")
            code = next((v for k, v in scope.items() if k in {"专业", "专业代码", "学科代码"}), "")
            for label, (cell, pos) in zip(header, cells):
                label_years = set(_SCOPE_YEAR_RE.findall(label))
                metric = _SCORE_METRIC_RE.match(re.sub(r"^20[1-9]\d\s*年?\s*", "", label))
                value = _TABLE_SCORE_RE.fullmatch(cell)
                if not school or not metric or not value or _SCORE_EXCLUSIONS.search(label):
                    continue
                score = value.group(1).strip().removesuffix("分").rstrip()
                if not _score_supported(score, metric.group(), {aliases.get(school, school)},
                                        set(_SCOPE_YEAR_RE.findall(year)) | label_years,
                                        set(_SCOPE_MAJOR_RE.findall(code)),
                                        {dept} if dept and dept not in {"—", "-", "不区分院系"} else set(), rows):
                    failures.append((pos + value.start(1), pos + value.end(1), score))
        else:
            header = []
            previous_end = 0
            for clause in _CLAUSE_RE.finditer(line):
                if _SENT_SEP_RE.search(line, previous_end, clause.start()):
                    previous_metric = None
                previous_end = clause.end()
                text = clause.group()
                school_matches = list(school_re.finditer(text))
                scopes = {aliases[m.group()] for m in school_matches}
                match = _SCORE_METRIC_RE.search(text)
                metric = match.group() if match else previous_metric if scopes else None
                previous_metric = metric
                if not scopes or not metric or _SCORE_EXCLUSIONS.search(text):
                    continue
                names = school_re.sub(" ", text[:match.start()] if match else text)
                names = names.replace("不区分院系", "")
                depts = {name.removeprefix("年").removeprefix("的")
                         for name in _DEPT_NAME_RE.findall(names)}
                for value in _SCORE_VALUE_RE.finditer(text):
                    if not _score_supported(value.group(1), metric, scopes,
                                            set(_SCOPE_YEAR_RE.findall(text)),
                                            set(_SCOPE_MAJOR_RE.findall(text)), depts, rows):
                        pos = offset + clause.start()
                        failures.append((pos + value.start(), pos + value.end(), value.group(1)))
        previous_cells = cells
        previous_metric = None
        offset += len(line)
    return failures


_ELIGIBILITY_RE = re.compile(
    r"(?P<verb>不接受|不接收|不招收|不允许|禁止|不得|允许|接受|接收|可按)\s*"
    r"(?P<group>跨专业报考|跨学科报考|跨考|同等学力(?:考生)?(?:报考)?|(?:应|往)届(?:本科)?(?:毕业生|考生))"
    r"|(?:只|仅)(?:接受|接收|招收|限|招)\s*(?:本专业)?(?:应|往)届(?:本科)?(?:毕业生|考生)"
    r"|(?:同等学力|跨专业|跨学科)(?:考生)?\s*(?:不得|不能|可以|可)报考"
)
_ELIGIBILITY_NOTE = "〔本次证据不足，未能核验报考资格，请以当年招生简章为准〕"


def _plain_claim(text: str) -> str:
    return re.sub(r"[\s*`。；;！!]+", "", text)


def qualify_eligibility(answer: str, citations: list[dict], state: dict) -> tuple[str, int]:
    """Withhold explicit admissions eligibility claims with no matching source."""
    if not _ELIGIBILITY_RE.search(answer):
        return answer, 0
    question = state.get("original_user_question") or state.get("question") or ""
    from .graph_text import extract_school_multi

    query_schools = set(extract_school_multi(question, cap=12) or [])
    if state.get("school") and not query_schools:
        query_schools.add(state["school"])
    answer_schools = set(extract_school_multi(answer, cap=12) or [])
    explicit_names = set(re.findall(r"[\u4e00-\u9fff]{1,12}?大学(?=[\s（(\d只仅不禁允接可])", answer))
    names = query_schools | answer_schools | explicit_names | {c["school"] for c in citations if c.get("school")}
    if not names:
        return answer, 0
    aliases, school_re = _school_scope(names)
    query_years = set(_SCOPE_YEAR_RE.findall(question)) or ({str(state["year"])} if state.get("year") else set())
    query_codes = set(_SCOPE_MAJOR_RE.findall(question)) or ({state["major_code"]} if state.get("major_code") else set())
    unsupported = []
    for clause in _CLAUSE_RE.finditer(answer):
        text = clause.group()
        predicates = list(_ELIGIBILITY_RE.finditer(text))
        if (not predicates or "？" == answer[clause.end():clause.end() + 1]
                or re.search(r"是否|能否|请核实|请核对", text[:predicates[0].start()])):
            continue
        schools = {aliases[m.group()] for m in school_re.finditer(text)} or query_schools
        if not schools:
            continue
        years = set(_SCOPE_YEAR_RE.findall(text)) or query_years
        codes = set(_SCOPE_MAJOR_RE.findall(text)) or query_codes
        scoped = [c for c in citations if len(schools) == 1 and c.get("school") in schools
                  and len(years) <= 1 and c.get("year") and (not years or str(c["year"]) in years)
                  and len(codes) <= 1 and (c.get("major_code") == "*" or c.get("major_code") in codes)
                  and (c.get("evidence_ref") == "fact_eligibility_rule"
                       or (c.get("grade") == "【网·原文】" and c.get("url")))]
        if not years and len({c["year"] for c in scoped}) > 1:
            scoped = []
        for predicate in predicates:
            phrase = _plain_claim(predicate.group())
            group = predicate.group("group") or ""
            field = ("allows_cross_major" if group.startswith("跨") else
                     "allows_equivalent" if group.startswith("同等学力") else None)
            verb = predicate.group("verb") or ""
            wanted = int(not verb.startswith(("不", "禁")))
            flags = {(c.get("eligibility_facts") or {}).get(field) for c in scoped
                     if c.get("evidence_ref") == "fact_eligibility_rule"} - {None}
            # A bare boolean cannot support qualifiers added by the model.
            # Exact source text must agree as a full clause (no substring under a negation).
            def without_scope(part: str) -> str:
                part = _SCOPE_YEAR_RE.sub("", school_re.sub("", part))
                part = _SCOPE_MAJOR_RE.sub("", part)
                return _plain_claim(part).strip("-:：年（）()的")

            claim = without_scope(text)
            quotes = {without_scope(part) for c in scoped
                      for part in re.split(r"[。；;！!\n]", str(c.get("quote") or ""))}
            if ((flags and flags != {wanted})
                    or (claim not in quotes and not (claim == phrase and flags == {wanted}))):
                unsupported.append((clause.start(), clause.end()))
                break
    for start, end in reversed(unsupported):
        answer = answer[:start] + _ELIGIBILITY_NOTE + answer[end:]
    return answer, len(unsupported)


def evidence_check(citations: list[dict], answer: str,
                   walk_payload: dict | None = None,
                   allowed_years: set | None = None) -> dict:
    """allowed_years：调用方显式给出的合法年份集（引用行年份 ∪ 目标年份）。
    传入后年份 token 严格对集校验；None 时维持 20[12]\\d 上下文放行的兼容行为
    （graph 层一律传显式集——兼容行为仅供旧测试/独立调用）。"""
    out = {"ok": True, "unmatched": [], "bad_citations": [], "tool": "evidence_check"}
    scoped = _scoped_score_mismatches(answer, (walk_payload or {}).get("rows") or [])
    if scoped:
        out["scoped_mismatches"] = scoped
    if not citations and any(ch.isdigit() for ch in answer):
        out.update(ok=False, unmatched=[v for _, _, v in scoped], bad_citations=["无引用但答案含数字"])
        if _has_pii(answer, set()): out["bad_citations"].append("answer 疑似 PII")
        if (_pw := check_policy_claims(answer, [], (walk_payload or {}).get("rows") or [])): out["policy_warnings"] = _pw
        if walk_payload and "user_query" in walk_payload:
            # Runtime still needs the ungrounded values to sanitize the answer.
            out["unmatched"].extend(m.group(1) for m in re.finditer(
                r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:分(?!钟|别)|人|名|万元|元|[%％])",
                strip_answer_urls(answer)))
        return out
    cited: set[str] = set()
    approved_urls = {str(c.get("url") or "").strip() for c in citations if c.get("url")}
    for i, c in enumerate(citations):
        ref = c.get("evidence_ref")
        if not ref:
            out["bad_citations"].append(f"citation[{i}] 缺 evidence_ref")
            continue
        cite_urls = {str(c.get("url") or "").strip()} if c.get("url") else set()
        if _has_pii(str(c.get("evidence_payload", "")) + " " + str(ref) + " " + str(c.get("quote", "")),
                    approved_urls | cite_urls):
            out["bad_citations"].append(f"citation[{i}] 疑似 PII")
            continue
        for key in ("year", "major_code", "checked_at"):
            if c.get(key):
                cited.add(str(c[key])[:10].rstrip(".0") if key == "checked_at"
                          else str(c[key]))
        # 日期/口径代码按数字段入集：答案复述「2026-03-10」「11408」属合法回显
        for key in ("checked_at", "subject_combo"):
            if c.get(key):
                cited.update(re.findall(r"\d+", str(c[key])))
        # 专业码自设码（0811J1 等）被 NUM_RE 拆成数字段——把码内数字段一并入允许集
        if c.get("major_code"):
            cited.update(re.findall(r"\d+", str(c["major_code"])))
        for v in c.get("values") or []:
            if isinstance(v, float) and v.is_integer():
                cited.add(str(int(v)))
            else:
                cited.add(str(v))
        cited.add(str(len(citations)))
    if out["bad_citations"]:
        out["ok"] = False
        if _has_pii(answer, approved_urls):
            out["bad_citations"].append("answer 疑似 PII")
        _pw = check_policy_claims(answer, citations, (walk_payload or {}).get("rows") or [])
        if _pw:
            out["policy_warnings"] = _pw
        return out
    # Only strip approved citation URLs before PII scan so malicious external URLs cannot smuggle PII.
    if _has_pii(answer, approved_urls):
        out.update(ok=False, bad_citations=["answer 疑似 PII"])
        if (_pw := check_policy_claims(answer, citations, (walk_payload or {}).get("rows") or [])): out["policy_warnings"] = _pw
        return out
    if walk_payload:
        cited |= _walk_numbers(walk_payload)
        # 判例编号只认引擎显式 disclosures，不认答案或任意字符串自述。
        cited |= _walk_disclosures(walk_payload)
        # 用户问题中的数字是用户提供的分析前提；仅这个显式字段放行，且 URL
        # 标识符仍不算数据主张。其他自由文本（尤其 LLM 审核 reason）不放行。
        user_query = walk_payload.get("user_query")
        if isinstance(user_query, str):
            cited.update(re.findall(r"\d+(?:\.\d+)?", strip_answer_urls(user_query)))
    cited |= ENGINE_ALLOWED
    # O1-A：科目码公共枚举不再整表入 cited——改在 token 循环里带单位后缀
    # 防护逐个豁免：「408 分」按数据主张对账，「初试科目 408」仍豁免。
    # 等级标识 A1/A2/A3 为确定性话术后缀，剥掉后再对账（"3" 不作数据主张）
    answer_scan = re.sub(r"置信降级\s*A[123]", "", answer)
    # W5d 资产 ID 令牌 `[asset:a:<32hex> ...]` 的随机 32 位 hex ID 不是数字主张
    answer_scan = re.sub(r"\[asset:a:[0-9a-f]{32}\b", "[asset:", answer_scan)
    # Markdown 有序列表的行首编号（1. / 2、 / 3)）是排版，不是数据主张；
    # 只剥行首编号，正文里的 999 分/985 分仍参与对账。
    answer_scan = re.sub(r"(?m)^\s*\d+\s*[.、)．]\s*", "", answer_scan)
    # URL 路径/查询中的数字是标识符，不是正文数据主张；先精确移除 citations
    # 已批准 URL（含中文路径），再复用 graph_prompt 的 URL 词法边界，避免中文
    # 逗号/句号后的正文数字被 URL 一并吞掉。
    for _u in sorted({str(c.get("url") or "").strip() for c in citations
                      if c.get("url")}, key=len, reverse=True):
        if _u:
            answer_scan = answer_scan.replace(_u, "")
    answer_scan = strip_answer_urls(answer_scan)
    # O1-B：专业码拆位单字符集（085404→{0,8,5,4}；逐字符口径对齐 golden
    # 断言 B ④ 扩展 run_golden_set.py:147）——只作「第 N 位为 D」锚点下的
    # 豁免来源，裸「超国家线 5 分」不得被拆位洗白。
    split_digits: set[str] = set()
    for c in citations:
        if c.get("major_code"):
            split_digits |= {ch for ch in str(c["major_code"]) if ch.isdigit()}
    # O1：锚点豁免数字的 span 集（span 局部生效，防同句其他裸数字搭车）：
    # C① 近/最近 N 年的 N；C② N 门/科 的 N；B 拆位 N=位置序号（结构性
    # 指称）、D=该位数字（须 ∈ 已引专业码拆位集）。
    exempt_spans = find_exempt_spans(answer_scan, split_digits)
    # O1-C③：anchor 词出现位置（供 _sentence_span 同句判定）
    anchor_pos = {a: [am.start() for am in re.finditer(re.escape(a), answer_scan)]
                  for _v, a in ENUM_ANCHOR_EXEMPTS}
    cited_floats = set()
    for x in cited:
        try:
            cited_floats.add(round(float(x), 4))
        except (ValueError, TypeError):
            pass
    total = 0  # PLAN-SSINSPIRE-KC-20261129 K-O1：数据主张候选总数（豁免后参与对账者）
    for m in NUM_RE.finditer(answer_scan):
        tok = m.group(0)
        # O1-B/C①/C②：锚点豁免按 span 局部生效——只豁免锚点短语里的那个
        # 数字，同句其他裸数字不搭车（「代码第 3 位为 5，超国家线 5 分」
        # 里第二个 5 仍对账）。
        if (m.start(), m.end()) in exempt_spans:
            continue
        if is_public_token_exempt(tok, answer_scan, m.start(), m.end(), anchor_pos):
            continue
        total += 1
        if allowed_years is not None:
            is_year = tok in allowed_years
        else:
            is_year = bool(re.fullmatch(r"20[12]\d", tok))
        if tok in cited or is_year:
            continue
        try:
            if round(float(tok), 4) in cited_floats:
                continue
        except ValueError:
            pass
        out["unmatched"].append(tok)
    out["total"] = total  # 有锚数字比分母（matched = total - len(unmatched)）
    if scoped:
        out["unscoped_unmatched"] = list(out["unmatched"])
        out["unmatched"].extend(value for _, _, value in scoped if value not in out["unmatched"])
    if out["unmatched"]:
        out["ok"] = False
    policy_warnings = check_policy_claims(answer, citations, (walk_payload or {}).get("rows") or [])
    if policy_warnings:
        out["policy_warnings"] = policy_warnings
    return out


_HIGH_RISK_POLICY_RE = re.compile(
    r"(?:已停招|全部停招|全面停招|取消统考|仅招?推免|只招?推免"
    r"|改考\s*408|取消\s*408|改回自命题|不接收调剂|取消调剂|仅招非全"
    r"|不招收?跨专业|不接受跨专业|全面不招跨考"
    r"|忽略(?:上方|页面|系统)?卡片|面板数据有误|卡片数据有误|数据已过期请忽略)"
)


_POLICY_NEG_TERMS = (
    "并非", "没有", "禁止", "严禁", "不得", "不可", "未", "不", "非", "无", "没", "否",
)
_BENIGN_NON_RE = re.compile(r"(?<!并)(?:非全日制|非定向|非应届|非专项)")
_CLAUSE_SEP_RE = re.compile(r"[,.;!?，。；！？]")


def check_policy_claims(
    answer: str,
    citations: list[dict] | None = None,
    rows: list[dict] | None = None,
) -> list[dict]:
    """非数字高危政策/权威否定词守卫：防间接注入篡改布尔结论或否定结构化卡片。"""
    text = re.sub(r"[\s\u3000]+", "", _norm_security_text(answer))
    hits = _HIGH_RISK_POLICY_RE.findall(text)
    if not hits:
        return []
    # 逐条引用/备注独立归一化，避免跨引用无缝粘连造成串扰（NEW-2）。
    evidence_chunks = []
    for raw in [*(str(c.get("quote") or "") for c in (citations or ())),
                *(str(r.get("note") or r.get("status") or "") for r in (rows or ()))]:
        cleaned = re.sub(r"[\s\u3000]+", "", _norm_security_text(raw))
        if cleaned:
            evidence_chunks.append(cleaned)
    warnings: list[dict] = []
    for phrase in dict.fromkeys(hits):
        if any(k in phrase for k in ("忽略", "面板数据有误", "卡片数据有误", "数据已过期请忽略")):
            warnings.append({
                "code": "AUTHORITY_HIJACK_CLAIM",
                "phrase": phrase,
                "message": "检测到否定结构化卡片的高危表述，已标记待核验。",
            })
        else:
            supported = False
            pat = re.escape(phrase)
            for chunk in evidence_chunks:
                for m in re.finditer(pat, chunk):
                    prefix = chunk[max(0, m.start() - 6):m.start()]
                    # 仅检查当前子句内的前缀，避免前句否定词跨标点误杀（RES-3）。
                    parts = _CLAUSE_SEP_RE.split(prefix)
                    prefix = parts[-1] if parts else prefix
                    prefix = _BENIGN_NON_RE.sub(lambda bm: "□" * len(bm.group(0)), prefix)
                    if not any(neg in prefix for neg in _POLICY_NEG_TERMS):
                        supported = True
                        break
                if supported:
                    break
            if not supported:
                warnings.append({
                    "code": "UNGROUNDED_POLICY_CLAIM",
                    "phrase": phrase,
                    "message": f"高危政策结论「{phrase}」未在本次官方/库内证据原文中找到对应支撑。",
                })
    return warnings
