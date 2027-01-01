# -*- coding: utf-8 -*-
"""R45 分级限流：分钟滑动窗口 + 每日持久计数。

边界（与部署一致）：
- 单 worker：分钟窗口在进程内，重启即清零；每日计数落 `usage_daily`，重启不丢。
  多 worker 需把窗口换到 Redis（当前部署固定 `--workers 1`）。
- 分桶键是 `owner`：登录 `u:<name>`、游客 `d:<device>`、无身份 `ip:<addr>`。
  `ip:` 兜底走 ip 档（默认 5/min）；另有跨身份 IP 桶（默认 30/min），
  防止轮换 `d:` 绕过单身份限额。
- 限额优先级：用户覆盖 > 等级默认；0 表示不限。
- 全局桶对所有身份生效；管理员等级默认不限，但仍受全局桶/IP 桶约束。
"""
from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

from . import auth
from .config import (  # OPT-20261123-01A + PLAN-KAOYAN-OPT-20261126-01
    DEFAULT_DB as _DEFAULT_DB,
    db_path,
    ephemeral_db_path,
    resolve_ephemeral_db,
    resolve_runtime_db,
)

log = logging.getLogger(__name__)

TIERS = ("guest", "user", "vip", "admin", "ip")
TIER_LABEL = {"guest": "游客", "user": "普通用户",
              "vip": "VIP", "admin": "管理员", "ip": "IP"}
# R64b（P3）：guest 分钟桶 5→12（自用/小规模实测 5/min 让 eval14 每案退避 20s+，
# day=30 防爬保留）；ip 档同步（匿名直连同待遇）。
DEFAULT_TIERS = {"guest": (3, 10), "user": (20, 50),
                 "vip": (60, 2000), "admin": (0, 0), "ip": (12, 30)}
DEFAULT_GLOBAL = (300, 30000)
DEFAULT_IP_MINUTE = 30          # 同一 IP 的跨身份分钟桶（防轮换 d: 绕过）
DEFAULT_IP_DAY = 300            # FOCUS-RECOVERY：同一 IP 跨身份日桶（防低频轮换长期爬）
DEFAULT_IP_SOFT_DAY = 180       # 达到软阈值后要求重新 ALTCHA（游客会话 iat 超 1h）
DEFAULT_GUEST_GLOBAL_ASK = 500
DEFAULT_GUEST_GLOBAL_TOKENS = 1_000_000
GUEST_REVERIFY_AFTER_S = 3600
_WINDOW_S = 60.0
_LOCK = threading.RLock()
_WINDOWS: dict[str, deque[float]] = {}
_IP_WINDOWS: dict[str, deque[float]] = {}
_IP_DAY: dict[str, dict[str, int]] = {}   # day -> {ip_key: count}，跨身份日桶
_CONFIG_CACHE: dict[str, tuple[float, dict]] = {}
_CONFIG_TTL = 5.0
_GLOBAL = "__global__"

# CEP-20261121-01：多 worker 窗口外置——共享库（生产/默认路径）把分钟桶与 IP 日桶
# 落 rate_events 表（真滑动窗口：时间戳行）；临时库/测试保持进程内 deque，旧语义
# 逐字不变。KAUYAN_WINDOWS_MEM=1 为回滚开关（强制进程内）。
_WINDOWS_DB_READY: set[str] = set()


class _DbWindow:
    """跨进程滑动窗口适配器：对齐 deque 的 len/[0]/append/popleft 接口，
    让 check_and_consume 的既有判定逻辑零改动跑在 rate_events 上。"""

    __slots__ = ("con", "key", "now")

    def __init__(self, con, key, now):
        self.con = con
        self.key = key
        self.now = now

    def __len__(self):
        try:
            row = self.con.execute(
                "select count(*) from rate_events where key = ? and ts > ?",
                (self.key, self.now - _WINDOW_S)).fetchone()
            return int(row[0])
        except sqlite3.Error:
            return 0                      # 锁竞争/超时：fail-open 放行

    def __getitem__(self, i):
        try:
            row = self.con.execute(
                "select min(ts) from rate_events where key = ? and ts > ?",
                (self.key, self.now - _WINDOW_S)).fetchone()
            return float(row[0]) if row and row[0] is not None else 0.0
        except sqlite3.Error:
            return 0.0

    def popleft(self):
        try:
            self.con.execute(
                "delete from rate_events where id = ("
                "  select id from rate_events where key = ? and ts > ?"
                "  order by ts limit 1)", (self.key, self.now - _WINDOW_S))
        except sqlite3.Error:
            pass

    def append(self, ts):
        try:
            cur = self.con.execute(
                "insert into rate_events(key, ts) values(?,?)",
                (self.key, ts))
            return int(cur.lastrowid) if cur.lastrowid else None
        except sqlite3.Error:
            return None


class _DbDayCounter:
    """跨进程 IP 日桶适配器：get=计数、set/incr=记一行。"""

    __slots__ = ("con", "day")

    def __init__(self, con, day):
        self.con = con
        self.day = day

    def _k(self, ip_key):
        return f"day:{self.day}|{ip_key}"

    def get(self, ip_key, default=0):
        try:
            row = self.con.execute(
                "select count(*) from rate_events where key = ?",
                (self._k(ip_key),)).fetchone()
            return int(row[0])
        except sqlite3.Error:
            return int(default)

    def incr(self, ip_key) -> int | None:
        try:
            cur = self.con.execute(
                "insert into rate_events(key, ts) values(?,?)",
                (self._k(ip_key), time.time()))
            return int(cur.lastrowid) if cur.lastrowid else None
        except sqlite3.Error:
            return None

    def __setitem__(self, ip_key, _value):
        self.incr(ip_key)


def _begin_immediate(con: sqlite3.Connection | None) -> bool:
    """开启 SQLite BEGIN IMMEDIATE 写事务；只读或异常时返回 False（fail-open）。"""
    if con is None:
        return False
    try:
        if con.in_transaction:
            con.rollback()
        con.execute("BEGIN IMMEDIATE")
        return True
    except sqlite3.Error:
        return False


def _delete_rate_events(econ: sqlite3.Connection | None, ids: list[int]) -> None:
    """两阶段限流补偿：runtime.db 日上限拒绝时回滚已写入 ephemeral.db 的 rate_events 行。"""
    if econ is None or not ids:
        return
    try:
        if _begin_immediate(econ):
            ph = ",".join("?" for _ in ids)
            econ.execute(f"delete from rate_events where id in ({ph})", ids)
            econ.commit()
    except sqlite3.Error:
        try:
            econ.rollback()
        except sqlite3.Error:
            pass


def _ensure_windows_table(con) -> bool:
    try:
        con.execute("create table if not exists rate_events("
                    " id integer primary key autoincrement,"
                    " key text not null, ts real not null)")
        con.execute("create index if not exists idx_rate_events_key_ts"
                    " on rate_events(key, ts)")
        # CEP-20261121-02：纯 ts 谓词（prune）的独立索引——(key,ts) 复合帮不了
        con.execute("create index if not exists idx_rate_events_ts"
                    " on rate_events(ts)")
        con.commit()
        return True
    except sqlite3.Error:
        return False


_PRUNE_STATE = {"n": 0, "last": 0.0}


