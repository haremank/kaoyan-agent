# -*- coding: utf-8 -*-
"""KAOYAN-ARCH-OPT-20261228-01 (F-03 hardened): 跨语言轻量 OpenTelemetry Trace 封装。

安全与稳定性不变量：
1. W3C `traceparent` 解析/生成/透传；
2. **`finally` 落盘前强制二次白名单过滤 + 类型校验 + 128 字截断**，杜绝 `ctx['attrs']` 绕过 PII 过滤；
3. 后台写线程捕 `Exception`（`json.dumps(..., default=str)`），**绝不因单条 `TypeError` 永久死亡**；
4. 持久句柄按日期切换 + 7 天日志保留清理 + `atexit` flush，避免打满单机 VPS 磁盘。
"""
from __future__ import annotations

import atexit
import contextvars
import hashlib
import json
import logging
import os
import queue
import re
import secrets
import threading
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

_log = logging.getLogger(__name__)
_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_ALLOWED_ATTR_TYPES: dict[str, tuple[type, ...]] = {
    "service.name": (str,),
    "component": (str,),
    "route": (str,),
    "http.status_code": (int,),
    "gen_ai.system": (str,),
    "gen_ai.request.model": (str,),
    "gen_ai.usage.input_tokens": (int,),
    "gen_ai.usage.output_tokens": (int,),
    "gen_ai.usage.cache_read_tokens": (int,),
    "gen_ai.operation.name": (str,),
    "ky.cache.layer": (str,),
    "ky.cache.hit": (bool,),
    "ky.crag.band": (str,),
    "ky.emb.degraded": (bool,),
    "ky.emb.shed_total": (int,),
    "ky.forecast.status": (str,),
    "ky.numeric.disabled": (bool,),
    "ky.catalog.rev": (str,),
    "ky.rag.rev": (str,),
    "ky.verifier.status": (str,),
    "ky.user.tier": (str,),
    "ky.quota.shed": (bool,),
    "ky.redis.degraded": (bool,),
    "ky.llm.error_type": (str,),
    "ky.citation.count": (int,),
    "ky.span_citation.count": (int,),
    "ky.prompt_sha256_12": (str,),
    "ky.error_type": (str,),
    "ky.duration_ms": (int, float),
    "ky.ttft_ms": (int, float),
    "ky.auth_ms": (int, float),
    "ky.rag_ms": (int, float),
    "ky.fts_ms": (int, float),
    "ky.emb_ms": (int, float),
    "ky.vec_ms": (int, float),
    "ky.verify_ms": (int, float),
}
_CURRENT_TRACEPARENT: contextvars.ContextVar[str] = contextvars.ContextVar("ky_traceparent", default="")


def current_traceparent() -> str:
    return _CURRENT_TRACEPARENT.get()


def set_current_traceparent(tp: str | None) -> contextvars.Token[str]:
    val = (tp or "").strip().lower()
    if val and parse_traceparent(val) is None:
        val = ""
    return _CURRENT_TRACEPARENT.set(val)


def reset_current_traceparent(token: contextvars.Token[str]) -> None:
    try:
        _CURRENT_TRACEPARENT.reset(token)
    except Exception:
        pass
_ALLOWED_ATTR_KEYS = frozenset(_ALLOWED_ATTR_TYPES.keys())

_QUEUE: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=2048)
_WRITER_LOCK = threading.Lock()
_WRITER_STARTED = False
_DROPPED = 0
_WRITE_ERRORS = 0
_IN_MEMORY_SINK: list[dict[str, Any]] | None = None
_MAX_RETENTION_DAYS = 7


