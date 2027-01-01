# -*- coding: utf-8 -*-
"""L13 扫描 PDF / 图片表格 OCR 路由、切片预检、标题复核升级与 PII 脱敏闸门（2026-12-19 ModelScope A10 实证）。

核心原则（对齐 crawl-pipeline/references/lessons.md L12/L13）：
1. HTML 一律走 selectolax.lexbor、文本型 PDF 一律走 pymupdf4llm，绝不把可直解文本送进 VLM；
2. 高宽比 > 4 的长截图（如 1292x10000）按 <=2600px 重叠切分，禁整图直喂 VLM；
3. 三模型原生分工：
   - 批量名单/成绩表主力 -> PaddleOCR-VL-1.8（必须显式 use_cache=True；入库前做标题校验）
   - 复杂 HTML <table> (rowspan/colspan) 与中文标题高保真 -> GLM-OCR（仅限 3 固定提示词，放宽 max_new_tokens）
   - 手写/密集公式 -> Xiaomi-OCR-0（必须官方 LaTeX 提示词）
   - 禁用 transformers 5.16.1 不兼容模型：DeepSeek-OCR-2 / OXR-1.0 / MiniCPM-OCR-1.0
4. 算力与安全硬边界：
   - <20 切片 -> local_or_shanghai（PC 16G <=6 线程或 prod-node 量化兜底）
   - >=20 切片 -> modelscope_cpu（免费 8C/28G + JSONL 断点续跑），急件 --urgent -> modelscope_a10
   - 禁路由至 edge-node / aux-node / relay-node / worker-node
   - 严禁上传生产 .db、凭据或含未脱敏个人 PII 文件至远端；个人姓名/考号列在入库前强制剥离。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

IMG_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"})
HTML_EXTS = frozenset({".html", ".htm", ".xhtml"})
FORBIDDEN_OCR_MODELS = frozenset({"DeepSeek-OCR-2", "OXR-1.0", "MiniCPM-OCR-1.0"})
FORBIDDEN_VLM_HOSTS = frozenset({"edge-node", "aux-node", "relay-node", "worker-node"})
FORBIDDEN_UPLOAD_EXTS = frozenset({".db", ".sqlite", ".sqlite3", ".env", ".key", ".pem", ".p12", ".pfx"})

# 仅白名单原生提示词（防 GLM-OCR/PaddleOCR-VL-1.8/Xiaomi-OCR-0 偏题或幻觉复读）
MODEL_SPECS: dict[str, dict[str, Any]] = {
    "PaddleOCR-VL-1.8": {
        "allowed_prompts": ("OCR:", "Table Recognition:", "Formula Recognition:"),
        "default_max_new_tokens": 1536,
        "require_use_cache": True,
    },
    "GLM-OCR": {
        "allowed_prompts": ("Text Recognition:", "Table Recognition:", "Formula Recognition:"),
        "default_max_new_tokens": 2560,  # HTML <table> 标签较 OTSL 更费 token，防截断
        "require_use_cache": True,
    },
    "Xiaomi-OCR-0": {
        "allowed_prompts": (
            "Extract all text and formulas in markdown format. Formulas should be expressed in LaTeX.",
        ),
        "default_max_new_tokens": 1536,
        "require_use_cache": True,
    },
}

TASK_ROUTER: dict[str, tuple[str, str]] = {
    "ocr": ("PaddleOCR-VL-1.8", "OCR:"),
    "table": ("PaddleOCR-VL-1.8", "Table Recognition:"),
    "html_table": ("GLM-OCR", "Table Recognition:"),
    "formula": (
        "Xiaomi-OCR-0",
        "Extract all text and formulas in markdown format. Formulas should be expressed in LaTeX.",
    ),
}

# 关键业务标题词（PaddleOCR-VL-1.8 实测曾把「一志愿」漏识成「志愿」或「——志愿」）
CRITICAL_TITLE_TERMS = ("一志愿", "调剂", "拟录取", "复试分数线", "复试名单", "破格", "专项计划", "全日制", "非全日制")
PII_COLUMN_KEYWORDS = ("姓名", "考生姓名", "考生编号", "准考证", "身份证", "手机号", "联系电话", "邮箱", "报名号")
_EXAM_ID_RE = re.compile(r"(?<!\d)10\d{13}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SECRET_NAME_RE = re.compile(r"(secret|token|cred|password|cookie|\.env|id_rsa)", re.IGNORECASE)


@dataclass(frozen=True)
class TriageDecision:
    path: str
    route: str  # html_lexbor | pdf_text | pdf_scan | image_ocr | unsupported
    scan_pages: tuple[int, ...] = ()
    text_pages: tuple[int, ...] = ()
    reason: str = ""


def triage_document(path: str | Path, *, min_text_chars_per_page: int = 40) -> TriageDecision:
    """L0 零成本前置分流：HTML/文本型 PDF 绝不进入 VLM OCR 队列。"""
    p = Path(path)
    suf = p.suffix.lower()
    if suf in HTML_EXTS:
        return TriageDecision(str(p), "html_lexbor", reason="HTML direct parse via selectolax.lexbor")
    if suf in IMG_EXTS:
        return TriageDecision(str(p), "image_ocr", reason="Raster image requires OCR routing")
    if suf == ".pdf":
        import pymupdf

        text_pages: list[int] = []
        scan_pages: list[int] = []
        with pymupdf.open(str(p)) as doc:
            for idx, page in enumerate(doc):
                txt = "".join(page.get_text("text").split())
                if len(txt) >= min_text_chars_per_page:
                    text_pages.append(idx)
                elif page.get_images(full=True):
                    scan_pages.append(idx)
                else:
                    # 极短纯文字页（如封面/页码）仍归文本路，不浪费 VLM
                    text_pages.append(idx)
        if scan_pages:
            return TriageDecision(
                str(p),
                "pdf_scan",
                scan_pages=tuple(scan_pages),
                text_pages=tuple(text_pages),
                reason=f"Scanned image pages detected: {len(scan_pages)}/{len(scan_pages) + len(text_pages)}",
            )
        return TriageDecision(
            str(p),
            "pdf_text",
            text_pages=tuple(text_pages),
            reason="Text-extractable PDF -> parse via pymupdf4llm (skip VLM)",
        )
    return TriageDecision(str(p), "unsupported", reason=f"Unsupported extension: {suf}")


def plan_aspect_slices(
    width: int,
    height: int,
    *,
    aspect_limit: float = 4.0,
    max_height: int = 2600,
    overlap: int = 160,
) -> list[tuple[int, int, int, int]]:
    """高宽比 > 4 的超长截图按 <=2600px 水平重叠切分，禁止整图直喂 VLM。"""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image size: {width}x{height}")
    if height <= max_height or (height / float(width)) <= aspect_limit:
        return [(0, 0, width, height)]
    step = max(200, max_height - overlap)
    boxes: list[tuple[int, int, int, int]] = []
    y = 0
    while y < height:
        y2 = min(height, y + max_height)
        boxes.append((0, y, width, y2))
        if y2 >= height:
            break
        y += step
    return boxes


def route_ocr_task(
    task: str,
    total_slices: int,
    *,
    urgent: bool = False,
    large_threshold: int = 20,
    model_override: str | None = None,
    prompt_override: str | None = None,
    host_override: str | None = None,
) -> dict[str, Any]:
    """根据 L13 规则返回模型、强制参数（use_cache=True）、提示词与算力落位。"""
    if task not in TASK_ROUTER:
        raise ValueError(f"Unknown OCR task {task!r}; expected one of {sorted(TASK_ROUTER)}")
    if host_override and host_override in FORBIDDEN_VLM_HOSTS:
        raise ValueError(f"Host {host_override!r} is forbidden for VLM OCR workloads (L13)")

    default_model, default_prompt = TASK_ROUTER[task]
    model = model_override or default_model
    if model in FORBIDDEN_OCR_MODELS:
        raise ValueError(f"Model {model!r} is incompatible with transformers 5.16.1 (L13)")
    if model not in MODEL_SPECS:
        raise ValueError(f"Unsupported OCR model {model!r}")

    spec = MODEL_SPECS[model]
    prompt = prompt_override or default_prompt
    if prompt not in spec["allowed_prompts"]:
        raise ValueError(
            f"Prompt {prompt!r} is not whitelisted for {model}; allowed={spec['allowed_prompts']}"
        )

    if host_override:
        compute_target = host_override
    elif total_slices >= large_threshold:
        compute_target = "modelscope_a10" if urgent else "modelscope_cpu"
    else:
        compute_target = "local_or_shanghai"

    return {
        "schema": "kaoyan-ocr-route/v1",
        "task": task,
        "model": model,
        "prompt": prompt,
        "use_cache": True,  # PaddleOCR-VL-1.8 默认 generation_config 为 false，必须显式 True
        "max_new_tokens": int(spec["default_max_new_tokens"]),
        "total_slices": int(total_slices),
        "compute_target": compute_target,
        "title_check_required": model == "PaddleOCR-VL-1.8" and "table" in task,
    }


def check_upload_safety(paths: list[str | Path]) -> tuple[bool, list[str]]:
    """远端 ModelScope 上传前安全闸门：拦截生产库、凭据与文本内未脱敏 PII。"""
    violations: list[str] = []
    for raw in paths:
        p = Path(raw)
        suf = p.suffix.lower()
        if suf in FORBIDDEN_UPLOAD_EXTS or p.name.lower() == ".env":
            violations.append(f"forbidden_ext:{p.name}")
            continue
        if _SECRET_NAME_RE.search(p.name):
            violations.append(f"secret_like_filename:{p.name}")
            continue
        if p.is_file() and suf in {".txt", ".json", ".jsonl", ".csv", ".md", ".html", ".htm"}:
            txt = p.read_text(encoding="utf-8", errors="ignore")[:200_000]
            if _EXAM_ID_RE.search(txt):
                violations.append(f"pii_exam_id:{p.name}")
            if _PHONE_RE.search(txt):
                violations.append(f"pii_phone:{p.name}")
            if _EMAIL_RE.search(txt):
                violations.append(f"pii_email:{p.name}")
    return (len(violations) == 0), violations


def parse_otsl_table(otsl: str) -> list[list[str]]:
    """将 PaddleOCR-VL-1.8 / Xiaomi-OCR-0 输出的 OTSL 标记解析为二维表格行。"""
    if not otsl or "<fcel>" not in otsl:
        return []
    rows: list[list[str]] = []
    for raw_line in otsl.split("<nl>"):
        line = raw_line.strip()
        if not line:
            continue
        cells: list[str] = []
        # 保留 <fcel>（值单元格）、<ecel>（空单元格），<lcel>/<ucel> 为跨列/跨行续格
        tokens = re.split(r"(<fcel>|<ecel>|<lcel>|<ucel>|<xcel>)", line)
        cur_tag: str | None = None
        for tok in tokens:
            if tok in ("<fcel>", "<ecel>", "<lcel>", "<ucel>", "<xcel>"):
                if tok == "<ecel>":
                    cells.append("")
                cur_tag = tok
            elif cur_tag == "<fcel>":
                cells.append(tok.strip())
                cur_tag = None
        if any(c for c in cells):
            rows.append(cells)
    return rows


class _HtmlTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._in_cell = False
        self._cur_row: list[str] = []
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "tr":
            self._cur_row = []
        elif t in ("td", "th"):
            self._in_cell = True
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._cur_row.append("".join(self._buf).strip())
            self._in_cell = False
            self._buf = []
        elif t == "tr" and self._cur_row:
            if any(self._cur_row):
                self.rows.append(self._cur_row)
            self._cur_row = []


def parse_html_table(html_text: str) -> list[list[str]]:
    """将 GLM-OCR 输出的标准 HTML <table> 解析为二维表格行。"""
    if not html_text or "<table" not in html_text.lower():
        return []
    parser = _HtmlTableParser()
    parser.feed(html_text)
    return parser.rows


def verify_title_and_escalation(
    ocr_text: str,
    *,
    context_title: str = "",
    model: str = "PaddleOCR-VL-1.8",
) -> dict[str, Any]:
    """入库前标题完整性与复杂结构复核：发现漏字（如「一志愿」→「志愿」）或截断时自动升格 GLM-OCR。"""
    reasons: list[str] = []
    head = ocr_text[:320]
    ctx = str(context_title or "")

    # 1. 上下文预期关键业务词缺失检查
    for term in CRITICAL_TITLE_TERMS:
        if term in ctx and term not in head:
            reasons.append(f"missing_title_term:{term}")

    # 2. 即使无上下文，显式检测 PaddleOCR-VL-1.8 实测高频退化模式（「考试志愿」「——志愿」代替「一志愿」）
    if ("一志愿" not in head) and re.search(r"(考试|——|—|\s)志愿拟录取", head):
        reasons.append("suspected_yizhiyuan_drop")

    # 3. 检测 GLM-OCR HTML <table> 截断（未闭合 </table>）
    if "<table" in ocr_text.lower() and "</table>" not in ocr_text.lower():
        reasons.append("truncated_html_table")

    # 4. 检测复杂纵向合并单元格（OTSL <ucel> / <xcel>）
    if model == "PaddleOCR-VL-1.8" and ("<ucel>" in ocr_text or "<xcel>" in ocr_text):
        reasons.append("complex_rowspan_detected")

    needs_escalation = bool(reasons)
    return {
        "ok": not needs_escalation,
        "needs_escalation": needs_escalation,
        "reasons": reasons,
        "escalate_model": "GLM-OCR" if needs_escalation else None,
        "escalate_prompt": "Table Recognition:" if needs_escalation else None,
        "escalate_use_cache": True,
        "escalate_max_new_tokens": 3072 if "truncated_html_table" in reasons else 2560,
    }


def strip_candidate_pii_columns(rows: list[list[str]]) -> list[list[str]]:
    """剥离个人姓名、考生编号、准考证号等 PII 列，确保任何个人级字段绝不入库。"""
    if not rows:
        return []
    header_idx = 0
    for idx, r in enumerate(rows[:3]):
        if len(r) >= 3 and any(any(k in c for k in (*PII_COLUMN_KEYWORDS, "专业", "初试", "复试", "总成绩", "院系")) for c in r):
            header_idx = idx
            break
    header = rows[header_idx]
    pii_cols = {
        i for i, col in enumerate(header)
        if any(k in str(col) for k in PII_COLUMN_KEYWORDS)
    }
    cleaned: list[list[str]] = []
    for r in rows[header_idx:]:
        kept = [
            _EMAIL_RE.sub("[REDACTED]", _PHONE_RE.sub("[REDACTED]", _EXAM_ID_RE.sub("[REDACTED]", str(val))))
            for i, val in enumerate(r)
            if i not in pii_cols
        ]
        if any(kept):
            cleaned.append(kept)
    return cleaned


class OcrJsonlCheckpoint:
    """抗 4h/1h ModelScope 回收的幂等 JSONL 断点账本（键 = source_sha12 + slice_index + model）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._done: dict[tuple[str, int, str], dict[str, Any]] = {}
        if self.path.is_file():
            for ln in self.path.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                rec = json.loads(ln)
                key = (str(rec["source_sha12"]), int(rec["slice_index"]), str(rec["model"]))
                self._done[key] = rec

    def is_done(self, source_sha12: str, slice_index: int, model: str) -> bool:
        return (str(source_sha12), int(slice_index), str(model)) in self._done

    def record(self, source_sha12: str, slice_index: int, model: str, payload: dict[str, Any]) -> None:
        key = (str(source_sha12), int(slice_index), str(model))
        rec = {
            "source_sha12": key[0],
            "slice_index": key[1],
            "model": key[2],
            **payload,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._done[key] = rec

    def __len__(self) -> int:
        return len(self._done)


def sha256_prefix(path: str | Path, n: int = 12) -> str:
    """L12 流式分块哈希，严禁对大文件调用 .read_bytes()。"""
    with Path(path).open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()[:n]