def _db_prune(con, now, day):
    """过期行清理：5s 降频（判定均带 ts 窗口谓词，计数不受影响）；
    每 50 次顺带做日桶行数上限（防伪造 IP 无界增长）。全部 fail-open。"""
    st = _PRUNE_STATE
    if now - st["last"] < 5.0:
        return
    st["last"] = now
    st["n"] += 1
    try:
        con.execute("delete from rate_events where ts <= ?"
                    " and key not like 'day:%'", (now - _WINDOW_S,))
        con.execute("delete from rate_events where key like 'day:%'"
                    " and key not like ?", (f"day:{day}|%",))
        if st["n"] % 50 == 0:
            con.execute(
                "delete from rate_events where key like 'day:%' and id not in"
                " (select id from rate_events where key like 'day:%'"
                "  order by id desc limit 20000)")
    except sqlite3.Error:
        pass                          # fail-open：清理失败不影响判定
_ROOT = Path(__file__).resolve().parents[2]
_TZ = timezone(timedelta(hours=8))       # 与 admin 统计一致：按 UTC+8 切日


@dataclass
class Decision:
    allowed: bool
    scope: str = ""
    tier: str = "guest"
    limit: int = 0
    remaining: int = 0
    reset_s: int = 0
    day_limit: int = 0
    day_remaining: int = 0
    day_reset_s: int = 0
    global_limit: int = 0
    global_remaining: int = 0
    global_reset_s: int = 0
    ip_limit: int = 0
    ip_remaining: int = 0
    ip_reset_s: int = 0
    guest_ask_limit: int = 0
    guest_ask_remaining: int = 0
    guest_token_limit: int = 0
    guest_token_used: int = 0
    guest_token_remaining: int = 0
    retry_after: int = 0
    reason: str = ""
    enabled: bool = True


def day_key() -> str:
    return datetime.now(_TZ).strftime("%Y-%m-%d")


def _day_reset_s() -> int:
    now = datetime.now(_TZ)
    end = datetime.combine(now.date() + timedelta(days=1), dtime.min,
                           tzinfo=_TZ)
    return max(1, int((end - now).total_seconds()))


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=10)
    con.execute("PRAGMA busy_timeout=5000")
    # 每日计数丢最后一次事务可接受；避免每次 commit 都 fsync 拖慢 /api/ask。
    try:
        con.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        pass
    return con


_CONN: sqlite3.Connection | None = None
_CONN_PATH: str | None = None
_EPH_CONN: sqlite3.Connection | None = None
_EPH_CONN_PATH: str | None = None


def _shared_conn(path: Path) -> sqlite3.Connection | None:
    """进程内复用一个连接：每次 open/close 会在 close 时触发 WAL checkpoint，
    实测单次 ~8ms；复用后 commit 仅 ~0.02ms。所有调用都在 _LOCK 内。"""
    global _CONN, _CONN_PATH
    if not path.is_file():
        return None
    key = str(path)
    if _CONN is not None and _CONN_PATH == key:
        return _CONN
    if _CONN is not None:
        try:
            _CONN.close()
        except sqlite3.Error:
            pass
    _CONN = sqlite3.connect(key, timeout=10, check_same_thread=False)
    _CONN.execute("PRAGMA busy_timeout=5000")
    try:
        _CONN.execute("PRAGMA synchronous=NORMAL")
        _CONN.execute("PRAGMA wal_autocheckpoint=2000")
    except sqlite3.Error:
        pass
    _CONN_PATH = key
    return _CONN


def _shared_eph_conn(path: Path) -> sqlite3.Connection | None:
    global _EPH_CONN, _EPH_CONN_PATH
    if not path.is_file():
        return None
    key = str(path)
    if _EPH_CONN is not None and _EPH_CONN_PATH == key:
        return _EPH_CONN
    if _EPH_CONN is not None:
        try:
            _EPH_CONN.close()
        except sqlite3.Error:
            pass
    _EPH_CONN = sqlite3.connect(key, timeout=10, check_same_thread=False)
    _EPH_CONN.execute("PRAGMA busy_timeout=5000")
    try:
        _EPH_CONN.execute("PRAGMA synchronous=NORMAL")
        _EPH_CONN.execute("PRAGMA wal_autocheckpoint=2000")
    except sqlite3.Error:
        pass
    _EPH_CONN_PATH = key
    return _EPH_CONN


def _use_shared(path: Path) -> bool:
    """只对长期数据库复用连接；测试/临时库用完即关，避免 Windows 下句柄
    阻止 pytest 清理 tmp 目录。"""
    s = str(path)
    if ".pytest_tmp" in s or "pytest-of-" in s:
        return False
    if s == str(_DEFAULT_DB):
        return True
    for key in ("KAUYAN_DB", "KAUYAN_RUNTIME_DB", "KAUYAN_EPHEMERAL_DB"):
        env = (os.environ.get(key) or "").strip()
        if env and s == str(Path(env)):
            return True
    return False


def _resolve_pair(path: str | Path | None,
                  ephemeral_path: str | Path | None = None) -> tuple[Path, Path]:
    if path is None:
        rt = resolve_runtime_db()
        ep = Path(ephemeral_path) if ephemeral_path is not None else resolve_ephemeral_db()
        return rt, ep
    p = Path(path)
    if ephemeral_path is not None:
        return p, Path(ephemeral_path)
    # 若调用方传了 DEFAULT_DB 或 KAUYAN_RUNTIME_DB，自动把 rate_events 路由到 ephemeral_db_path()
    rt = resolve_runtime_db()
    if p == _DEFAULT_DB or p == rt:
        return rt, ephemeral_db_path()
    return p, p


def _prune(q: deque[float], now: float) -> None:
    cutoff = now - _WINDOW_S
    n = 0
    while q and q[0] <= cutoff and n < 1000:   # CEP-20261121-02：迭代上限保险
        q.popleft()                            # （防适配器吞错时活锁）
        n += 1


def _reset_s(q: deque[float], now: float) -> int:
    if not q:
        return 60
    return max(1, math.ceil(q[0] + _WINDOW_S - now))


def _trim_windows(store: dict[str, deque[float]], keep: set[str],
                  limit: int = 5000) -> None:
    """容量护栏：轮换身份/伪造 IP 不能让窗口字典无限增长。

    只淘汰最久未活动的键，且当前请求涉及的键永不淘汰（避免删掉刚 append 的桶）。
    """
    if len(store) <= limit:
        return
    victims = sorted(
        (k for k in store if k not in keep),
        key=lambda k: store[k][-1] if store[k] else 0.0)
    for k in victims[:max(0, len(store) - limit) + 500]:
        store.pop(k, None)


