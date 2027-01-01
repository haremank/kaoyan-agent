"""W6 轻量监控爬取引擎（httpx 条件请求 304 + trafilatura 正文抽取 + 独立 crawl.db）。

红线：
- 严格不写 `system.db`，监控目标与变更记录存于独立 `crawl.db`；
- 仅允许 http/https URL，单域名强制礼貌间隔 >= 5s；
- 内容变更自动记录到 `monitor_change`，并可幂等推送到 `runtime.db` 的 `feed_items`。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx

from . import config as app_config
from . import ops_events, schema

_log = logging.getLogger("kaoyan.crawl-monitor")

_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_HREF_FALLBACK_RE = re.compile(r"""<a\b[^>]*href=["']([^"']+)["'][^>]*>(.*?)</a>""", re.I | re.S)
_POS_KW_RE = re.compile(
    r"(?:简章|目录|复试|分数线|调剂|拟录取|大纲|推免|自命题|改考|初试科目|专业课|补录|一志愿|扩招|缩招|招生人数|招生计划|硕博|招生办法)"
)
_NEG_KW_RE = re.compile(
    r"(?:招聘|招标|采购|党建|工会|后勤|讣告|消防|食堂|中标|校友会|运动会|假期通知|值班安排|公务车)"
)
_ATTACHMENT_EXT_RE = re.compile(r"\.(?:pdf|docx?|xlsx?)(?:\?.*)?$", re.I)
_ALLOWED_PARSER_MODES = ("html_links", "rss_xml", "json_path", "anti_bot_vps")
_ANTI_BOT_STATUSES = frozenset({403, 412, 418, 468})
_DOMAIN_LAST_HIT: dict[str, float] = {}
_DOMAIN_LOCK = asyncio.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat(timespec="seconds")


def resolve_crawl_db() -> Path:
    raw = (os.environ.get("KAUYAN_CRAWL_DB") or "").strip()
    if raw:
        return Path(raw)
    return app_config.resolve_runtime_db().parent / "crawl.db"


def _connect_crawl_db(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def init_crawl_db(path: Path | None = None) -> bool:
    p = Path(path) if path is not None else resolve_crawl_db()
    con = _connect_crawl_db(p)
    try:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS monitor_target (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                school TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL UNIQUE,
                domain TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'official',
                parser_mode TEXT NOT NULL DEFAULT 'html_links',
                etag TEXT NOT NULL DEFAULT '',
                last_modified TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL DEFAULT '',
                last_status INTEGER,
                last_checked_at TEXT,
                last_changed_at TEXT,
                check_interval_min INTEGER NOT NULL DEFAULT 360,
                enabled INTEGER NOT NULL DEFAULT 1,
                consecutive_errors INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS monitor_change (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_id INTEGER NOT NULL,
                school TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                excerpt TEXT NOT NULL DEFAULT '',
                matched_links_json TEXT NOT NULL DEFAULT '[]',
                content_hash TEXT NOT NULL,
                prev_hash TEXT NOT NULL DEFAULT '',
                detected_at TEXT NOT NULL,
                pushed_feed INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS crawl_seen_links (
                target_id INTEGER NOT NULL,
                link_url TEXT NOT NULL,
                link_title TEXT NOT NULL DEFAULT '',
                is_attachment INTEGER NOT NULL DEFAULT 0,
                matched_positive INTEGER NOT NULL DEFAULT 0,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (target_id, link_url)
            );
            CREATE INDEX IF NOT EXISTS idx_monitor_change_ts
                ON monitor_change(detected_at DESC, id DESC);
            """
        )
        for alter in (
            "ALTER TABLE monitor_target ADD COLUMN parser_mode TEXT NOT NULL DEFAULT 'html_links'",
            "ALTER TABLE monitor_change ADD COLUMN matched_links_json TEXT NOT NULL DEFAULT '[]'",
        ):
            try:
                con.execute(alter)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
        con.commit()
        return True
    finally:
        con.close()


def _validate_http_url(url: str) -> tuple[str, str]:
    import ipaddress as _ipaddr
    import socket as _socket
    u = (url or "").strip()
    parsed = urlparse(u)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("仅支持有效的 http/https URL")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("仅支持有效的 http/https URL")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ValueError("不允许监控本机或内网地址")
    try:
        ip_obj = _ipaddr.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if not ip_obj.is_global:
            raise ValueError("不允许监控私网、环回或保留地址")
    else:
        try:
            infos = _socket.getaddrinfo(host, None, proto=_socket.IPPROTO_TCP)
        except OSError:
            infos = []
        for info in infos:
            addr = info[4][0]
            try:
                resolved = _ipaddr.ip_address(addr)
            except ValueError:
                continue
            if not resolved.is_global:
                raise ValueError("域名解析指向私网、环回或保留地址")
    return u[:500], parsed.netloc.lower()[:160]


def add_target(
    path: Path,
    *,
    school: str,
    url: str,
    kind: str = "official",
    interval_min: int = 360,
    parser_mode: str = "html_links",
) -> dict:
    init_crawl_db(path)
    clean_url, domain = _validate_http_url(url)
    clean_school = (school or "").strip()[:120]
    clean_kind = (kind or "official").strip()[:40]
    pm = (parser_mode or "html_links").strip().lower()
    if pm not in _ALLOWED_PARSER_MODES:
        pm = "html_links"
    iv = max(15, min(int(interval_min or 360), 10080))
    now = _iso()
    con = _connect_crawl_db(path)
    try:
        con.execute(
            "INSERT INTO monitor_target(school, url, domain, kind, parser_mode, check_interval_min, enabled, created_at)"
            " VALUES(?,?,?,?,?,?,1,?)"
            " ON CONFLICT(url) DO UPDATE SET"
            " school=CASE WHEN excluded.school<>'' THEN excluded.school ELSE monitor_target.school END,"
            " kind=excluded.kind, parser_mode=excluded.parser_mode,"
            " check_interval_min=excluded.check_interval_min, enabled=1",
            (clean_school, clean_url, domain, clean_kind, pm, iv, now),
        )
        con.commit()
        row = con.execute("SELECT * FROM monitor_target WHERE url=?", (clean_url,)).fetchone()
        return dict(row) if row else {"url": clean_url, "school": clean_school}
    finally:
        con.close()


