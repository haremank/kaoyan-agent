# Architecture & Production Lessons

## 1. Dual-Plane Topology (Strangler Fig)

- **Control Plane (`kaoyan-backend-java/`)**: Spring Boot 3.3.6 (JDK 21 bytecode, JDK 25 runtime with Leyden AOT + SerialGC). Owns identity, RS256 JWT issuance (`/.well-known/jwks.json`), Redis multi-device sessions, atomic Lua sliding-window quotas, unified tickets, mail outbox, and MySQL 8.0 persistence via Flyway (`V1`–`V3`).
- **AI & Data Plane (`kaoyan-agent/`)**: Python 3.12 FastAPI + LangGraph orchestrating structured SQLite catalog queries, hybrid RAG sidecar (FTS5 BM25 + BGE-M3 INT8 MaxP), numerical/PII verification (`verifier.py`), MCDA recommendations, and conformal quantile forecast snapshots.
- **Cross-Language Contracts (`contracts/`)**: Shared OpenAPI 3.1 JSON, generated TypeScript `.d.ts`, and `sliding_window.lua` (byte-identical SHA-256 enforced in CI).

## 2. Fault-Domain Isolation

- **Two Redis 7.4 instances** (never share):
  - `redis-auth` (`6379`, `noeviction + AOF`): session revocations (`auth:revoked:sid:{uid}:{sid}`), `minver`, sliding-window rate limits.
  - `redis-cache` (`6380`, `allkeys-lfu`, non-persistent): L2 exact-answer cache (`<=50 ms` fail-open).
- **Physical Frontend Split**: `npm run build:public` emits `dist-public/` with CI assertions guaranteeing zero `admin.html` and zero `/api/admin/` chunk references; `dist-admin/` is served strictly on an internal loopback/tailnet port.
- **OOM Priority Hierarchy**: Core serving processes (`api`, `platform`) run with `OOMScoreAdjust=-100`, RAG/embedding sidecars at `100`, and observability containers at `800`.

## 3. Real Production Postmortem: Silent `forecast.db` Symlink Drift

- **Symptom**: After upgrading the catalog release symlink `current -> releases/v1025`, `/api/readyz` remained `ready`, yet prediction numbers were silently disabled (`version_mismatch`, `numeric_disabled=True`).
- **Root Cause**: `catalog.db` and `catalog.fts.db` were symlinks pointing into `current/`, whereas `forecast.db` at the data root had been copied as an **older physical file** (`v1023`), shadowing `current/forecast.db` (`v1025`).
- **Fix & Guardrail**:
  1. Backed up the physical file and atomically replaced it with `forecast.db -> current/forecast.db`.
  2. Added an explicit symlink-parity check to rolling deploy Step 2/6 (`catalog.db`, `catalog.fts.db`, and `forecast.db` MUST be symlinks pointing to `current/`, failing closed if a physical file is detected).

## 4. Public Showcase Security Model

This public repository is produced from a private monorepo via an allowlist-first exporter (`git archive HEAD` — no private `.git` history), minimal targeted redactions, binary/database prohibition, base64 + regex/secret scanning, and human-reviewed Squash PRs.