def _config(con: sqlite3.Connection | None, path: Path | None = None,
            use_cache: bool = True) -> dict:
    key = str(path) if path is not None else ""
    if use_cache and key:
        hit = _CONFIG_CACHE.get(key)
        if hit and time.monotonic() - hit[0] < _CONFIG_TTL:
            return hit[1]
    tiers = dict(DEFAULT_TIERS)
    settings: dict[str, str] = {}
    if con is not None:
        try:
            for r in con.execute(
                    "select tier, ask_per_min, ask_per_day from tier_limits"):
                if r[0] in tiers:
                    tiers[r[0]] = (int(r[1]), int(r[2]))
        except sqlite3.OperationalError:
            pass
        try:
            settings = {r[0]: r[1] for r in con.execute(
                "select key, value from app_settings")}
        except sqlite3.OperationalError:
            pass

    def _int(key: str, default: int) -> int:
        try:
            return int(settings.get(key, default))
        except (TypeError, ValueError):
            return default

    enabled = _int("rate_limits_enabled", 1) != 0
    if (os.environ.get("KAUYAN_TIER_LIMITS", "1") or "1").strip().lower() \
            in ("0", "false", "off", "no"):
        enabled = False
    cfg = {"tiers": tiers,
           "global": (_int("global_ask_per_min", DEFAULT_GLOBAL[0]),
                      _int("global_ask_per_day", DEFAULT_GLOBAL[1])),
           "ip_minute": max(0, _int("ip_ask_per_min", DEFAULT_IP_MINUTE)),
           "ip_day": max(0, _int("ip_ask_per_day", DEFAULT_IP_DAY)),
           "ip_soft_day": max(0, _int("ip_ask_soft_day", DEFAULT_IP_SOFT_DAY)),
           "guest_global_ask": max(0, _int("guest_global_ask_per_day",
                                           DEFAULT_GUEST_GLOBAL_ASK)),
           "guest_global_tokens": max(0, _int("guest_global_tokens_per_day",
                                              DEFAULT_GUEST_GLOBAL_TOKENS)),
           "enabled": enabled}
    if key:
        _CONFIG_CACHE[key] = (time.monotonic(), cfg)
    return cfg


def _role_override(con: sqlite3.Connection | None, owner: str):
    """一次查询取角色 + 单用户覆盖；游客/IP 直接返回对应档。"""
    if (owner or "").startswith("ip:"):
        return "ip", None
    if con is None or not (owner or "").startswith("u:"):
        return "guest", None
    name = (owner[2:] or "").lower()
    try:
        row = con.execute(
            "select u.role, l.ask_per_min, l.ask_per_day from users u"
            " left join user_limits l on l.username = u.username_key"
            " where u.username_key = ?", (name,)).fetchone()
    except sqlite3.OperationalError:
        try:
            row = con.execute("select role from users where username_key = ?",
                              (name,)).fetchone()
            if not row:
                return "user", None
            role = row[0] if row[0] in TIERS else "user"
            return role, None
        except sqlite3.OperationalError:
            return "user", None
    if not row:
        return "user", None
    role = row[0] if row[0] in TIERS else "user"
    over = (row[1], row[2]) if (row[1] is not None or row[2] is not None) else None
    return role, over


def _day_asks(con: sqlite3.Connection | None, owner: str, day: str) -> int:
    if con is None:
        return 0
    try:
        row = con.execute(
            "select asks from usage_daily where owner = ? and day = ?",
            (owner, day)).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.OperationalError:
        return 0


def _global_day(con: sqlite3.Connection | None, day: str) -> int:
    if con is None:
        return 0
    try:
        return int(con.execute(
            "select coalesce(sum(asks), 0) from usage_daily where day = ?",
            (day,)).fetchone()[0] or 0)
    except sqlite3.OperationalError:
        return 0


def _guest_global_day(con: sqlite3.Connection | None, day: str) -> int:
    """Guest-only daily ask sum (logged-in users have a separate tier budget)."""
    if con is None:
        return 0
    try:
        return int(con.execute(
            "select coalesce(sum(asks), 0) from usage_daily"
            " where day = ? and owner not like 'u:%'", (day,)).fetchone()[0] or 0)
    except sqlite3.OperationalError:
        return 0


def _guest_day_tokens(con: sqlite3.Connection | None, day: str) -> int:
    if con is None:
        return 0
    try:
        return int(con.execute(
            "select coalesce(sum(prompt_tokens + completion_tokens), 0)"
            " from usage_daily where day = ? and owner not like 'u:%'",
            (day,)).fetchone()[0] or 0)
    except sqlite3.OperationalError:
        return 0


def _limits_for(tiers: dict, tier: str, over) -> tuple[int, int]:
    mn, dy = tiers.get(tier, DEFAULT_TIERS["user"])
    if over is not None:
        if over[0] is not None:
            mn = int(over[0])
        if over[1] is not None:
            dy = int(over[1])
    return max(0, int(mn)), max(0, int(dy))