def delete_target(path: Path, target_id: int) -> bool:
    if not Path(path).is_file():
        return False
    con = _connect_crawl_db(path)
    try:
        cur = con.execute("DELETE FROM monitor_target WHERE id=?", (int(target_id),))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def seed_from_catalog(
    crawl_db: Path,
    catalog_db: Path | None = None,
    fts_db: Path | None = None,
    *,
    limit: int = 50,
    runtime_db: Path | None = None,
) -> dict:
    """从官方 FTS 文档表与院校官网字段只读抽取监控 URL（幂等、按校层次/订阅分层设置周期）。"""
    init_crawl_db(crawl_db)
    lim = max(1, min(int(limit), 5000))
    candidates: list[tuple[str, str, str, int]] = []
    seen_urls: set[str] = set()

    priority_schools: set[str] = set()
    if runtime_db and Path(runtime_db).is_file():
        rcon = sqlite3.connect(f"file:{Path(runtime_db).as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            priority_schools = {
                str(r[0]).strip()
                for r in rcon.execute("SELECT DISTINCT school FROM subscriptions WHERE length(school)>0")
            }
        except sqlite3.Error:
            priority_schools = set()
        finally:
            rcon.close()

    tier_schools: set[str] = set()
    if catalog_db and Path(catalog_db).is_file():
        ccon = sqlite3.connect(f"file:{Path(catalog_db).as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            for name, site, is985, is211, isdycl in ccon.execute(
                "SELECT name, COALESCE(official_site, ''), COALESCE(is_985,0), COALESCE(is_211,0), COALESCE(is_dycl,0)"
                " FROM dim_school"
                " ORDER BY is_985 DESC, is_211 DESC, is_dycl DESC, name ASC"
            ):
                sname = str(name or "").strip()
                is_pri = bool(is985 or is211 or isdycl or (sname in priority_schools))
                if is_pri:
                    tier_schools.add(sname)
                u = str(site or "").strip()
                if u.startswith(("http://", "https://")) and u not in seen_urls and len(candidates) < lim:
                    seen_urls.add(u)
                    iv = 180 if is_pri else 720
                    candidates.append((sname, u, "official_site", iv))
        except sqlite3.Error:
            pass
        finally:
            ccon.close()

    if len(candidates) < lim and fts_db and Path(fts_db).is_file():
        tcon = sqlite3.connect(f"file:{Path(fts_db).as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            rem = lim - len(candidates)
            for school, url, doc_type in tcon.execute(
                "SELECT COALESCE(school,''), url, COALESCE(doc_type,'official')"
                " FROM docs WHERE url LIKE 'http%' GROUP BY url LIMIT ?",
                (rem * 2,),
            ):
                u = str(url).strip()
                sname = str(school or "").strip()
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    iv = 180 if (sname in tier_schools or sname in priority_schools) else 720
                    candidates.append((sname, u, str(doc_type or "official"), iv))
                    if len(candidates) >= lim:
                        break
        except sqlite3.Error:
            pass
        finally:
            tcon.close()

    inserted = 0
    con = _connect_crawl_db(crawl_db)
    now = _iso()
    try:
        for school, url, kind, iv in candidates:
            try:
                clean_url, domain = _validate_http_url(url)
            except ValueError:
                continue
            cur = con.execute(
                "INSERT OR IGNORE INTO monitor_target(school, url, domain, kind, check_interval_min, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (school[:120], clean_url, domain, kind[:40], int(iv), now),
            )
            inserted += max(0, int(cur.rowcount or 0))
        con.commit()
    finally:
        con.close()
    return {"ok": True, "candidates": len(candidates), "inserted": inserted}


def extract_clean_text(html_or_text: str) -> str:
    """用 trafilatura 提取正文；无命中时退回纯文本去标签。"""
    raw = html_or_text or ""
    if not raw.strip():
        return ""
    try:
        import trafilatura  # type: ignore[import-not-found]
        extracted = trafilatura.extract(raw, output_format="txt", include_comments=False)
        if extracted and extracted.strip():
            return _WS_RE.sub(" ", extracted).strip()
    except Exception:
        pass
    stripped = _TAG_STRIP_RE.sub(" ", raw)
    return _WS_RE.sub(" ", stripped).strip()


def _normalize_link_url(href: str, base_url: str) -> str:
    raw = (href or "").strip()
    if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:")):
        return ""
    joined = urljoin(base_url, raw)
    p = urlparse(joined)
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        return ""
    kept_q = [
        (k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
        if not k.lower().startswith(("utm_", "spm", "from"))
    ]
    cleaned = p._replace(scheme=p.scheme.lower(), netloc=p.netloc.lower(),
                         query=urlencode(kept_q), fragment="")
    return urlunparse(cleaned)[:500]


def extract_link_items(
    raw_body: str,
    base_url: str,
    parser_mode: str = "html_links",
) -> list[dict]:
    """按解析器模式抽取去重后的规范链接列表 [(url, title, is_attachment)]。"""
    body = raw_body or ""
    if not body.strip():
        return []
    pm = (parser_mode or "html_links").strip().lower()
    out: list[dict] = []
    seen: set[str] = set()

    def _add(href: str, title: str):
        nu = _normalize_link_url(href, base_url)
        if not nu or nu in seen or nu == _normalize_link_url(base_url, base_url):
            return
        seen.add(nu)
        clean_title = _WS_RE.sub(" ", _TAG_STRIP_RE.sub(" ", title or "")).strip()[:180]
        is_att = bool(_ATTACHMENT_EXT_RE.search(nu))
        out.append({"url": nu, "title": clean_title, "is_attachment": is_att})

    if pm == "rss_xml":
        try:
            root = ET.fromstring(body)
            for item in root.findall(".//item") + root.findall(".//{http://www.w3.org/2005/Atom}entry"):
                title_el = item.find("title")
                if title_el is None:
                    title_el = item.find("{http://www.w3.org/2005/Atom}title")
                link_el = item.find("link")
                if link_el is None:
                    link_el = item.find("{http://www.w3.org/2005/Atom}link")
                href = ""
                if link_el is not None:
                    href = link_el.attrib.get("href") or (link_el.text or "")
                _add(href, title_el.text if title_el is not None and title_el.text else "")
            if out:
                return out[:300]
        except Exception:
            pass
    elif pm == "json_path":
        try:
            data = json.loads(body)
            queue: list = [data]
            while queue:
                cur = queue.pop(0)
                if isinstance(cur, dict):
                    href = cur.get("url") or cur.get("href") or cur.get("link")
                    if isinstance(href, str) and href.strip():
                        _add(href, str(cur.get("title") or cur.get("name") or ""))
                    for v in cur.values():
                        if isinstance(v, (dict, list)):
                            queue.append(v)
                elif isinstance(cur, list):
                    queue.extend(cur[:200])
            if out:
                return out[:300]
        except Exception:
            pass

    parsed_any = False
    try:
        from lxml import html as lxml_html  # type: ignore[import-not-found]
        doc = lxml_html.fromstring(body)
        for a in doc.xpath("//a[@href]"):
            parsed_any = True
            href = a.get("href") or ""
            txt = " ".join(a.itertext()) or a.get("title") or ""
            _add(href, txt)
    except Exception:
        parsed_any = False
    if not parsed_any:
        for m in _HREF_FALLBACK_RE.finditer(body):
            _add(m.group(1), m.group(2))
    return out[:400]


def _classify_link_relevance(title: str, link_url: str, is_attachment: bool) -> bool:
    """两级关键词路由：负向噪声词排除 + 正向研招关键词或直接附件白名单。"""
    text = f"{title} {link_url}"
    if _NEG_KW_RE.search(text):
        return False
    if _POS_KW_RE.search(title):
        return True
    if is_attachment and (_POS_KW_RE.search(link_url) or len(title.strip()) >= 4):
        return True
    return False


def _push_change_to_feed(
    runtime_db: Path,
    *,
    target_id: int,
    school: str,
    url: str,
    title: str = "",
    excerpt: str,
    content_hash: str,
) -> bool:
    try:
        con = sqlite3.connect(str(runtime_db), timeout=5)
        try:
            schema.migrate_runtime_db(con, runtime_db)
            ftitle = (title or f"{school or '研招官网'} 公告正文更新")[:300]
            fbody = f"{excerpt[:220]} ({url})"[:300]
            rel = f"mon:{target_id}:{content_hash[:12]}"
            cur = con.execute(
                "INSERT OR IGNORE INTO feed_items"
                "(kind, school, major_code, year, topic, title, body, release_name, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                ("release_update", school[:100], "", 0, "监控公告", ftitle, fbody, rel, _iso()),
            )
            con.commit()
            return bool(cur.rowcount)
        finally:
            con.close()
    except sqlite3.Error as exc:
        _log.warning("push_change_to_feed skipped: %r", exc)
        return False


async def _respect_domain_gap(domain: str, min_gap_s: float) -> None:
    """按域名计算下一允许时间槽，在锁外 sleep，避免不同域名互相串行阻塞。"""
    if min_gap_s <= 0 or not domain:
        return
    now = time.monotonic()
    prev = _DOMAIN_LAST_HIT.get(domain, 0.0)
    next_slot = max(now, prev + min_gap_s)
    _DOMAIN_LAST_HIT[domain] = next_slot
    if len(_DOMAIN_LAST_HIT) > 512:
        cutoff = now - max(60.0, min_gap_s * 10)
        for k in [dk for dk, ts in _DOMAIN_LAST_HIT.items() if ts < cutoff][:256]:
            _DOMAIN_LAST_HIT.pop(k, None)
    wait_s = next_slot - now
    if wait_s > 0:
        await asyncio.sleep(min(wait_s, min_gap_s * 4))


def _backoff_interval(errs: int, cur_iv: int) -> int:
    iv = max(15, min(int(cur_iv or 360), 10080))
    if errs >= 6:
        return max(iv, 10080)
    if errs >= 4:
        return max(iv, 1440)
    if errs >= 2:
        return max(iv, 720)
    return iv


def _record_probe_error(
    con: sqlite3.Connection, target: dict, err_msg: str, *, status: int | None = None, now_iso: str
) -> dict:
    tid = int(target["id"])
    url = str(target["url"])
    school = str(target.get("school") or "")
    errs = int(target.get("consecutive_errors") or 0) + 1
    new_iv = _backoff_interval(errs, int(target.get("check_interval_min") or 360))
    con.execute(
        "UPDATE monitor_target SET last_checked_at=?, last_status=?,"
        " consecutive_errors=?, last_error=?, check_interval_min=? WHERE id=?",
        (now_iso, status, errs, err_msg[:200], new_iv, tid),
    )
    con.commit()
    if errs >= 3:
        ops_events.record_event(
            None, "crawl_monitor", "http_error", route=url[:200],
            status_code=status, error_class=err_msg[:80],
            payload={"school": school, "errors": errs},
        )
    return {"id": tid, "url": url, "status": status, "changed": False, "error": err_msg[:200]}


def _apply_fetched_response(
    con: sqlite3.Connection,
    target: dict,
    *,
    status: int,
    body_text: str,
    etag: str = "",
    last_modified: str = "",
    runtime_db: Path | None = None,
    push_feed: bool = True,
) -> dict:
    """统一消费单页响应（httpx 与 crawl-rs 共用同一 Link-Set Diff / Bootstrap / 关键词路由契约）。"""
    tid = int(target["id"])
    url = str(target["url"])
    domain = str(target.get("domain") or "")
    school = str(target.get("school") or "")
    now_iso = _iso()

    if status == 304:
        rec_iv = (
            360
            if (int(target.get("consecutive_errors") or 0) >= 2 and int(target.get("check_interval_min") or 360) >= 720)
            else int(target.get("check_interval_min") or 360)
        )
        con.execute(
            "UPDATE monitor_target SET last_status=304, last_checked_at=?,"
            " consecutive_errors=0, last_error='', check_interval_min=? WHERE id=?",
            (now_iso, rec_iv, tid),
        )
        con.commit()
        return {"id": tid, "url": url, "status": 304, "changed": False}

    if status >= 400:
        return _record_probe_error(con, target, f"HTTP_{status}", status=status, now_iso=now_iso)

    parser_mode = str(target.get("parser_mode") or "html_links")
    links = extract_link_items(body_text, url, parser_mode=parser_mode)
    new_etag = (etag or target.get("etag") or "")[:200]
    new_lm = (last_modified or target.get("last_modified") or "")[:120]
    prev_hash = str(target.get("content_hash") or "")

    # Link-Set Diff 主链路（存在有效链接时优先按链接集合对比，避免导航/计数器误报）
    if links:
        seen_urls = {
            str(r[0]) for r in con.execute(
                "SELECT link_url FROM crawl_seen_links WHERE target_id=?", (tid,)
            ).fetchall()
        }
        is_bootstrap = len(seen_urls) == 0 and not prev_hash
        link_sig = "|".join(sorted(it["url"] for it in links))
        new_hash = hashlib.sha256(link_sig.encode("utf-8")).hexdigest()
        new_items = [it for it in links if it["url"] not in seen_urls]

        if new_items:
            con.executemany(
                "INSERT OR IGNORE INTO crawl_seen_links"
                "(target_id, link_url, link_title, is_attachment, matched_positive, first_seen_at)"
                " VALUES(?,?,?,?,?,?)",
                [
                    (
                        tid,
                        it["url"],
                        it["title"],
                        1 if it["is_attachment"] else 0,
                        1 if _classify_link_relevance(it["title"], it["url"], it["is_attachment"]) else 0,
                        now_iso,
                    )
                    for it in new_items
                ],
            )

        if is_bootstrap:
            con.execute(
                "UPDATE monitor_target SET etag=?, last_modified=?, content_hash=?,"
                " last_status=?, last_checked_at=?, consecutive_errors=0, last_error='' WHERE id=?",
                (new_etag, new_lm, new_hash, status, now_iso, tid),
            )
            con.commit()
            return {
                "id": tid,
                "url": url,
                "status": status,
                "changed": False,
                "initial": True,
                "bootstrap_links": len(links),
                "pushed_feed": False,
            }

        matched = [
            it for it in new_items
            if _classify_link_relevance(it["title"], it["url"], it["is_attachment"])
        ]
        pushed = False
        changed = bool(matched)
        if matched:
            head = matched[0]
            ctitle = (
                f"{school or domain} 新公告：{head['title'] or '附件/公告更新'}"
            )[:200]
            excerpt = " | ".join(
                f"{m['title'] or '附件'} ({m['url']})" for m in matched[:3]
            )[:280]
            change_hash = hashlib.sha256(
                "|".join(m["url"] for m in matched).encode("utf-8")
            ).hexdigest()
            if push_feed and runtime_db is not None:
                pushed = _push_change_to_feed(
                    runtime_db, target_id=tid, school=school,
                    url=head["url"] or url, title=ctitle,
                    excerpt=excerpt, content_hash=change_hash,
                )
            con.execute(
                "INSERT INTO monitor_change(target_id, school, url, title, excerpt,"
                " matched_links_json, content_hash, prev_hash, detected_at, pushed_feed)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    tid, school[:120], head["url"] or url, ctitle, excerpt,
                    json.dumps(matched[:10], ensure_ascii=False),
                    change_hash, prev_hash, now_iso, 1 if pushed else 0,
                ),
            )
        con.execute(
            "UPDATE monitor_target SET etag=?, last_modified=?, content_hash=?,"
            " last_status=?, last_checked_at=?, last_changed_at=COALESCE(?, last_changed_at),"
            " consecutive_errors=0, last_error='' WHERE id=?",
            (new_etag, new_lm, new_hash, status, now_iso,
             now_iso if changed else None, tid),
        )
        con.commit()
        return {
            "id": tid,
            "url": url,
            "status": status,
            "changed": changed,
            "initial": False,
            "new_links": len(new_items),
            "matched_links": len(matched),
            "pushed_feed": pushed,
        }

    # 无链接单页详情兜底：继续走 trafilatura 正文哈希 diff（带研招关键词闸门防噪声刷屏）
    text = extract_clean_text(body_text)
    new_hash = hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""
    changed = bool(new_hash and new_hash != prev_hash)
    pushed = False
    if changed:
        excerpt = text[:260]
        has_substantive_kw = bool(_POS_KW_RE.search(text[:2500])) and not bool(_NEG_KW_RE.search(excerpt))
        if prev_hash and push_feed and has_substantive_kw and runtime_db is not None:
            pushed = _push_change_to_feed(
                runtime_db, target_id=tid, school=school, url=url,
                title=f"{school or '研招官网'} 公告正文更新",
                excerpt=excerpt, content_hash=new_hash,
            )
        con.execute(
            "INSERT INTO monitor_change(target_id, school, url, title, excerpt,"
            " content_hash, prev_hash, detected_at, pushed_feed)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (tid, school[:120], url, f"{school or domain} 正文变更", excerpt,
             new_hash, prev_hash, now_iso, 1 if pushed else 0),
        )
    con.execute(
        "UPDATE monitor_target SET etag=?, last_modified=?, content_hash=?,"
        " last_status=?, last_checked_at=?, last_changed_at=COALESCE(?, last_changed_at),"
        " consecutive_errors=0, last_error='' WHERE id=?",
        (new_etag, new_lm, new_hash or prev_hash, status, now_iso,
         now_iso if changed else None, tid),
    )
    con.commit()
    return {"id": tid, "url": url, "status": status, "changed": changed,
            "initial": bool(changed and not prev_hash), "pushed_feed": pushed}