def enabled() -> bool:
    if (os.environ.get("OTEL_SDK_DISABLED") or "").strip().lower() in ("1", "true", "yes"):
        return False
    return (os.environ.get("KAUYAN_OTEL_LITE") or "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def set_sink_for_test(sink: list[dict[str, Any]] | None) -> None:
    global _IN_MEMORY_SINK
    _IN_MEMORY_SINK = sink


def dropped_count() -> int:
    return _DROPPED


def write_error_count() -> int:
    return _WRITE_ERRORS


def sanitize_attrs(raw: dict[str, Any] | None) -> dict[str, Any]:
    """严格白名单过滤 + 按键类型约束 + 字符串截断（防 PII 落盘与脏类型）。"""
    out: dict[str, Any] = {}
    for k, v in (raw or {}).items():
        allowed = _ALLOWED_ATTR_TYPES.get(k)
        if not allowed:
            continue
        if isinstance(v, bool):
            if bool in allowed:
                out[k] = v
        elif isinstance(v, allowed):
            out[k] = v[:128] if isinstance(v, str) else v
    return out


def hash_prompt_safe(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()[:12]


def parse_traceparent(header: str | None) -> tuple[str, str, str] | None:
    if not header:
        return None
    m = _TRACEPARENT_RE.match(header.strip().lower())
    if not m:
        return None
    ver, trace_id, span_id, flags = m.groups()
    if ver == "ff" or trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return trace_id, span_id, flags


def new_trace_context(traceparent: str | None = None) -> tuple[str, str, str]:
    parsed = parse_traceparent(traceparent)
    if parsed is not None:
        return parsed[0], parsed[1], parsed[2]
    return secrets.token_hex(16), "", "01"


def format_traceparent(trace_id: str, span_id: str, flags: str = "01") -> str:
    return f"00-{trace_id}-{span_id}-{flags}"


def map_genai_attrs(
    *,
    operation: str,
    model: str | None = None,
    system: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {"gen_ai.operation.name": str(operation)}
    if system:
        raw["gen_ai.system"] = str(system)
    if model:
        raw["gen_ai.request.model"] = str(model)
    if input_tokens is not None:
        raw["gen_ai.usage.input_tokens"] = max(0, int(input_tokens))
    if output_tokens is not None:
        raw["gen_ai.usage.output_tokens"] = max(0, int(output_tokens))
    if cache_read_tokens is not None:
        raw["gen_ai.usage.cache_read_tokens"] = max(0, int(cache_read_tokens))
    if extra:
        raw.update(extra)
    return sanitize_attrs(raw)


def _log_dir() -> Path:
    explicit = os.environ.get("KAUYAN_OTEL_LOG_DIR")
    if explicit:
        return Path(explicit)
    data_dir = os.environ.get("KAOYAN_DATA_DIR") or os.environ.get("KAUYAN_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "logs" / "otel"
    return Path.cwd() / "logs" / "otel"


def _prune_old_logs(log_dir: Path, today_utc: datetime) -> None:
    cutoff = (today_utc - timedelta(days=_MAX_RETENTION_DAYS)).strftime("%Y-%m-%d")
    for p in log_dir.glob("spans-*.jsonl"):
        m = re.match(r"^spans-(\d{4}-\d{2}-\d{2})\.jsonl$", p.name)
        if m and m.group(1) < cutoff:
            try:
                p.unlink()
            except OSError:
                pass


def _serialize_record(item: dict[str, Any]) -> str:
    safe_item = dict(item)
    safe_item["attributes"] = sanitize_attrs(item.get("attributes") if isinstance(item.get("attributes"), dict) else {})
    return json.dumps(safe_item, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"


_FLUSH_DONE = threading.Event()


def _flush_on_exit() -> None:
    _FLUSH_DONE.clear()
    try:
        _QUEUE.put_nowait(None)
        _FLUSH_DONE.wait(timeout=0.5)
    except queue.Full:
        pass


def _otlp_endpoint() -> str:
    return (os.environ.get("KAUYAN_OTLP_ENDPOINT") or "").strip()


def _otlp_attr_value(v: Any) -> dict[str, Any]:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": str(v)[:128]}


def _to_otlp_payload(items: list[dict[str, Any]]) -> bytes:
    spans_by_svc: dict[str, list[dict[str, Any]]] = {}
    for rec in items:
        attrs = sanitize_attrs(rec.get("attributes") if isinstance(rec.get("attributes"), dict) else {})
        svc = str(attrs.get("service.name") or "kaoyan-agent")
        start_ns = int(rec.get("start_time_unix_nano") or time.time_ns())
        dur_ms = float(rec.get("duration_ms") or attrs.get("ky.duration_ms") or 0.0)
        end_ns = start_ns + max(0, int(dur_ms * 1_000_000))
        sp: dict[str, Any] = {
            "traceId": str(rec.get("trace_id") or ""),
            "spanId": str(rec.get("span_id") or ""),
            "name": str(rec.get("name") or "span")[:64],
            "kind": 1,
            "startTimeUnixNano": str(start_ns),
            "endTimeUnixNano": str(end_ns),
            "attributes": [{"key": k, "value": _otlp_attr_value(v)} for k, v in attrs.items()],
        }
        psid = str(rec.get("parent_span_id") or "")
        if psid:
            sp["parentSpanId"] = psid
        if attrs.get("ky.error_type"):
            sp["status"] = {"code": 2, "message": str(attrs["ky.error_type"])[:64]}
        spans_by_svc.setdefault(svc, []).append(sp)
    res_spans = [
        {
            "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": svc}}]},
            "scopeSpans": [{"scope": {"name": "kaoyan.otel_lite"}, "spans": sps}],
        }
        for svc, sps in spans_by_svc.items()
    ]
    return json.dumps({"resourceSpans": res_spans}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


_OTLP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


_OTLP_ERRORS = 0
_LAST_OTLP_ERR_LOG = 0.0


def _send_otlp_batch(items: list[dict[str, Any]]) -> None:
    global _OTLP_ERRORS, _LAST_OTLP_ERR_LOG
    ep = _otlp_endpoint()
    if not ep or not items:
        return
    try:
        req = urllib.request.Request(
            ep,
            data=_to_otlp_payload(items),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _OTLP_OPENER.open(req, timeout=0.5) as resp:
            code = getattr(resp, "status", 200)
            if int(code) >= 300:
                raise RuntimeError(f"OTLP HTTP {code}")
    except Exception as exc:
        _OTLP_ERRORS += 1
        mono = time.monotonic()
        if mono - _LAST_OTLP_ERR_LOG > 30.0:
            _LAST_OTLP_ERR_LOG = mono
            _log.warning("otel_lite OTLP export failed (total=%d): %r", _OTLP_ERRORS, exc)


def _ensure_writer() -> None:
    global _WRITER_STARTED
    if _WRITER_STARTED:
        return
    with _WRITER_LOCK:
        if _WRITER_STARTED:
            return

        def _loop() -> None:
            global _WRITE_ERRORS
            cur_day = ""
            fh = None
            last_err_log = 0.0
            otlp_buf: list[dict[str, Any]] = []
            last_otlp_flush = time.monotonic()
            try:
                while True:
                    try:
                        item = _QUEUE.get(timeout=2.0)
                    except queue.Empty:
                        if otlp_buf:
                            _send_otlp_batch(otlp_buf)
                            otlp_buf.clear()
                            last_otlp_flush = time.monotonic()
                        continue
                    try:
                        if item is None:
                            if fh is not None:
                                fh.flush()
                            if otlp_buf:
                                _send_otlp_batch(otlp_buf)
                                otlp_buf.clear()
                                last_otlp_flush = time.monotonic()
                            _FLUSH_DONE.set()
                            continue
                        if _otlp_endpoint():
                            otlp_buf.append(item)
                            if len(otlp_buf) >= 32 or (time.monotonic() - last_otlp_flush) >= 2.0:
                                _send_otlp_batch(otlp_buf)
                                otlp_buf.clear()
                                last_otlp_flush = time.monotonic()
                        if (os.environ.get("KAUYAN_OTLP_ONLY") or "").strip().lower() not in ("1", "true", "yes", "on"):
                            now = datetime.now(timezone.utc)
                            day = now.strftime("%Y-%m-%d")
                            if day != cur_day or fh is None:
                                if fh is not None:
                                    try:
                                        fh.close()
                                    except OSError:
                                        pass
                                d = _log_dir()
                                d.mkdir(parents=True, exist_ok=True)
                                _prune_old_logs(d, now)
                                fh = (d / f"spans-{day}.jsonl").open("a", encoding="utf-8")
                                cur_day = day
                            fh.write(_serialize_record(item))
                            fh.flush()
                    except Exception as exc:
                        _WRITE_ERRORS += 1
                        mono = time.monotonic()
                        if mono - last_err_log > 30.0:
                            last_err_log = mono
                            _log.warning("otel_lite writer recovered from error: %r", exc)
                    finally:
                        _QUEUE.task_done()
            finally:
                if fh is not None:
                    try:
                        fh.close()
                    except OSError:
                        pass

        th = threading.Thread(target=_loop, name="otel-lite-writer", daemon=True)
        th.start()
        atexit.register(_flush_on_exit)
        _WRITER_STARTED = True


def emit_span(record: dict[str, Any]) -> bool:
    global _DROPPED
    clean_rec = dict(record)
    clean_rec["attributes"] = sanitize_attrs(
        record.get("attributes") if isinstance(record.get("attributes"), dict) else {}
    )
    if _IN_MEMORY_SINK is not None:
        _IN_MEMORY_SINK.append(clean_rec)
        return True
    if not enabled():
        return False
    _ensure_writer()
    try:
        _QUEUE.put_nowait(clean_rec)
        return True
    except queue.Full:
        _DROPPED += 1
        return False


@contextmanager
def span(
    name: str,
    *,
    trace_id: str | None = None,
    parent_span_id: str = "",
    attrs: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    tid = trace_id or secrets.token_hex(16)
    sid = secrets.token_hex(8)
    ctx = {"trace_id": tid, "span_id": sid, "parent_span_id": parent_span_id, "attrs": sanitize_attrs(attrs)}
    t0 = time.monotonic()
    start_ns = time.time_ns()
    err_type = ""
    try:
        yield ctx
    except BaseException as exc:
        err_type = type(exc).__name__
        raise
    finally:
        if enabled() or _IN_MEMORY_SINK is not None:
            dur_ms = round((time.monotonic() - t0) * 1000.0, 2)
            # F-03: yield 后二次白名单过滤，杜绝 ctx['attrs'] 写入 PII 或非允许对象
            out_attrs = sanitize_attrs(ctx.get("attrs") if isinstance(ctx.get("attrs"), dict) else {})
            out_attrs["ky.duration_ms"] = dur_ms
            if err_type:
                out_attrs["ky.error_type"] = err_type
            emit_span({
                "trace_id": tid,
                "span_id": sid,
                "parent_span_id": parent_span_id,
                "name": str(name)[:64],
                "start_time_unix_nano": start_ns,
                "duration_ms": dur_ms,
                "attributes": out_attrs,
            })