def check_and_consume(owner: str, path: str | Path | None = None,
                      ip: str | None = None,
                      ephemeral_path: str | Path | None = None,
                      guest_iat: float | None = None) -> Decision:
    """检查并消耗一次提问额度；不抛异常（DB 故障时 fail-open）。

    R55：除 owner 分钟桶外，再对**同一 IP** 加一个跨身份分钟桶（默认 30/min）。
    这样轮换 `d:` 不能绕过游客 5/min；`ip:` 兜底身份本身走 ip 档（5/min）。
    """
    owner = (owner or "").strip()[:300]
    p, ep = _resolve_pair(path, ephemeral_path)
    _LOCK.acquire()
    shared = _use_shared(p)
    eph_shared = _use_shared(ep)
    same_db = (p == ep)
    con = None
    econ = None
    try:
        if p.is_file():
            try:
                con = _shared_conn(p) if shared else _connect(p)
            except sqlite3.Error:
                con = None
        if same_db:
            econ = con
        else:
            try:
                ep.parent.mkdir(parents=True, exist_ok=True)
                if not ep.is_file():
                    tmp_e = _connect(ep)
                    _ensure_windows_table(tmp_e)
                    tmp_e.close()
                econ = _shared_eph_conn(ep) if eph_shared else _connect(ep)
            except (sqlite3.Error, OSError):
                econ = None
        cfg = _config(con, p)
        tier, over = _role_override(con, owner)
        mn, dy = _limits_for(cfg["tiers"], tier, over)
        gmn, gdy = cfg["global"]
        ip_min = int(cfg.get("ip_minute") or 0)
        ip_day = int(cfg.get("ip_day") or 0)
        ip_soft = int(cfg.get("ip_soft_day") or 0)
        guest_ask_cap = int(cfg.get("guest_global_ask") or 0)
        guest_token_cap = int(cfg.get("guest_global_tokens") or 0)
        enabled = bool(cfg["enabled"])
        d = Decision(allowed=True, tier=tier, limit=mn, day_limit=dy,
                     global_limit=gmn, enabled=enabled,
                     guest_ask_limit=guest_ask_cap,
                     guest_token_limit=guest_token_cap)
        if not enabled:
            return d

        # CEP-20261121-01：窗口外置为**显式 opt-in**（KAUYAN_WINDOWS_DB=1，生产
        # unit 注入）——本地/受保护测试打真库 data/system.db 且无此 env，保持
        # 旧进程内语义逐字不变；KAUYAN_WINDOWS_MEM=1 仍为运行期回滚开关。
        dbwin = False
        if (shared or not same_db) and econ is not None \
                and os.environ.get("KAUYAN_WINDOWS_DB", "") == "1" \
                and os.environ.get("KAUYAN_WINDOWS_MEM", "") != "1":
            if str(ep) not in _WINDOWS_DB_READY:
                if _ensure_windows_table(econ):
                    _WINDOWS_DB_READY.add(str(ep))
            dbwin = str(ep) in _WINDOWS_DB_READY
        now = time.time() if dbwin else time.monotonic()
        day = day_key()
        guest = not owner.startswith("u:")
        d.day_reset_s = _day_reset_s()

        def _read_daily() -> tuple[int, int, int, int]:
            a = _day_asks(con, owner, day)
            g = _global_day(con, day)
            gt = _guest_global_day(con, day) if guest else 0
            gtk = _guest_day_tokens(con, day) if guest else 0
            return a, g, gt, gtk

        with _LOCK:
            ip_key = f"{p}|ip:{ip}" if ip and (ip_min > 0 or ip_day > 0) else None
            # ip_key 供「分钟桶 + 日桶」共用；只要任一 IP 桶启用就必须保留。
            asks, gtoday, guest_today, guest_tokens = _read_daily()

            def _sync_daily_meta():
                d.guest_ask_remaining = (max(0, guest_ask_cap - guest_today)
                                         if guest_ask_cap > 0 else -1)
                d.guest_token_used = guest_tokens
                d.guest_token_remaining = (max(0, guest_token_cap - guest_tokens)
                                           if guest_token_cap > 0 else -1)
                d.day_remaining = max(0, dy - asks) if dy > 0 else -1

            _sync_daily_meta()

            if same_db:
                in_tx = _begin_immediate(con)
                if in_tx:
                    asks, gtoday, guest_today, guest_tokens = _read_daily()
                    _sync_daily_meta()
            elif dbwin and econ is not None:
                in_econ_tx = _begin_immediate(econ)
            else:
                in_tx = False
                in_econ_tx = False

            def _abort_tx() -> None:
                if same_db and con is not None:
                    try:
                        con.rollback()
                    except sqlite3.Error:
                        pass
                elif dbwin and econ is not None:
                    try:
                        econ.rollback()
                    except sqlite3.Error:
                        pass

            if dbwin:
                q = _DbWindow(econ, f"w|{p}|{owner}", now)
                gq = _DbWindow(econ, f"w|{p}|{_GLOBAL}", now)
                ipq = (_DbWindow(econ, f"w|{p}|ip:{ip}", now)
                       if ip_key and ip_min > 0 else None)
                _db_prune(econ, now, day)
            else:
                ipq = (_IP_WINDOWS.setdefault(ip_key, deque())
                       if ip_key and ip_min > 0 else None)
                q = _WINDOWS.setdefault(owner, deque())
                gq = _WINDOWS.setdefault(_GLOBAL, deque())
                _prune(q, now)
                _prune(gq, now)

            def _check_minute_buckets() -> Decision | None:
                if owner.startswith("ip:"):
                    # 兜底身份：ip 档的分钟桶就是 q，头信息复用。
                    d.ip_limit = mn
                    d.ip_remaining = max(0, mn - len(q)) if mn > 0 else -1
                    d.ip_reset_s = _reset_s(q, now)
                elif ip_key and ip_min > 0:
                    if ipq is not None:
                        _prune(ipq, now)
                    d.ip_limit = ip_min
                    d.ip_remaining = max(0, ip_min - len(ipq))
                    d.ip_reset_s = _reset_s(ipq, now)
                    if len(ipq) >= ip_min:
                        d.allowed = False
                        d.scope = "ip_minute"
                        d.remaining = max(0, mn - len(q)) if mn > 0 else -1
                        d.reset_s = _reset_s(q, now)
                        d.global_remaining = (max(0, gmn - len(gq))
                                              if gmn > 0 else -1)
                        d.global_reset_s = _reset_s(gq, now)
                        d.retry_after = d.ip_reset_s
                        d.reason = (f"同一 IP 请求过于频繁（{ip_min} 次/分钟），"
                                    f"请 {d.retry_after} 秒后再试")
                        return d
                if gmn > 0 and len(gq) >= gmn:
                    d.allowed = False
                    d.scope = "global_minute"
                    d.remaining = max(0, mn - len(q)) if mn > 0 else -1
                    d.global_remaining = 0
                    d.reset_s = _reset_s(q, now)
                    d.global_reset_s = _reset_s(gq, now)
                    d.retry_after = d.global_reset_s
                    d.reason = "当前提问人数较多，请稍后再试"
                    return d
                if mn > 0 and len(q) >= mn:
                    d.allowed = False
                    d.scope = "minute"
                    d.remaining = 0
                    d.reset_s = _reset_s(q, now)
                    d.global_remaining = (max(0, gmn - len(gq))
                                          if gmn > 0 else -1)
                    d.global_reset_s = _reset_s(gq, now)
                    d.retry_after = d.reset_s
                    d.reason = (f"请求过于频繁（{TIER_LABEL.get(tier, tier)}"
                                f" {mn} 次/分钟），请 {d.retry_after} 秒后再试")
                    return d
                return None

            def _check_daily_buckets() -> Decision | None:
                if gdy > 0 and gtoday >= gdy:
                    d.allowed = False
                    d.scope = "global_day"
                    d.day_remaining = max(0, dy - asks) if dy > 0 else -1
                    d.remaining = max(0, mn - len(q)) if mn > 0 else -1
                    d.day_reset_s = _day_reset_s()
                    d.global_remaining = 0
                    d.retry_after = d.day_reset_s
                    d.reason = "今日服务总量已达上限，请明天再试"
                    return d
                if dy > 0 and asks >= dy:
                    d.allowed = False
                    d.scope = "day"
                    d.remaining = max(0, mn - len(q)) if mn > 0 else -1
                    d.day_remaining = 0
                    d.reset_s = _reset_s(q, now)
                    d.day_reset_s = _day_reset_s()
                    d.retry_after = d.day_reset_s
                    d.reason = (f"今日提问额度已用完（{TIER_LABEL.get(tier, tier)}"
                                f" {dy} 次/天），请明天再试")
                    return d
                if guest and guest_ask_cap > 0 and guest_today >= guest_ask_cap:
                    d.allowed = False
                    d.scope = "guest_global_day"
                    d.guest_ask_remaining = 0
                    d.retry_after = _day_reset_s()
                    d.reason = "今日游客问答总量已达上限，请明天再试或登录账号"
                    return d
                if guest and guest_token_cap > 0 and guest_tokens >= guest_token_cap:
                    d.allowed = False
                    d.scope = "guest_token_day"
                    d.guest_token_remaining = 0
                    d.retry_after = _day_reset_s()
                    d.reason = "今日游客服务预算已用完，请明天再试或登录账号"
                    return d
                return None

            _day_counts = (_DbDayCounter(econ, day) if dbwin
                           else _IP_DAY.setdefault(day_key(), {}))

            def _check_ip_day_buckets() -> Decision | None:
                if (ip_day > 0 and ip_key and not owner.startswith("u:")
                        and _day_counts.get(ip_key, 0) >= ip_day):
                    d.allowed = False
                    d.scope = "ip_day"
                    d.retry_after = _day_reset_s()
                    d.reason = (f"同一网络今日请求已达上限（{ip_day} 次/天），"
                                f"请明天再试或登录账号")
                    return d
                if (ip_soft > 0 and ip_key and not owner.startswith("u:")
                        and _day_counts.get(ip_key, 0) >= min(ip_soft, ip_day or ip_soft)):
                    _soft_lim = min(ip_soft, ip_day or ip_soft)
                    _over_soft = max(0, _day_counts.get(ip_key, 0) - _soft_lim)
                    _base_grace = min(float(GUEST_REVERIFY_AFTER_S), 300.0)
                    _eff_grace = max(
                        min(15.0, float(GUEST_REVERIFY_AFTER_S)),
                        _base_grace / (1 + _over_soft // 5),
                    )
                    fresh = (owner.startswith("g:") and guest_iat is not None
                             and time.time() - float(guest_iat) <= _eff_grace)
                    if not fresh:
                        d.allowed = False
                        d.scope = "ip_soft"
                        d.retry_after = 0
                        d.reason = ("同一网络今日请求较多，请重新完成人机验证后继续，"
                                    "或登录账号")
                        return d
                return None

            rej = _check_minute_buckets()
            if rej is not None:
                _abort_tx()
                return rej

            eph_ids: list[int] = []
            if same_db:
                rej = _check_daily_buckets() or _check_ip_day_buckets()
                if rej is not None:
                    _abort_tx()
                    return rej
                if ip_key and not owner.startswith("u:"):
                    if dbwin:
                        _day_counts.incr(ip_key)
                    else:
                        _day_counts[ip_key] = _day_counts.get(ip_key, 0) + 1
                        if len(_IP_DAY) > 2:
                            for old in list(_IP_DAY):
                                if old != day_key():
                                    _IP_DAY.pop(old, None)
                q.append(now)
                gq.append(now)
                if ipq is not None:
                    ipq.append(now)
                    d.ip_remaining = max(0, ip_min - len(ipq))
                    d.ip_reset_s = _reset_s(ipq, now)
                elif owner.startswith("ip:"):
                    d.ip_remaining = max(0, mn - len(q)) if mn > 0 else -1
                    d.ip_reset_s = _reset_s(q, now)
                if not dbwin:
                    _trim_windows(_IP_WINDOWS, {ip_key} if ip_key else set())
                    _trim_windows(_WINDOWS, {owner, _GLOBAL})
                wrote = False
                if con is not None:
                    try:
                        con.execute(
                            "insert into usage_daily(owner, day, asks)"
                            " values(?,?,1) on conflict(owner, day)"
                            " do update set asks = asks + 1", (owner, day))
                        con.commit()
                        wrote = True
                    except sqlite3.Error as e:
                        try:
                            con.rollback()
                        except sqlite3.Error:
                            pass
                        log.warning("usage_daily 写入失败（fail-open）：%s", e)
            elif dbwin and econ is not None:
                # Phase A (ephemeral.db, BEGIN IMMEDIATE held via in_econ_tx)
                rej = _check_ip_day_buckets()
                if rej is not None:
                    _abort_tx()
                    return rej
                if ip_key and not owner.startswith("u:"):
                    rid_row = _day_counts.incr(ip_key)
                    if rid_row:
                        eph_ids.append(rid_row)
                for rid_row in (q.append(now), gq.append(now),
                                ipq.append(now) if ipq is not None else None):
                    if rid_row:
                        eph_ids.append(rid_row)
                if ipq is not None:
                    d.ip_remaining = max(0, ip_min - len(ipq))
                    d.ip_reset_s = _reset_s(ipq, now)
                elif owner.startswith("ip:"):
                    d.ip_remaining = max(0, mn - len(q)) if mn > 0 else -1
                    d.ip_reset_s = _reset_s(q, now)
                try:
                    econ.commit()
                except sqlite3.Error:
                    try:
                        econ.rollback()
                    except sqlite3.Error:
                        pass
                    eph_ids.clear()
                # Phase B (runtime.db, BEGIN IMMEDIATE; compensate ephemeral.db on reject)
                wrote = False
                if con is not None:
                    in_con_tx = _begin_immediate(con)
                    if in_con_tx:
                        asks, gtoday, guest_today, guest_tokens = _read_daily()
                        _sync_daily_meta()
                    rej = _check_daily_buckets()
                    if rej is not None:
                        if in_con_tx:
                            try:
                                con.rollback()
                            except sqlite3.Error:
                                pass
                        _delete_rate_events(econ, eph_ids)
                        return rej
                    try:
                        con.execute(
                            "insert into usage_daily(owner, day, asks)"
                            " values(?,?,1) on conflict(owner, day)"
                            " do update set asks = asks + 1", (owner, day))
                        con.commit()
                        wrote = True
                    except sqlite3.Error as e:
                        try:
                            con.rollback()
                        except sqlite3.Error:
                            pass
                        log.warning("usage_daily 写入失败（fail-open）：%s", e)
            else:
                # 进程内窗口（_LOCK 互斥）+ runtime.db 跨进程日计数事务
                wrote = False
                if con is not None:
                    in_con_tx = _begin_immediate(con)
                    if in_con_tx:
                        asks, gtoday, guest_today, guest_tokens = _read_daily()
                        _sync_daily_meta()
                rej = _check_daily_buckets() or _check_ip_day_buckets()
                if rej is not None:
                    if con is not None:
                        try:
                            con.rollback()
                        except sqlite3.Error:
                            pass
                    return rej
                if ip_key and not owner.startswith("u:"):
                    _day_counts[ip_key] = _day_counts.get(ip_key, 0) + 1
                    if len(_IP_DAY) > 2:
                        for old in list(_IP_DAY):
                            if old != day_key():
                                _IP_DAY.pop(old, None)
                q.append(now)
                gq.append(now)
                if ipq is not None:
                    ipq.append(now)
                    d.ip_remaining = max(0, ip_min - len(ipq))
                    d.ip_reset_s = _reset_s(ipq, now)
                elif owner.startswith("ip:"):
                    d.ip_remaining = max(0, mn - len(q)) if mn > 0 else -1
                    d.ip_reset_s = _reset_s(q, now)
                _trim_windows(_IP_WINDOWS, {ip_key} if ip_key else set())
                _trim_windows(_WINDOWS, {owner, _GLOBAL})
                if con is not None:
                    try:
                        con.execute(
                            "insert into usage_daily(owner, day, asks)"
                            " values(?,?,1) on conflict(owner, day)"
                            " do update set asks = asks + 1", (owner, day))
                        con.commit()
                        wrote = True
                    except sqlite3.Error as e:
                        try:
                            con.rollback()
                        except sqlite3.Error:
                            pass
                        log.warning("usage_daily 写入失败（fail-open）：%s", e)

            if wrote:
                asks += 1
                gtoday += 1
            d.remaining = max(0, mn - len(q)) if mn > 0 else -1
            d.reset_s = _reset_s(q, now)
            d.day_remaining = max(0, dy - asks) if dy > 0 else -1
            d.day_reset_s = _day_reset_s()
            d.global_remaining = (max(0, gmn - len(gq)) if gmn > 0 else -1)
            d.global_reset_s = _reset_s(gq, now)
            return d
    finally:
        if con is not None and not shared:
            try:
                con.close()
            except sqlite3.Error:
                pass
        if econ is not None and not same_db and not eph_shared:
            try:
                econ.close()
            except sqlite3.Error:
                pass
        _LOCK.release()


def refund(owner: str, path: str | Path | None = None,
           ip: str | None = None,
           ephemeral_path: str | Path | None = None) -> bool:
    """CEP-20261121-02：回滚最近一次 check_and_consume 的记账（闸门 429 场景）。"""
    owner = (owner or "").strip()[:300]
    p, ep = _resolve_pair(path, ephemeral_path)
    _LOCK.acquire()
    shared = _use_shared(p)
    eph_shared = _use_shared(ep)
    same_db = (p == ep)
    con = None
    econ = None
    try:
        if p.is_file():
            try:
                con = _shared_conn(p) if shared else _connect(p)
            except sqlite3.Error:
                con = None
        if same_db:
            econ = con
        elif ep.is_file():
            try:
                econ = _shared_eph_conn(ep) if eph_shared else _connect(ep)
            except sqlite3.Error:
                econ = None
        cfg = _config(con, p)
        ip_min = int(cfg.get("ip_minute") or 0)
        ip_day = int(cfg.get("ip_day") or 0)
        ip_key = f"{p}|ip:{ip}" if ip and (ip_min > 0 or ip_day > 0) else None
        day = day_key()
        ok = True
        with _LOCK:
            dbwin = ((shared or not same_db) and econ is not None
                     and os.environ.get("KAUYAN_WINDOWS_DB", "") == "1"
                     and os.environ.get("KAUYAN_WINDOWS_MEM", "") != "1"
                     and str(ep) in _WINDOWS_DB_READY)
            count_ip_day = bool(ip_key and ip_day > 0
                                and not owner.startswith("u:"))
            if dbwin:
                keys = [f"w|{p}|{owner}", f"w|{p}|{_GLOBAL}"]
                if ip_key and ip_min > 0:
                    keys.append(f"w|{p}|ip:{ip}")
                if count_ip_day:
                    keys.append(f"day:{day}|{ip_key}")
                for key in keys:
                    try:
                        econ.execute(
                            "delete from rate_events where id = ("
                            " select id from rate_events where key = ?"
                            " order by id desc limit 1)", (key,))
                    except sqlite3.Error as e:
                        log.warning("refund 窗口回滚失败（fail-open）：%s", e)
                        ok = False
                if not same_db:
                    try:
                        econ.commit()
                    except sqlite3.Error:
                        pass
            else:
                for store, key in ((_WINDOWS, owner), (_WINDOWS, _GLOBAL),
                                   (_IP_WINDOWS,
                                    ip_key if ip_key and ip_min > 0 else None)):
                    if key is None:
                        continue
                    q = store.get(key)
                    if q:
                        q.pop()
                if count_ip_day:
                    dc = _IP_DAY.get(day)
                    if dc and dc.get(ip_key):
                        dc[ip_key] -= 1
            if con is not None:
                try:
                    con.execute(
                        "update usage_daily set asks = asks - 1"
                        " where owner = ? and day = ? and asks > 0",
                        (owner, day))
                    con.commit()
                except sqlite3.Error as e:
                    try:
                        con.rollback()
                    except sqlite3.Error:
                        pass
                    log.warning("refund asks 回滚失败（fail-open）：%s", e)
                    ok = False
        return ok
    finally:
        if con is not None and not shared:
            try:
                con.close()
            except sqlite3.Error:
                pass
        if econ is not None and not same_db and not eph_shared:
            try:
                econ.close()
            except sqlite3.Error:
                pass
        _LOCK.release()


def bump_tokens(owner: str, prompt, completion,
                path: str | Path | None = None,
                stage: str = "compose",
                usage_source: str = "exact") -> bool:
    """CEP-20261121-01：LLM token 用量按 owner/日累加进 usage_daily（fail-open）。

    与 check_and_consume 的 asks 计数同一张表但不互扰（asks 不动）；非法/缺失
    用量一律 False 且不写行——半真半假的账不记，上游不给 usage 时保持零写入。
    记账独立于限流开关：limits enabled=False 只是不限流，token 账照记。
    Phase B（PLAN-KAOYAN-W2SCHEMA-20261129-01）：同一锁上下文内追加
    cost_ledger_daily 成本账本（独立小事务，失败不影响 usage_daily 权威性）；
    channel/model 归因 v1 为粗粒度占位，细归因随 2.2b/D1。"""
    def _num(v):
        # CEP-20261121-02：NaN/inf/1e20 整条不记（红队实测 int(nan) 抛 ValueError、
        # sqlite 溢出抛 OverflowError 会击穿 ask 两条路径）
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        f = float(v)
        if not math.isfinite(f) or abs(f) > 2.0 ** 62:
            return None
        return int(f)

    if prompt is None and completion is None:
        return False
    pn, cn = _num(prompt), _num(completion)
    if (prompt is not None and pn is None) \
            or (completion is not None and cn is None):
        return False                        # 任一字段非法 → 整条不记
    p, c = max(0, pn or 0), max(0, cn or 0)
    if p <= 0 and c <= 0:
        return False
    owner = (owner or "").strip()[:300]
    pt = resolve_runtime_db(path)
    _LOCK.acquire()
    shared = _use_shared(pt)
    con = None
    try:
        if pt.is_file():
            try:
                con = _shared_conn(pt) if shared else _connect(pt)
            except sqlite3.Error:
                con = None
        if con is None:
            return False
        try:
            con.execute(
                "insert into usage_daily(owner, day, asks, prompt_tokens,"
                " completion_tokens) values(?,?,0,?,?)"
                " on conflict(owner, day) do update set"
                " prompt_tokens = prompt_tokens + excluded.prompt_tokens,"
                " completion_tokens = completion_tokens +"
                " excluded.completion_tokens",
                (owner, day_key(), p, c))
            con.commit()
        except sqlite3.Error as e:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            log.warning("usage_daily token 写入失败（fail-open）：%s", e)
            return False
        try:  # Phase B 成本账本：独立小事务；表缺失（未迁移）等一律 fail-open
            con.execute(
                "INSERT INTO cost_ledger_daily(day, channel, model, stage,"
                " usage_source, calls, prompt_tokens, completion_tokens,"
                " est_cost_fen) VALUES(?,'unattributed','unknown',?,?,1,?,?,0.0)"
                " ON CONFLICT(day, channel, model, stage, usage_source) DO UPDATE"
                " SET calls=calls+1,"
                " prompt_tokens=prompt_tokens+excluded.prompt_tokens,"
                " completion_tokens=completion_tokens+excluded.completion_tokens",
                (day_key(), (stage or "compose")[:32],
                 (usage_source or "exact")[:32], p, c))
            con.commit()
        except sqlite3.Error as e:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            log.warning("cost_ledger_daily 写入失败（fail-open）：%s", e)
        return True
    finally:
        if con is not None and not shared:
            try:
                con.close()
            except sqlite3.Error:
                pass
        _LOCK.release()


_RO_WARN_LOCK = threading.Lock()
_RO_WARN_AT = -30.0


def _connect_ro(path: Path) -> sqlite3.Connection | None:
    """独立只读连接（S1-a）：不进 `_LOCK`、不碰 `_shared_conn`。只读连接 close
    不触发 WAL checkpoint，因此既避开锁内复用要付的 ~8ms，也不会与写者争锁。"""
    from urllib.parse import quote
    con = None
    try:
        uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.0)
        con.execute("PRAGMA busy_timeout=1000")
        con.execute("PRAGMA query_only=1")
        # 触发惰性打开校验，避免损坏文件在后续 _config() 中抛 DatabaseError。
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return con
    except sqlite3.Error as exc:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
        global _RO_WARN_AT
        now = time.monotonic()
        with _RO_WARN_LOCK:
            should_log = (now - _RO_WARN_AT) >= 30.0
            if should_log:
                _RO_WARN_AT = now
        if should_log:
            log.warning("limits._connect_ro failed path=%s err=%r", path, exc)
        return None