async def _fetch_target_http(
    target: dict,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    min_domain_gap_s: float,
) -> dict:
    url = str(target["url"])
    domain = str(target.get("domain") or "")
    async with sem:
        await _respect_domain_gap(domain, min_domain_gap_s)
        headers: dict[str, str] = {"User-Agent": "KaoyanAgentMonitor/1.0 (+polite-conditional-fetch)"}
        if target.get("etag"):
            headers["If-None-Match"] = str(target["etag"])
        if target.get("last_modified"):
            headers["If-Modified-Since"] = str(target["last_modified"])
        try:
            resp = await client.get(url, headers=headers)
            return {
                "target": target,
                "status": int(resp.status_code),
                "body": resp.text if int(resp.status_code) < 400 and int(resp.status_code) != 304 else "",
                "etag": resp.headers.get("etag") or "",
                "last_modified": resp.headers.get("last-modified") or "",
                "error": None,
            }
        except httpx.HTTPError as exc:
            return {"target": target, "error": f"{type(exc).__name__}"}


async def run_due_probes_async(
    crawl_db: Path,
    *,
    limit: int = 5,
    target_id: int | None = None,
    runtime_db: Path | None = None,
    push_feed: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
    min_domain_gap_s: float = 5.0,
    concurrency: int = 5,
) -> dict:
    init_crawl_db(crawl_db)
    con = _connect_crawl_db(crawl_db)
    now = _now()
    try:
        cap = max(1, min(int(limit), 200))
        if target_id is not None:
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM monitor_target WHERE id=?", (int(target_id),)).fetchall()]
        else:
            candidates = [dict(r) for r in con.execute(
                "SELECT * FROM monitor_target WHERE enabled=1 AND parser_mode != 'anti_bot_vps'"
                " ORDER BY COALESCE(last_checked_at, '') ASC, check_interval_min ASC, id ASC LIMIT ?",
                (cap * 3,),
            ).fetchall()]
            rows = []
            for r in candidates:
                lc = r.get("last_checked_at")
                if not lc:
                    rows.append(r)
                else:
                    try:
                        due = datetime.fromisoformat(str(lc)) + timedelta(
                            minutes=int(r.get("check_interval_min") or 360))
                        if due <= now:
                            rows.append(r)
                    except ValueError:
                        rows.append(r)
                if len(rows) >= cap:
                    break

        if not rows:
            return {"ok": True, "probed": 0, "changed": 0, "results": []}
    finally:
        con.close()

    client_kw: dict = {"timeout": 10.0, "follow_redirects": False}
    if transport is not None:
        client_kw["transport"] = transport
    sem = asyncio.Semaphore(max(1, min(int(concurrency), 12)))
    async with httpx.AsyncClient(**client_kw) as client:
        fetched_all = await asyncio.gather(
            *[_fetch_target_http(r, client, sem, min_domain_gap_s) for r in rows]
        )

    def _apply_batch() -> list[dict]:
        wcon = _connect_crawl_db(crawl_db)
        try:
            out_rows = []
            for fetched in fetched_all:
                tgt = fetched["target"]
                if fetched.get("error"):
                    out_rows.append(_record_probe_error(wcon, tgt, fetched["error"], now_iso=_iso()))
                else:
                    out_rows.append(_apply_fetched_response(
                        wcon,
                        tgt,
                        status=int(fetched["status"]),
                        body_text=str(fetched.get("body") or ""),
                        etag=str(fetched.get("etag") or ""),
                        last_modified=str(fetched.get("last_modified") or ""),
                        runtime_db=runtime_db,
                        push_feed=push_feed,
                    ))
            return out_rows
        finally:
            wcon.close()

    results = await asyncio.to_thread(_apply_batch)
    return {
        "ok": True,
        "probed": len(results),
        "changed": sum(1 for x in results if x.get("changed")),
        "results": results,
    }


