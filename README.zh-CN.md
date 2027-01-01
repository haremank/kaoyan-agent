# Kaoyan Agent — 可溯源考研数据问答与决策平台

[English](./README.md) · [架构与复盘](./ARCHITECTURE.md) · [变更日志](./CHANGELOG.md) · [安全说明](./SECURITY.md)

[![CI](https://github.com/haremank/kaoyan-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/haremank/kaoyan-agent/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](./kaoyan-agent/pyproject.toml)
[![Java 21 / 25](https://img.shields.io/badge/Spring%20Boot-3.3.6%20%7C%20JDK%2025%20AOT-6DB33F.svg)](./kaoyan-backend-java/pom.xml)

面向中国研究生招生场景的**双平面、契约驱动** AI 问答与择校决策平台，聚焦引用可溯源、数值/PII 确定性核验、故障域隔离与低内存自托管部署（`4 vCPU / 7.5 GiB RAM`）。

> **开源展示版说明**：本仓是由私有主仓经白名单导出、脱敏与 `gitleaks`/Fail-Closed 泄漏扫描生成的干净无历史仓库，**仅包含源码、跨语言契约、CI/CD 门禁与 100% 程序合成的虚构演示数据**。生产数据库、采集产线、真实域名与部署凭据均严格保留在私有仓。

## 核心亮点
- **跨语言单一契约源（`contracts/`）**：OpenAPI 3.1 + TS `.d.ts` + Python/Java 共享 `sliding_window.lua`（SHA-256 自动对账）。
- **零信任鉴权与双 Redis 隔离**：Java 签发 RS256 JWT，Python 通过 `/.well-known/jwks.json` 本地验签 + Redis 吊销校验（fail-closed）；`redis-auth`（`noeviction + AOF`）与 `redis-cache`（`allkeys-lfu`）物理隔离。
- **可核验 RAG 与预测**：LangGraph 编排 + SQLite FTS5 & BGE-M3 INT8 MaxP 混合检索 + `verifier.py` 数值/PII 校验 + `M7` Conformal 分位数预测快照。
- **公网/管理端物理隔离**：Vite 分别构建 `dist-public/`（CI 强断言零 `admin.html` 与 `/api/admin/` 分包）与内部 `dist-admin/`。
- **低内存稳态部署**：Spring Boot 3.3.6 / JDK 25 Leyden AOT / SerialGC（约 `317 MB` RSS），双实例滚动更新与三库软链一致性防线。

## 快速体验（零真实库、零 API Key）
```bash
# 1. 生成 100% 虚构高校演示 SQLite + FTS5（< 1 MB）
python demo/generate_demo_db.py --out /tmp/kaoyan_demo.db

# 2. 校验 OpenAPI 与 Redis Lua 跨语言契约一致性
python contracts/scripts/check_contracts_sync.py

# 3. 前端类型检查、Lint、单测与公网物理隔离构建
cd kaoyan-agent/frontend && npm ci && npm run typecheck && npm test && npm run build:public
```

更多架构细节与真实生产排障复盘（含 `forecast.db` 实体旧文件遮蔽软链导致静默 `version_mismatch` 事故复盘）见 [ARCHITECTURE.md](./ARCHITECTURE.md)。