def describe(owner: str, path: str | Path | None = None) -> dict:
    """只读描述：等级、限额、今日已用/剩余；不消耗额度。

    全程只读（`_config`/`_role_override`/`_day_asks`/`_guest_*` 均为纯 SELECT），
    因此走独立只读连接、不持 `_LOCK`。此前它和写路径共用 `_LOCK`：另一进程持
    ephemeral.db 写锁 1.5s 时，本进程所有线程的 `/api/limits/me` 都会被队头阻塞
    （审核实测 3 个无关调用全卡 ~1,497ms）。"""
    owner = (owner or "").strip()[:300]
    p = resolve_runtime_db(path)
    exists = p.is_file()
    con = _connect_ro(p) if exists else None
    degraded = exists and con is None
    try:
        cfg = _config(con, p)
        tier, over = _role_override(con, owner)
        mn, dy = _limits_for(cfg["tiers"], tier, over)
        day = day_key()
        asks = _day_asks(con, owner, day)
        gmn, gdy = cfg["global"]
        enabled = bool(cfg["enabled"])
        guest = not owner.startswith("u:")
        guest_today = _guest_global_day(con, day) if guest else 0
        guest_tokens = _guest_day_tokens(con, day) if guest else 0
        gask = int(cfg.get("guest_global_ask") or 0)
        gtok = int(cfg.get("guest_global_tokens") or 0)
        out = {
            "tier": tier,
            "enabled": enabled,
            "limits": {"ask_per_min": mn, "ask_per_day": dy},
            "usage": {"day": day, "asks": asks,
                      "remaining_today": (max(0, dy - asks) if dy > 0 else -1)},
            "global": {"ask_per_min": gmn, "ask_per_day": gdy},
            "guest_global": {
                "ask_per_day": gask,
                "asks_used": guest_today,
                "tokens_per_day": gtok,
                "tokens_used": guest_tokens,
            },
        }
        if degraded:
            out["degraded"] = True
        return out
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def rate_events_rows(path: str | Path | None = None,
                     ephemeral_path: str | Path | None = None) -> int:
    """CEP-20261121-02 F6：/api/metrics 的窗口观测读数（dbwin 模式专用）。"""
    _, ep = _resolve_pair(path, ephemeral_path)
    if not (os.environ.get("KAUYAN_WINDOWS_DB", "") == "1"
            and os.environ.get("KAUYAN_WINDOWS_MEM", "") != "1"):
        return -1
    shared = _use_shared(ep)
    con = None
    try:
        if ep.is_file():
            try:
                con = _shared_eph_conn(ep) if shared else _connect(ep)
            except sqlite3.Error:
                con = None
        if con is None:
            return -1
        row = con.execute("select count(*) from rate_events").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return -1
    finally:
        if con is not None and not shared:
            try:
                con.close()
            except sqlite3.Error:
                pass