def _resolve_crawl_rs_bin() -> Path | None:
    env_p = (os.environ.get("KAUYAN_CRAWL_RS_BIN") or "").strip()
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    default = Path.home() / ".cc-switch" / "projects" / "crawl-proto" / "crawl-rs" / "target" / "release" / (
        "crawl-rs.exe" if os.name == "nt" else "crawl-rs"
    )
    return default if default.is_file() else None


def _resolve_fleet_config() -> Path | None:
    p = Path.home() / ".cc-switch" / "skills" / "crawl-pipeline" / "references" / "vps-fleet.json"
    return p if p.is_file() else None


def export_crawl_rs_tasks(
    crawl_db: Path,
    out_jsonl: Path,
    *,
    limit: int = 2000,
    only_due: bool = True,
    include_anti_bot: bool = False,
) -> dict:
    """将 crawl.db 目标导出为 crawl-rs SingleTaskInput / Strategy M 标准 JSONL。"""
    init_crawl_db(crawl_db)
    con = _connect_crawl_db(crawl_db)
    now = _now()
    tasks: list[dict] = []
    where_clause = "enabled=1" if include_anti_bot else "enabled=1 AND parser_mode != 'anti_bot_vps'"
    try:
        rows = con.execute(
            f"SELECT * FROM monitor_target WHERE {where_clause}"
            " ORDER BY COALESCE(last_checked_at, '') ASC, check_interval_min ASC, id ASC LIMIT ?",
            (max(1, min(int(limit), 10000)) * 2,),
        ).fetchall()
        for r in rows:
            rd = dict(r)
            if only_due and rd.get("last_checked_at"):
                try:
                    due = datetime.fromisoformat(str(rd["last_checked_at"])) + timedelta(
                        minutes=int(rd.get("check_interval_min") or 360)
                    )
                    if due > now:
                        continue
                except ValueError:
                    pass
            dom = str(rd.get("domain") or urlparse(str(rd["url"])).netloc).lower()
            if not dom:
                continue
            pm = str(rd.get("parser_mode") or "html_links")
            tasks.append({
                "task_id": f"mon:{rd['id']}",
                "url": str(rd["url"]),
                "domain": dom,
                "parser_profile": "html_links" if pm == "anti_bot_vps" else pm,
                "school": str(rd.get("school") or ""),
            })
            if len(tasks) >= limit:
                break
    finally:
        con.close()

    out_jsonl = Path(out_jsonl)
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    out_jsonl.write_text(
        "\n".join(json.dumps(t, ensure_ascii=False) for t in tasks) + ("\n" if tasks else ""),
        encoding="utf-8",
    )
    return {"ok": True, "count": len(tasks), "tasks_path": str(out_jsonl)}


