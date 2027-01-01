# -*- coding: utf-8 -*-
"""Immutable refcounted RagState bundle for loopback atomic rag-svc reload (Option D5).

Design invariants:
- Each generation pins realpath of `fts_db` and optional `parent_vecs` directory.
- Background reloads load a brand-new `RagState` + smoke query without mutating
  the live serving generation.
- Every request enters `hold_current_state(app)` which calls `try_acquire()` under
  lock (checking `not (_retired or _close_done)`), eliminating TOCTOU
  use-after-close races during concurrent `POST /internal/reload`.
- Retired generations close all SQLite RO connections deterministically once
  `refcount` reaches 0 (no reliance on `__del__` GC).
- In `qwen3_parent_i8` mode, `build_rag_state()` fails closed if `vec_dir` is
  missing or unloadable (zero silent fallback to stale global vectors).
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

_log = logging.getLogger("kaoyan.rag.state")


def _ro_uri(db_path: Path) -> str:
    p = Path(db_path)
    if (
        p.is_file()
        and not Path(f"{p}-wal").exists()
        and not Path(f"{p}-journal").exists()
    ):
        return f"file:{p.as_posix()}?mode=ro&immutable=1"
    return f"file:{p.as_posix()}?mode=ro"


def infer_rev_id(db_path: Path, explicit: str | None = None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    if db_path.parent.parent.name in ("rag_releases", "releases"):
        return db_path.parent.name
    return db_path.stem


def fts_stamp(db_path: Path) -> str:
    try:
        st = db_path.stat()
        return f"fts:{st.st_ino}:{int(st.st_mtime_ns)}:{st.st_size}"
    except OSError:
        return "fts:0:0:0"


def is_path_within(target: Path, allowed_roots: list[Path]) -> bool:
    """Return True iff `os.path.realpath(target)` lies inside one of `allowed_roots`."""
    try:
        real_target = Path(os.path.realpath(str(target)))
    except OSError:
        return False
    for root in allowed_roots:
        try:
            real_root = Path(os.path.realpath(str(root)))
            real_target.relative_to(real_root)
            return True
        except (ValueError, OSError):
            continue
    return False


def load_vec_bundle(vec_dir: Path | None) -> dict[str, Any] | None:
    """Load INT8 parent vector bundle into a fresh dict (no global mutation)."""
    if vec_dir is None or np is None:
        return None
    target = Path(os.path.realpath(str(vec_dir)))
    if not target.is_dir():
        return None
    npz_p = target / "parent_vecs_qwen3_512_i8.npz"
    if not npz_p.exists():
        cands = sorted(target.glob("parent_vecs*.npz"))
        if cands:
            npz_p = cands[0]
    meta_p = target / "parent_index_meta.json"
    if not (npz_p.exists() and meta_p.exists()):
        return None
    mtime = round(npz_p.stat().st_mtime, 3)
    with np.load(npz_p, allow_pickle=False) as npz:
        vecs = np.array(npz["vecs_i8"], copy=True)
        scales = np.array(npz["scales"], copy=True)
    meta = json.loads(meta_p.read_text(encoding="utf-8"))
    by_sch: dict[str, list[int]] = {}
    for i, s in enumerate(meta["schools"]):
        by_sch.setdefault(str(s), []).append(i)
    return {
        "loaded_dir": str(target),
        "mtime": mtime,
        "ok": True,
        "vecs_i8": vecs,
        "scales": scales,
        "meta": meta,
        "by_school": {k: np.asarray(v, dtype=np.int32) for k, v in by_sch.items()},
    }


class RagState:
    """Single immutable serving generation with TOCTOU-safe refcounted DB close."""

    def __init__(
        self,
        *,
        generation: int,
        db_path: Path,
        vec_dir: Path | None,
        vec_state: dict[str, Any] | None,
        rev_id: str | None = None,
    ) -> None:
        self.generation = int(generation)
        self.db_path = Path(os.path.realpath(str(db_path)))
        self.vec_dir = Path(os.path.realpath(str(vec_dir))) if vec_dir is not None else None
        self.rev_id = infer_rev_id(self.db_path, rev_id)
        self.fts_stamp = fts_stamp(self.db_path)
        self.vec_state = vec_state
        self.loaded_at = time.time()

        self._lock = threading.Lock()
        self._refcount = 0
        self._retired = False
        self._thread_conns: dict[int, sqlite3.Connection] = {}
        self._closed_conns = 0
        self._close_done = False

    def _open_conn_locked(self) -> sqlite3.Connection:
        con = sqlite3.connect(_ro_uri(self.db_path), uri=True, check_same_thread=False)
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA busy_timeout=5000")
        return con

    def open_ephemeral_conn(self) -> sqlite3.Connection:
        """Open a dedicated short-lived RO connection (e.g., for smoke checks)."""
        con = sqlite3.connect(_ro_uri(self.db_path), uri=True)
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA busy_timeout=5000")
        return con

    def get_conn(self) -> sqlite3.Connection:
        tid = threading.get_ident()
        with self._lock:
            con = self._thread_conns.get(tid)
            if con is not None:
                return con
            if self._close_done:
                raise RuntimeError("RagState already closed")
            con = self._open_conn_locked()
            self._thread_conns[tid] = con
            return con

    def _close_all_locked(self) -> int:
        if self._close_done:
            return 0
        self._close_done = True
        conns = list(self._thread_conns.values())
        self._thread_conns.clear()
        closed = 0
        for con in conns:
            try:
                con.close()
                closed += 1
            except sqlite3.Error:
                pass
        self._closed_conns += closed
        return closed

    def try_acquire(self) -> bool:
        """Atomically acquire a ref iff this generation is still active (not retired/closed)."""
        with self._lock:
            if self._retired or self._close_done:
                return False
            self._refcount += 1
            return True

    def acquire(self) -> None:
        if not self.try_acquire():
            raise RuntimeError("RagState already retired")

    def release(self) -> int:
        with self._lock:
            if self._refcount > 0:
                self._refcount -= 1
            if self._retired and self._refcount == 0:
                return self._close_all_locked()
            return 0

    def retire(self) -> tuple[bool, int]:
        """Mark generation retired; closes handles immediately if idle."""
        with self._lock:
            self._retired = True
            if self._refcount == 0:
                closed = self._close_all_locked()
                return True, closed
            return False, 0

    @contextmanager
    def hold(self):
        if not self.try_acquire():
            raise RuntimeError("RagState already retired")
        try:
            yield self
        finally:
            self.release()

    def vec_status(self) -> dict[str, Any]:
        st = self.vec_state
        if not st or not st.get("ok"):
            return {"ready": False}
        return {
            "ready": True,
            "model": st["meta"].get("model"),
            "dim": st["meta"].get("dim"),
            "n_vectors": int(st["vecs_i8"].shape[0]),
            "n_schools": len(st["by_school"]),
            "dir": st.get("loaded_dir"),
        }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "generation": self.generation,
                "rev_id": self.rev_id,
                "refcount": self._refcount,
                "retired": self._retired,
                "open_conns": len(self._thread_conns),
                "closed_conns": self._closed_conns,
                "close_done": self._close_done,
            }


@contextmanager
def hold_current_state(app, *, max_attempts: int = 64):
    """TOCTOU-safe acquisition of the live `app.state.rag` generation."""
    acquired: RagState | None = None
    for _ in range(max(1, max_attempts)):
        cand: RagState = app.state.rag
        if cand.try_acquire():
            acquired = cand
            break
    if acquired is None:
        raise RuntimeError("unable to acquire active RagState after concurrent reloads")
    try:
        yield acquired
    finally:
        acquired.release()


def verify_reload_request(request, *, token_env: str = "KAUYAN_INTERNAL_RELOAD_TOKEN") -> tuple[bool, int, str]:
    """Fail-closed loopback + constant-time token check for POST /internal/reload."""
    if request.headers.get("x-forwarded-for") or request.headers.get("cf-connecting-ip"):
        return False, 403, "loopback_only"
    peer = request.client.host if request.client else ""
    allowed_peers = ("127.0.0.1", "::1", "testclient") if os.environ.get("PYTEST_CURRENT_TEST") else ("127.0.0.1", "::1")
    if peer not in allowed_peers:
        return False, 403, "loopback_only"
    expected = (os.environ.get(token_env) or "").strip()
    if not expected:
        return False, 503, "reload_token_unconfigured"
    supplied = (request.headers.get("x-internal-reload-token") or "").strip()
    if not supplied or not hmac.compare_digest(supplied, expected):
        return False, 401, "invalid_reload_token"
    return True, 200, "ok"


def build_rag_state(
    *,
    generation: int,
    db_path: Path,
    vec_dir: Path | None,
    is_q3_mode: bool,
    rev_id: str | None = None,
    smoke_fn=None,
) -> RagState:
    """Load and smoke-test a candidate RagState; fails closed on missing vec_dir in q3 mode."""
    db_real = Path(os.path.realpath(str(db_path)))
    if not db_real.is_file():
        raise FileNotFoundError(f"fts db missing: {db_real}")
    vec_state: dict[str, Any] | None = None
    if is_q3_mode:
        if vec_dir is None or not str(vec_dir).strip():
            raise RuntimeError("qwen3_parent_i8 mode requires explicit vec_dir")
        vec_real = Path(os.path.realpath(str(vec_dir)))
        if not vec_real.is_dir():
            raise FileNotFoundError(f"parent_vecs dir missing: {vec_real}")
        vec_state = load_vec_bundle(vec_real)
        if vec_state is None:
            raise RuntimeError(f"failed to load parent_vecs bundle: {vec_real}")
    state = RagState(
        generation=generation,
        db_path=db_real,
        vec_dir=vec_dir if is_q3_mode else None,
        vec_state=vec_state,
        rev_id=rev_id,
    )
    smoke_con: sqlite3.Connection | None = None
    try:
        smoke_con = state.open_ephemeral_conn()
        tables = {
            r[0] for r in smoke_con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not ({"chunks", "chunks_meta", "parent_chunks"} & tables):
            raise RuntimeError(f"invalid fts schema (tables={sorted(tables)[:8]})")
        if smoke_fn is not None:
            smoke_res = smoke_fn(state, smoke_con)
            if isinstance(smoke_res, dict) and smoke_res.get("error"):
                raise RuntimeError(f"smoke failed: {smoke_res.get('error')}")
        return state
    except Exception:
        state.retire()
        raise
    finally:
        if smoke_con is not None:
            try:
                smoke_con.close()
            except sqlite3.Error:
                pass