def headers(d: Decision) -> dict:
    if not d.enabled:
        return {"X-RateLimit-Tier": d.tier}
    h = {"X-RateLimit-Tier": d.tier}
    if d.limit > 0:
        h.update({"X-RateLimit-Limit": str(d.limit),
                  "X-RateLimit-Remaining": str(max(0, d.remaining)),
                  "X-RateLimit-Reset": str(max(0, d.reset_s))})
    if d.global_limit > 0:
        h.update({"X-RateLimit-Global-Limit": str(d.global_limit),
                  "X-RateLimit-Global-Remaining": str(max(0, d.global_remaining)),
                  "X-RateLimit-Global-Reset": str(max(0, d.global_reset_s))})
    if d.ip_limit > 0:
        h.update({"X-RateLimit-IP-Limit": str(d.ip_limit),
                  "X-RateLimit-IP-Remaining": str(max(0, d.ip_remaining)),
                  "X-RateLimit-IP-Reset": str(max(0, d.ip_reset_s))})
    if d.day_limit > 0:
        h.update({"X-RateLimit-Day-Limit": str(d.day_limit),
                  "X-RateLimit-Day-Remaining": str(max(0, d.day_remaining)),
                  "X-RateLimit-Day-Reset": str(max(0, d.day_reset_s))})
    if d.guest_ask_limit > 0:
        h.update({"X-RateLimit-Guest-Limit": str(d.guest_ask_limit),
                  "X-RateLimit-Guest-Remaining": str(max(0, d.guest_ask_remaining))})
    if d.guest_token_limit > 0:
        h.update({"X-RateLimit-Guest-Token-Limit": str(d.guest_token_limit),
                  "X-RateLimit-Guest-Token-Remaining":
                      str(max(0, d.guest_token_remaining))})
    return h