def _decode_warc_body(seg_path: Path, offset: int, length: int) -> tuple[int, str]:
    """解压单个 WARC-Zstd frame，拆出 HTTP status 与解码后的 HTML/文本正文。"""
    import zstandard as zstd  # type: ignore[import-not-found]
    with open(seg_path, "rb") as fh:
        fh.seek(int(offset))
        comp = fh.read(int(length))
    frame = zstd.ZstdDecompressor().decompress(comp)
    sep = b"\r\n\r\n" if b"\r\n\r\n" in frame else b"\n\n"
    if sep not in frame:
        return 200, frame.decode("utf-8", errors="replace")
    _, http_blob = frame.split(sep, 1)
    h_sep = b"\r\n\r\n" if b"\r\n\r\n" in http_blob else (b"\n\n" if b"\n\n" in http_blob else None)
    status = 200
    body_bytes = http_blob
    if h_sep is not None:
        hdr_bytes, body_bytes = http_blob.split(h_sep, 1)
        first_line = hdr_bytes.split(b"\n", 1)[0].decode("ascii", errors="ignore")
        parts = first_line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            status = int(parts[1])
    try:
        text = body_bytes.decode("utf-8")
    except UnicodeDecodeError:
        text = body_bytes.decode("gb18030", errors="replace")
    return status, text


def run_crawl_rs_single_cycle(
    crawl_db: Path,
    *,
    runtime_db: Path | None = None,
    limit: int = 200,
    work_dir: Path | None = None,
    allow_private: bool = False,
    push_feed: bool = True,
    only_due: bool = True,
    timeout_s: int = 180,
) -> dict:
    """调用本地 Rust crawl-rs.exe (Strategy S) 并发抓取到期目标并回灌 Link-Set Diff 到 crawl.db。"""
    bin_path = _resolve_crawl_rs_bin()
    if bin_path is None:
        return {"ok": False, "error": "crawl_rs_binary_not_found", "probed": 0, "changed": 0}

    run_root = Path(work_dir) if work_dir else (Path(crawl_db).parent / "crawl_rs_runs" / f"r_{int(time.time())}")
    run_root.mkdir(parents=True, exist_ok=True)
    tasks_path = run_root / "tasks.jsonl"
    exp = export_crawl_rs_tasks(crawl_db, tasks_path, limit=limit, only_due=only_due)
    if exp["count"] == 0:
        return {"ok": True, "engine": "crawl_rs", "probed": 0, "changed": 0, "results": []}

    cfg_path = run_root / "config.yaml"
    state_db = run_root / "state.sqlite"
    raw_dir = run_root / "raw"
    cfg_path.write_text(
        "fetch:\n  concurrency: 64\n  timeout_s: 18\n"
        "raw:\n  fsync_interval_s: 1.0\n  max_queue: 2048\n"
        "state:\n  batch_size: 100\n  flush_interval_s: 0.2\n"
        "parser:\n  profile: html_links\n"
        "default_domain:\n  rate: 1\n  concurrency: 1\n",
        encoding="utf-8",
    )
    cmd = [
        str(bin_path), "single",
        "--config", str(cfg_path),
        "--tasks", str(tasks_path),
        "--db", str(state_db),
        "--raw-dir", str(raw_dir),
    ]
    if allow_private:
        cmd.append("--allow-private")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        return {
            "ok": False, "engine": "crawl_rs", "error": f"rc={proc.returncode}",
            "stderr": (proc.stderr or "")[:240], "probed": 0, "changed": 0,
        }

    # 按 URL 反查 target 记录并用统一 _apply_fetched_response 做 Link-Set Diff 与静默 Bootstrap
    con = _connect_crawl_db(crawl_db)
    results: list[dict] = []
    try:
        targets_by_url = {
            str(r["url"]): dict(r)
            for r in con.execute("SELECT * FROM monitor_target WHERE enabled=1").fetchall()
        }
        ev_files = sorted(raw_dir.glob("*.evidence.jsonl"))
        seen_urls_done: set[str] = set()
        for ef in ev_files:
            for line in ef.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not line.strip():
                    continue
                ev = json.loads(line)
                u = str(ev.get("url") or "")
                tgt = targets_by_url.get(u)
                if not tgt:
                    continue
                seen_urls_done.add(u)
                seg_p = Path(str(ev.get("segment_uri") or ""))
                if not seg_p.is_absolute():
                    seg_p = Path.cwd() / seg_p
                try:
                    st, body_txt = _decode_warc_body(seg_p, int(ev["offset"]), int(ev["length"]))
                    results.append(_apply_fetched_response(
                        con, tgt, status=st, body_text=body_txt,
                        runtime_db=runtime_db, push_feed=push_feed,
                    ))
                except Exception as exc:
                    results.append(_record_probe_error(con, tgt, f"warc_decode:{type(exc).__name__}", now_iso=_iso()))
        # 记录 crawl-rs state.sqlite 中失败任务
        if state_db.is_file():
            scon = sqlite3.connect(f"file:{state_db.as_posix()}?mode=ro", uri=True)
            try:
                for u, err in scon.execute("SELECT url, COALESCE(error,'fetch_failed') FROM tasks WHERE state='failed'"):
                    tgt = targets_by_url.get(str(u))
                    if tgt and str(u) not in seen_urls_done:
                        results.append(_record_probe_error(con, tgt, str(err)[:160], now_iso=_iso()))
            finally:
                scon.close()
    finally:
        con.close()

    if work_dir is None:
        shutil.rmtree(run_root, ignore_errors=True)
    return {
        "ok": True,
        "engine": "crawl_rs",
        "probed": len(results),
        "changed": sum(1 for x in results if x.get("changed")),
        "results": results,
    }


