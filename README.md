# Kaoyan Agent — Traceable Graduate Admissions AI Platform

[简体中文](./README.zh-CN.md) · [Architecture](./ARCHITECTURE.md) · [Changelog](./CHANGELOG.md) · [Security](./SECURITY.md)

[![CI](https://github.com/haremank/kaoyan-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/haremank/kaoyan-agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](./kaoyan-agent/pyproject.toml)
[![Java 21 / 25](https://img.shields.io/badge/Spring%20Boot-3.3.6%20%7C%20JDK%2025%20AOT-6DB33F.svg)](./kaoyan-backend-java/pom.xml)
[![React 18](https://img.shields.io/badge/Frontend-React%2018%20%7C%20Vite%20%7C%20AntD%205-61DAFB.svg)](./kaoyan-agent/frontend/package.json)

A **dual-plane, contract-driven** AI Q&A and decision-support platform for Chinese graduate admissions (`kaoyan`). Built for verifiable citations, deterministic numerical grounding, strict fault-domain isolation, and low-footprint self-hosting (`4 vCPU / 7.5 GiB RAM`).

> **Public Showcase Edition**: This repository is a clean, history-isolated export containing the full application architecture, cross-language contracts, CI/CD gates, and **100% synthetic demo data** (fictional universities). Production databases, scraping pipelines, real domains, and host deployment credentials stay strictly private.

---

## Architecture

```mermaid
flowchart LR
  Web["React 18 + Vite + AntD 5<br/>(dist-public / dist-admin split)"] --> Edge["Reverse Proxy<br/>(/api/* vs /api/v2/*)"]
  Edge -->|"/api/v2/*"| Java["Spring Boot 3.3.6 Control Plane<br/>(JDK 21 bytecode / JDK 25 AOT, SerialGC)<br/>Auth / RS256 JWKS / Quota / Tickets"]
  Edge -->|"/api/*"| Py["FastAPI + LangGraph AI Plane<br/>(Dual-instance Uvicorn + Verifier)"]
  Java --> MySQL[("MySQL 8.0 + Flyway V1-V3")]
  Java --> RAuth[("Redis 7.4 Auth/Quota<br/>noeviction + AOF + Lua")]
  Py --> RAuth
  Py --> RCache[("Redis 7.4 L2 Cache<br/>allkeys-lfu")]
  Py --> SQLite[("SQLite WAL + FTS5<br/>catalog / forecast / runtime")]
  Py --> RAG["Hybrid RAG Sidecar<br/>(BM25 + BGE-M3 INT8 MaxP)"]
```

## Key Engineering Highlights

- **Cross-Language Single Source of Truth (`contracts/`)**: OpenAPI 3.1 JSON + generated TypeScript `.d.ts` + shared Redis `sliding_window.lua` verified by `contracts/scripts/check_contracts_sync.py` (SHA-256 parity across Python & Java).
- **Zero-Trust Auth & Fault Isolation**: Java issues RS256 JWTs verified locally by Python via `/.well-known/jwks.json` with fail-closed Redis revocation; **dual Redis 7.4 instances** isolate auth/rate-limit state (`noeviction + AOF`) from L2 answer cache (`allkeys-lfu`).
- **Evidence-First Agent & Grounding**: LangGraph pipeline with query contract validation, hybrid FTS5 + BGE-M3 INT8 MaxP retrieval, numerical/PII verification (`verifier.py`), and `M7` conformal quantile forecast snapshots.
- **Physical Public/Admin Split**: Vite builds `dist-public/` (zero `admin.html`, zero `/api/admin/` chunks enforced in CI) separately from internal `dist-admin/`.
- **Low-Memory Production Footprint**: SerialGC + JDK 25 Leyden AOT (~317 MB Java RSS), single-process RAG sidecar, dual-instance rolling deploys, and automated symlink-parity guards (see [ARCHITECTURE.md](./ARCHITECTURE.md)).

---

## Quickstart (100% Synthetic Demo Data, No API Keys Required)

### Option A: Verify Contracts, Demo DB & Builds (< 60s)
```bash
# 1. Generate a 100% synthetic demo SQLite + FTS5 database (< 1 MB, fictional schools)
python demo/generate_demo_db.py --out /tmp/kaoyan_demo.db

# 2. Verify cross-language OpenAPI & Redis Lua contracts
python contracts/scripts/check_contracts_sync.py

# 3. Frontend typecheck, lint, tests & physically isolated public/admin builds
cd kaoyan-agent/frontend && npm ci && npm run typecheck && npm test && npm run build:public
```

### Option B: Infrastructure Stack via Docker Compose
```bash
cp .env.example .env
docker compose up -d mysql redis-auth redis-cache
# Java control plane (Flyway V1-V3 auto-migrates against mysql)
cd kaoyan-backend-java && mvn -B test
```

---

## Representative Benchmarks (Sanitized Production Metrics)

| Dimension | Metric | Notes |
|---|---|---|
| Production Scale | `1,108` schools · `246,415` score lines · `106,011` plans | Private catalog; synthetic subset in `demo/` |
| Retrieval Quality | `NDCG@5: 0.722 → 0.765`, `Hit@1: 0.507 → 0.588` | BGE-M3 INT8 + MaxP sliding window (`+1.7 GB` RAM saved vs ONNX reranker) |
| RAG Cache Hit | `729 ms → 2.0 ms` (362× warm replay) | Sidecar L1/L2 cache with strict key isolation |
| Frontend Bundle | `EChartsBox: 654.9 kB → 492.6 kB` (`-24.8%`) | Code splitting + physically isolated public build |
| Java Control Plane | `~5.2 s` cold boot · `~317 MB` RSS | Spring Boot 3.3.6 / JDK 25 Leyden AOT / SerialGC |
| Total Host Footprint | `3.57 / 7.56 GiB` RAM used (`4 vCPU`) | Co-hosted API ×2, Admin, RAG, Emb, Java, MySQL, Redis ×2, Nginx |

---

## Repository Structure

```text
├── contracts/             # OpenAPI 3.1, TS .d.ts, shared sliding_window.lua, sync checker
├── demo/                  # Pure-text synthetic DB generator & mock fixtures (no real DBs)
├── kaoyan-agent/          # Python FastAPI + LangGraph AI plane + React 18/Vite frontend
├── kaoyan-backend-java/   # Spring Boot 3.3.6 control plane (Flyway V1-V3, RS256 JWKS, Redis Lua)
├── docker-compose.yml     # Local MySQL 8.0 + dual Redis 7.4 dev infrastructure
├── ARCHITECTURE.md        # Deep-dive design decisions & real production postmortems
└── CHANGELOG.md           # Semantic version milestones
```

## Portfolio

Other open-source engineering repositories by [@haremank](https://github.com/haremank):
- [riskguard-v5](https://github.com/haremank/riskguard-v5) — Account-opening fraud decisioning & auditable conformal gray-zone review loop
- [image-prompt-compiler](https://github.com/haremank/image-prompt-compiler) — Multi-model image prompt IR compiler & agent workflow
- [zcode-proxy-public](https://github.com/haremank/zcode-proxy-public) — Single-binary Go multi-account 2API gateway with egress governance

## License

[MIT](./LICENSE) (source code, contracts, and synthetic demo fixtures only).