# ---------- 管理台读写 ----------

def get_config(path: str | Path | None = None) -> dict:
    p = resolve_runtime_db(path)
    con = _connect(p) if p.is_file() else None
    try:
        cfg = _config(con, p, use_cache=False)
        return {"enabled": cfg["enabled"],
                "global": {"ask_per_min": cfg["global"][0],
                           "ask_per_day": cfg["global"][1]},
                "guest_global": {
                    "ask_per_day": cfg.get("guest_global_ask", 0),
                    "tokens_per_day": cfg.get("guest_global_tokens", 0),
                },
                "ip": {"ask_per_min": cfg.get("ip_minute", 0),
                       "ask_per_day": cfg.get("ip_day", 0),
                       "soft_day": cfg.get("ip_soft_day", 0)},
                "tiers": [{"tier": t, "ask_per_min": cfg["tiers"][t][0],
                           "ask_per_day": cfg["tiers"][t][1]}
                          for t in TIERS]}
    finally:
        if con is not None:
            con.close()


def _validate_num(value: int, label: str, maxv: int = 100000) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise auth.AuthError(f"{label}必须是整数")
    if not (0 <= n <= maxv):
        raise auth.AuthError(f"{label}需在 0–{maxv} 之间（0=不限）")
    return n


def set_global(path: str | Path | None, *, ask_per_min: int, ask_per_day: int,
               actor: str, enabled: bool | None = None) -> None:
    mn = _validate_num(ask_per_min, "全局每分钟")
    dy = _validate_num(ask_per_day, "全局每日")
    p = resolve_runtime_db(path)
    con = _connect(p)
    try:
        now = auth.now_iso()
        with con:
            for k, v in (("global_ask_per_min", mn), ("global_ask_per_day", dy)):
                con.execute(
                    "insert into app_settings(key, value, updated_at)"
                    " values(?,?,?) on conflict(key) do update set"
                    " value=excluded.value, updated_at=excluded.updated_at",
                    (k, str(v), now))
            if enabled is not None:
                con.execute(
                    "insert into app_settings(key, value, updated_at)"
                    " values('rate_limits_enabled', ?, ?)"
                    " on conflict(key) do update set value=excluded.value,"
                    " updated_at=excluded.updated_at",
                    ("1" if enabled else "0", now))
            auth.audit(con, actor, "limits.global", "",
                       f"min={mn} day={dy} enabled={enabled}")
    finally:
        con.close()
    _CONFIG_CACHE.pop(str(p), None)