def build_fleet_dispatch_plan(crawl_db: Path, *, out_dir: Path | None = None, limit: int = 5000) -> dict:
    """导出任务并调用 crawl-rs ctl plan 生成 5-VPS 集群反429固定绑定编排清单（只生成清单，不触发SSH写入）。"""
    plan_root = Path(out_dir) if out_dir else (Path(crawl_db).parent / "crawl_rs_fleet")
    plan_root.mkdir(parents=True, exist_ok=True)
    tasks_path = plan_root / "fleet_tasks.jsonl"
    planned_path = plan_root / "fleet_planned.jsonl"
    exp = export_crawl_rs_tasks(crawl_db, tasks_path, limit=limit, only_due=False, include_anti_bot=True)
    bin_path = _resolve_crawl_rs_bin()
    fleet_path = _resolve_fleet_config()
    ctl_info: dict = {}
    by_region: dict[str, int] = {}
    used_ctl = False
    if exp["count"] > 0 and bin_path and fleet_path:
        proc = subprocess.run(
            [str(bin_path), "ctl", "plan", "--fleet", str(fleet_path),
             "--tasks", str(tasks_path), "--out", str(planned_path)],
            capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace",
        )
        if proc.returncode == 0:
            used_ctl = True
            try:
                ctl_info = json.loads((proc.stdout or "").strip() or "{}")
            except ValueError:
                ctl_info = {}
            if isinstance(ctl_info.get("region_counts"), dict):
                by_region = {str(k): int(v) for k, v in ctl_info["region_counts"].items()}
    return {
        "ok": True,
        "total_tasks": exp["count"],
        "crawl_rs_ready": bool(bin_path),
        "fleet_config_ready": bool(fleet_path),
        "used_ctl_plan": used_ctl,
        "mode": ctl_info.get("mode") or ("fleet_mesh" if exp["count"] >= 200 else "single_local"),
        "reason": ctl_info.get("reason") or "",
        "by_region": by_region,
        "anti_rotation_gates": ctl_info.get("anti_rotation_gates") or [],
        "tasks_path": str(tasks_path),
        "planned_path": str(planned_path) if planned_path.is_file() else None,
        # 运维复制执行的提示命令；crawlctl.ps1 位置随机器而异，只从 env 取
        # （KAUYAN_CRAWLCTL_PS1），未配置时不给一条必然失效的命令。
        "preflight_cmd": _preflight_cmd(tasks_path),
    }


def _ps_quote(val: str) -> str:
    return "'" + str(val).replace("'", "''") + "'"


def _preflight_cmd(tasks_path: Path) -> str | None:
    script = (os.environ.get("KAUYAN_CRAWLCTL_PS1") or "").strip()
    if not script:
        return None
    return (f"pwsh -NoProfile -File {_ps_quote(script)} dispatch -Tasks {_ps_quote(str(tasks_path))}"
            " -Cap domestic_http -ProbeDomains")


def seasonal_interval_min(kind: str, now: datetime | None = None) -> int:
    """按考研年度节奏动态返回推荐监控间隔（分钟）：
    - 2–4 月（分数线/复试/拟录高峰）：score_line/retest_rule/admitted_list 120m，其余 720m；
    - 9–11 月（招简/目录/学费发布季）：admission_guide/tuition_cost/official_site 720m，其余 1440m；
    - 其余淡季：official_site 1440m，低频栏目 2880m。
    """
    m = (now or _now()).month
    k = (kind or "official_site").strip().lower()
    if m in (2, 3, 4):
        if k in ("score_line", "retest_rule", "admitted_list", "adjust"):
            return 120
        return 720
    if m in (9, 10, 11):
        if k in ("admission_guide", "tuition_cost", "official_site"):
            return 720
        return 1440
    return 1440 if k in ("official_site", "general") else 2880


def apply_seasonal_intervals(
    crawl_db: Path,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict:
    """按当前考研月份批量将启用目标的 check_interval_min 调整至季节推荐值。"""
    init_crawl_db(crawl_db)
    con = _connect_crawl_db(crawl_db)
    ref = now or _now()
    updated = 0
    by_kind: dict[str, int] = {}
    try:
        rows = con.execute(
            "SELECT id, kind, check_interval_min FROM monitor_target WHERE enabled=1"
        ).fetchall()
        for r in rows:
            tid, kind, cur_iv = int(r["id"]), str(r["kind"] or "official_site"), int(r["check_interval_min"] or 360)
            target_iv = seasonal_interval_min(kind, ref)
            if cur_iv != target_iv:
                if not dry_run:
                    con.execute("UPDATE monitor_target SET check_interval_min=? WHERE id=?", (target_iv, tid))
                updated += 1
                by_kind[kind] = by_kind.get(kind, 0) + 1
        if not dry_run:
            con.commit()
    finally:
        con.close()
    return {"ok": True, "dry_run": bool(dry_run), "month": ref.month, "updated": updated, "by_kind": by_kind}


def get_fleet_telemetry(crawl_db: Path) -> dict:
    """只读汇总 5-VPS 舰队节点规格与 crawl.db 当前按 region 固定绑定的任务与异常分布。"""
    fleet_path = _resolve_fleet_config()
    nodes: list[dict] = []
    min_tasks = 200
    if fleet_path and fleet_path.is_file():
        try:
            cfg = json.loads(fleet_path.read_text(encoding="utf-8"))
            min_tasks = int(cfg.get("min_tasks_for_fleet") or 200)
            for n in cfg.get("nodes") or []:
                nodes.append({
                    "id": n.get("id"),
                    "region": n.get("region"),
                    "capabilities": n.get("capabilities") or [],
                    "cpu": n.get("cpu"),
                    "mem_mb": n.get("mem_mb"),
                    "disk_avail_gb": n.get("disk_avail_gb"),
                    "weight": n.get("weight"),
                    "monthly_traffic_cap_gb": n.get("monthly_traffic_cap_gb"),
                })
        except (OSError, ValueError):
            pass

    pinned: dict[str, int] = {}
    failing_by_region: dict[str, int] = {}
    anti_bot_total = 0
    enabled_total = 0
    if Path(crawl_db).is_file():
        con = sqlite3.connect(f"file:{Path(crawl_db).as_posix()}?mode=ro", uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        try:
            for r in con.execute(
                "SELECT domain, parser_mode, consecutive_errors FROM monitor_target WHERE enabled=1"
            ).fetchall():
                enabled_total += 1
                reg = pin_domestic_region(str(r["domain"] or ""))
                pinned[reg] = pinned.get(reg, 0) + 1
                if str(r["parser_mode"] or "") == "anti_bot_vps":
                    anti_bot_total += 1
                if int(r["consecutive_errors"] or 0) > 0:
                    failing_by_region[reg] = failing_by_region.get(reg, 0) + 1
        except sqlite3.Error:
            pass
        finally:
            con.close()

    return {
        "ok": True,
        "fleet_config_found": bool(fleet_path),
        "min_tasks_for_fleet": min_tasks,
        "enabled_total": enabled_total,
        "anti_bot_total": anti_bot_total,
        "pinned_by_region": pinned,
        "failing_by_region": failing_by_region,
        "nodes": nodes,
    }


def pin_domestic_region(domain: str) -> str:
    """与 crawl-rs fleet.rs 对等的稳定哈希选区（domestic_http 池 bj:oc = 4:1，绝不路由至 IPv6-only sh）。"""
    d = (domain or "").strip().lower()
    digest = hashlib.sha256(d.encode("utf-8")).digest()
    slot = int.from_bytes(digest[:4], "big") % 5
    return "oc" if slot == 4 else "bj"


def dispatch_to_fleet_controller(
    crawl_db: Path,
    *,
    controller_url: str | None = None,
    bearer_token: str | None = None,
    limit: int = 2000,
    only_due: bool = True,
    include_anti_bot: bool = True,
    dry_run: bool = False,
    timeout_s: float = 15.0,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    """将 crawl.db 到期/反爬目标通过原生 HTTP `POST /v1/tasks` 幂等派发至 5-VPS Rust Controller。

    遵守 `$crawl-pipeline` 反 429 轮换硬闸：按 domain 固定哈希至 `domestic_http`（bj/oc），
    单批上限 50,000 条；`dry_run=True` 时仅生成预览载荷不发起网络请求。
    """
    init_crawl_db(crawl_db)
    con = _connect_crawl_db(crawl_db)
    now = _now()
    cap = max(1, min(int(limit), 50000))
    where = "enabled=1" if include_anti_bot else "enabled=1 AND parser_mode != 'anti_bot_vps'"
    tasks: list[dict] = []
    by_region: dict[str, int] = {}
    try:
        rows = con.execute(
            f"SELECT * FROM monitor_target WHERE {where}"
            " ORDER BY COALESCE(last_checked_at, '') ASC, check_interval_min ASC, id ASC LIMIT ?",
            (cap * 2,),
        ).fetchall()
        for r in rows:
            rd = dict(r)
            if only_due and rd.get("last_checked_at"):
                try:
                    due = datetime.fromisoformat(str(rd["last_checked_at"])) + timedelta(
                        minutes=int(rd.get("check_interval_min") or 360)
                    )
                    if due > now:
                        continue
                except ValueError:
                    pass
            dom = str(rd.get("domain") or urlparse(str(rd["url"])).netloc).lower()
            if not dom:
                continue
            region = pin_domestic_region(dom)
            pm = str(rd.get("parser_mode") or "html_links")
            tasks.append({
                "task_id": f"mon:{rd['id']}",
                "url": str(rd["url"]),
                "domain": dom,
                "egress_policy": region,
                "parser_profile": "html_links" if pm == "anti_bot_vps" else pm,
            })
            by_region[region] = by_region.get(region, 0) + 1
            if len(tasks) >= cap:
                break
    finally:
        con.close()

    if not tasks:
        return {"ok": True, "dry_run": bool(dry_run), "mode": "fleet_mesh", "submitted": 0, "by_region": {}}

    url = (controller_url or os.environ.get("KAUYAN_CRAWL_CONTROLLER_URL") or "").strip().rstrip("/")
    tok = (bearer_token if bearer_token is not None else (os.environ.get("KAUYAN_CRAWL_CONTROLLER_TOKEN") or "")).strip()
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "mode": "fleet_mesh" if len(tasks) >= 200 else "single_local",
            "submitted": len(tasks),
            "by_region": by_region,
            "sample": tasks[:5],
        }
    if not url:
        return {"ok": False, "error": "controller_url_missing", "submitted": 0, "by_region": by_region}

    headers = {"Content-Type": "application/json"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    client_kw: dict = {"timeout": timeout_s, "trust_env": False}
    if transport is not None:
        client_kw["transport"] = transport
    try:
        with httpx.Client(**client_kw) as cli:
            resp = cli.post(f"{url}/v1/tasks", json={"tasks": tasks}, headers=headers)
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
        return {
            "ok": True,
            "dry_run": False,
            "mode": "fleet_mesh",
            "submitted": len(tasks),
            "by_region": by_region,
            "inserted": int(data.get("inserted", len(tasks))),
            "skipped": int(data.get("skipped", 0)),
        }
    except Exception as exc:
        return {
            "ok": False,
            "dry_run": False,
            "error": f"{type(exc).__name__}: {str(exc)[:160]}",
            "submitted": 0,
            "by_region": by_region,
        }


def active_pipeline_workers() -> list[dict]:
    """只读探测本机 kaoyan-data 采集/清洗进程（基于 psutil）。"""
    workers: list[dict] = []
    try:
        import psutil  # type: ignore[import-not-found]
    except ImportError:
        return workers
    for proc in psutil.process_iter(["pid", "name", "cmdline", "memory_info"]):
        try:
            cmd = " ".join(proc.info.get("cmdline") or [])
            low = cmd.lower()
            if "kaoyan-data" in low or "pipeline-scripts" in low or "kaoyan-collect" in low:
                rss_mb = round((proc.info["memory_info"].rss / 1048576), 1) if proc.info.get("memory_info") else None
                workers.append({
                    "pid": proc.info["pid"],
                    "name": proc.info.get("name"),
                    "rss_mb": rss_mb,
                    "cmd": cmd[:180],
                })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return workers[:12]


def build_monitor_overview(crawl_db: Path) -> dict:
    """只读返回 crawl.db 目标、304 统计、近期正文变更与本机活跃采集进程。"""
    if not Path(crawl_db).is_file():
        return {
            "available": True,
            "crawl_db": str(crawl_db),
            "stats": {"targets_total": 0, "enabled": 0, "status_304": 0, "errors": 0, "changes_24h": 0},
            "targets": [],
            "changes": [],
            "workers": active_pipeline_workers(),
        }
    con = sqlite3.connect(f"file:{Path(crawl_db).as_posix()}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        since_24h = _iso(_now() - timedelta(hours=24))
        targets_total = int(con.execute("SELECT COUNT(*) FROM monitor_target").fetchone()[0])
        enabled = int(con.execute("SELECT COUNT(*) FROM monitor_target WHERE enabled=1").fetchone()[0])
        status_304 = int(con.execute("SELECT COUNT(*) FROM monitor_target WHERE last_status=304").fetchone()[0])
        errors = int(con.execute("SELECT COUNT(*) FROM monitor_target WHERE consecutive_errors > 0").fetchone()[0])
        changes_24h = int(con.execute(
            "SELECT COUNT(*) FROM monitor_change WHERE detected_at >= ?", (since_24h,)
        ).fetchone()[0])
        anti_bot_vps = int(con.execute(
            "SELECT COUNT(*) FROM monitor_target WHERE enabled=1 AND parser_mode='anti_bot_vps'"
        ).fetchone()[0])
        dead_archived = int(con.execute(
            "SELECT COUNT(*) FROM monitor_target WHERE enabled=0 AND kind='dead_archived'"
        ).fetchone()[0])
        targets = [
            dict(r) for r in con.execute(
                "SELECT id, school, url, domain, kind, parser_mode, last_status, last_checked_at,"
                " last_changed_at, check_interval_min, enabled, consecutive_errors, last_error"
                " FROM monitor_target ORDER BY COALESCE(last_changed_at, last_checked_at, created_at) DESC, id DESC LIMIT 100"
            )
        ]
        changes = [
            dict(r) for r in con.execute(
                "SELECT id, target_id, school, url, title, excerpt, content_hash,"
                " detected_at, pushed_feed FROM monitor_change ORDER BY id DESC LIMIT 30"
            )
        ]
        return {
            "available": True,
            "crawl_db": str(crawl_db),
            "stats": {
                "targets_total": targets_total,
                "enabled": enabled,
                "status_304": status_304,
                "errors": errors,
                "anti_bot_vps": anti_bot_vps,
                "dead_archived": dead_archived,
                "changes_24h": changes_24h,
            },
            "targets": targets,
            "changes": changes,
            "workers": active_pipeline_workers(),
        }
    except sqlite3.Error as exc:
        return {
            "available": False,
            "crawl_db": str(crawl_db),
            "error": type(exc).__name__,
            "stats": {
                "targets_total": 0, "enabled": 0, "status_304": 0, "errors": 0,
                "anti_bot_vps": 0, "dead_archived": 0, "changes_24h": 0,
            },
            "targets": [],
            "changes": [],
            "workers": active_pipeline_workers(),
        }
    finally:
        con.close()


def _is_anti_bot_target(row: dict) -> bool:
    st = row.get("last_status")
    if st is not None and int(st) in _ANTI_BOT_STATUSES:
        return True
    err = str(row.get("last_error") or "")
    return any(f"HTTP_{code}" in err for code in _ANTI_BOT_STATUSES)


def heal_failing_targets(
    crawl_db: Path,
    catalog_db: Path | None = None,
    fts_db: Path | None = None,
    *,
    dry_run: bool = False,
) -> dict:
    """对连续异常的监控目标执行分级自愈：
    - 403/412/418/468 反爬站：标记 parser_mode='anti_bot_vps'（退出本机直连、保留 5-VPS 集群任务）；
    - >=5 次失败或 404：优先尝试 catalog_db/fts_db 备用官网 URL 替换并清零异常；
    - >=12 次失联且无可用备选：软归档 enabled=0, kind='dead_archived'；
    - 其余异常：按连续失败次数指数退避 check_interval_min（720/1440/10080 分钟）。
    """
    init_crawl_db(crawl_db)
    alt_urls: dict[str, list[str]] = {}
    if catalog_db and Path(catalog_db).is_file():
        ccon = sqlite3.connect(f"file:{Path(catalog_db).as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            for sname, site in ccon.execute(
                "SELECT name, COALESCE(official_site, '') FROM dim_school"
                " WHERE official_site LIKE 'http%'"
            ):
                k = str(sname or "").strip()
                u = str(site or "").strip()
                if k and u:
                    alt_urls.setdefault(k, [])
                    if u not in alt_urls[k]:
                        alt_urls[k].append(u)
        except sqlite3.Error:
            pass
        finally:
            ccon.close()

    if fts_db and Path(fts_db).is_file():
        tcon = sqlite3.connect(f"file:{Path(fts_db).as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            for sname, url in tcon.execute(
                "SELECT COALESCE(school,''), url FROM docs"
                " WHERE url LIKE 'http%' AND length(school) > 0 GROUP BY school, url"
            ):
                k = str(sname or "").strip()
                u = str(url or "").strip()
                if k and u and u not in alt_urls.get(k, ()):
                    lst = alt_urls.setdefault(k, [])
                    if len(lst) < 5:
                        lst.append(u)
        except sqlite3.Error:
            pass
        finally:
            tcon.close()

    con = _connect_crawl_db(crawl_db)
    counts = {
        "scanned": 0,
        "tagged_anti_bot": 0,
        "replaced_url": 0,
        "backed_off": 0,
        "archived_dead": 0,
        "unchanged": 0,
    }
    samples: list[dict] = []
    try:
        existing_urls = {str(r[0]) for r in con.execute("SELECT url FROM monitor_target").fetchall()}
        failing = [
            dict(r) for r in con.execute(
                "SELECT * FROM monitor_target WHERE enabled=1"
                " AND (consecutive_errors > 0 OR COALESCE(last_status, 200) >= 400)"
                " ORDER BY consecutive_errors DESC, id ASC"
            ).fetchall()
        ]
        counts["scanned"] = len(failing)

        for row in failing:
            tid = int(row["id"])
            school = str(row.get("school") or "").strip()
            cur_url = str(row.get("url") or "").strip()
            errs = int(row.get("consecutive_errors") or 0)
            cur_iv = int(row.get("check_interval_min") or 360)
            cur_pm = str(row.get("parser_mode") or "html_links")
            last_st = row.get("last_status")

            if _is_anti_bot_target(row):
                new_iv = max(cur_iv, 1440)
                if cur_pm != "anti_bot_vps" or new_iv > cur_iv:
                    if not dry_run:
                        con.execute(
                            "UPDATE monitor_target SET parser_mode='anti_bot_vps',"
                            " check_interval_min=? WHERE id=?",
                            (new_iv, tid),
                        )
                    counts["tagged_anti_bot"] += 1
                    if len(samples) < 20:
                        samples.append({"id": tid, "school": school, "action": "anti_bot_vps", "url": cur_url})
                else:
                    counts["unchanged"] += 1
                continue

            should_try_replace = errs >= 5 or (last_st is not None and int(last_st) == 404)
            replacement: str | None = None
            if should_try_replace and school:
                for cand in alt_urls.get(school, ()):
                    if cand != cur_url and cand not in existing_urls:
                        try:
                            clean_u, _ = _validate_http_url(cand)
                        except ValueError:
                            continue
                        replacement = clean_u
                        existing_urls.add(clean_u)
                        break

            if replacement:
                dom = urlparse(replacement).netloc.lower()[:160]
                if not dry_run:
                    con.execute(
                        "UPDATE monitor_target SET url=?, domain=?, etag='', last_modified='',"
                        " content_hash='', last_status=NULL, consecutive_errors=0, last_error='',"
                        " check_interval_min=720 WHERE id=?",
                        (replacement, dom, tid),
                    )
                counts["replaced_url"] += 1
                if len(samples) < 20:
                    samples.append({"id": tid, "school": school, "action": "replaced_url", "from": cur_url, "to": replacement})
                continue

            if errs >= 12:
                if not dry_run:
                    con.execute(
                        "UPDATE monitor_target SET enabled=0, kind='dead_archived' WHERE id=?",
                        (tid,),
                    )
                counts["archived_dead"] += 1
                if len(samples) < 20:
                    samples.append({"id": tid, "school": school, "action": "archived_dead", "url": cur_url})
                continue

            new_iv = _backoff_interval(max(errs, 2), cur_iv)
            if new_iv > cur_iv:
                if not dry_run:
                    con.execute(
                        "UPDATE monitor_target SET check_interval_min=? WHERE id=?",
                        (new_iv, tid),
                    )
                counts["backed_off"] += 1
                if len(samples) < 20:
                    samples.append({"id": tid, "school": school, "action": f"backoff_{new_iv}m", "url": cur_url})
            else:
                counts["unchanged"] += 1

        if not dry_run:
            con.commit()
    finally:
        con.close()

    return {"ok": True, "dry_run": bool(dry_run), **counts, "samples": samples}