def set_guest_limits(path: str | Path | None, *, ask_per_day: int | None,
                     tokens_per_day: int | None, ip_soft_day: int | None,
                     actor: str) -> None:
    """Update guest-global caps and the IP soft re-verification threshold.

    ``None`` keeps the current value; this lets the admin UI save one field
    without resetting the other two. All writes are audited.
    """
    p = resolve_runtime_db(path)
    con = _connect(p)
    values = (
        ("guest_global_ask_per_day", ask_per_day, "游客全局每日", 100000),
        ("guest_global_tokens_per_day", tokens_per_day, "游客全局 token 每日",
         100000000),
        ("ip_ask_soft_day", ip_soft_day, "IP 软阈值", 100000),
    )
    try:
        now = auth.now_iso()
        with con:
            for key, value, label, maxv in values:
                if value is None:
                    continue
                n = _validate_num(value, label, maxv)
                con.execute(
                    "insert into app_settings(key, value, updated_at)"
                    " values(?,?,?) on conflict(key) do update set"
                    " value=excluded.value, updated_at=excluded.updated_at",
                    (key, str(n), now))
            auth.audit(con, actor, "limits.guest_global", "",
                       f"ask={ask_per_day} tokens={tokens_per_day}"
                       f" ip_soft={ip_soft_day}")
    finally:
        con.close()
    _CONFIG_CACHE.pop(str(p), None)


def set_tier(path: str | Path | None, tier: str, *, ask_per_min: int,
             ask_per_day: int, actor: str) -> None:
    if tier not in TIERS:
        raise auth.AuthError("未知等级")
    mn = _validate_num(ask_per_min, "每分钟")
    dy = _validate_num(ask_per_day, "每日")
    p = resolve_runtime_db(path)
    con = _connect(p)
    try:
        with con:
            con.execute(
                "insert into tier_limits(tier, ask_per_min, ask_per_day,"
                " updated_at) values(?,?,?,?) on conflict(tier) do update set"
                " ask_per_min=excluded.ask_per_min,"
                " ask_per_day=excluded.ask_per_day,"
                " updated_at=excluded.updated_at",
                (tier, mn, dy, auth.now_iso()))
            auth.audit(con, actor, "limits.tier", tier, f"min={mn} day={dy}")
    finally:
        con.close()
    _CONFIG_CACHE.pop(str(p), None)


def set_user_limits(path: str | Path | None, username: str, *,
                    ask_per_min: int | None, ask_per_day: int | None,
                    actor: str) -> None:
    u = (username or "").strip().lower()
    if not u:
        raise auth.AuthError("用户名不能为空")
    mn = None if ask_per_min is None else _validate_num(ask_per_min, "每分钟")
    dy = None if ask_per_day is None else _validate_num(ask_per_day, "每日")
    p = resolve_runtime_db(path)
    con = _connect(p)
    try:
        with con:
            if mn is None and dy is None:
                con.execute("delete from user_limits where username = ?", (u,))
            else:
                con.execute(
                    "insert into user_limits(username, ask_per_min, ask_per_day,"
                    " updated_at) values(?,?,?,?) on conflict(username) do"
                    " update set ask_per_min=excluded.ask_per_min,"
                    " ask_per_day=excluded.ask_per_day,"
                    " updated_at=excluded.updated_at",
                    (u, mn, dy, auth.now_iso()))
            auth.audit(con, actor, "user.limits", u,
                       f"min={mn} day={dy}（null=继承等级）")
    finally:
        con.close()
    _CONFIG_CACHE.pop(str(p), None)


def user_limits_map(con: sqlite3.Connection, usernames: list[str]) -> dict:
    if not usernames:
        return {}
    keys = [u.lower() for u in usernames]
    ph = ",".join("?" * len(keys))
    try:
        return {r[0]: {"ask_per_min": r[1], "ask_per_day": r[2]}
                for r in con.execute(
                    f"select username, ask_per_min, ask_per_day from user_limits"
                    f" where username in ({ph})", keys)}
    except sqlite3.OperationalError:
        return {}


def usage_summary(path: str | Path | None = None, top: int = 20) -> dict:
    p = resolve_runtime_db(path)
    day = day_key()
    con = _connect(p) if p.is_file() else None
    try:
        rows = []
        roles = {}
        if con is not None:
            try:
                rows = [(r[0], int(r[1])) for r in con.execute(
                    "select owner, asks from usage_daily where day = ?"
                    " order by asks desc", (day,))]
                roles = {r[0]: (r[1] or "user") for r in con.execute(
                    "select username_key, role from users")}
            except sqlite3.OperationalError:
                rows, roles = [], {}
        by_tier = {t: 0 for t in TIERS}
        total = 0
        top_rows = []
        for owner, asks in rows:
            total += asks
            if owner.startswith("u:"):
                tier = roles.get(owner[2:].lower(), "user")
                tier = tier if tier in TIERS else "user"
                label = owner[2:]
            elif owner.startswith("d:"):
                tier, label = "guest", "…" + owner[-4:]
            elif owner.startswith("ip:"):
                tier, label = "ip", "…" + owner[-4:]
            else:
                tier, label = "guest", ""
            by_tier[tier] = by_tier.get(tier, 0) + asks
            if len(top_rows) < max(1, min(int(top), 100)):
                top_rows.append({"owner": owner, "label": label,
                                 "tier": tier, "asks": asks})
        return {"day": day, "total": total, "by_tier": by_tier,
                "top": top_rows}
    finally:
        if con is not None:
            con.close()


def prune_usage(con: sqlite3.Connection, days: int = 90) -> int:
    """清理过期的每日计数。匿名 IP/游客每天都会新增 owner 行，不清理会
    让 usage_daily 无界增长；管理台只读当天，90 天足够排查。"""
    cutoff = (datetime.now(_TZ) - timedelta(days=max(1, int(days)))
              ).strftime("%Y-%m-%d")
    cur = con.execute("delete from usage_daily where day < ?", (cutoff,))
    return cur.rowcount if cur.rowcount is not None else 0


def reset_state() -> None:
    """测试用：清空进程内分钟窗口、配置缓存并关闭共享连接。"""
    global _CONN, _CONN_PATH, _EPH_CONN, _EPH_CONN_PATH
    with _LOCK:
        _WINDOWS.clear()
        _IP_WINDOWS.clear()
        _CONFIG_CACHE.clear()
        if _CONN is not None:
            try:
                _CONN.close()
            except sqlite3.Error:
                pass
            _CONN = None
            _CONN_PATH = None
        if _EPH_CONN is not None:
            try:
                _EPH_CONN.close()
            except sqlite3.Error:
                pass
            _EPH_CONN = None
            _EPH_CONN_PATH = None
