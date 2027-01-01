# kaoyan-backend-java

`kaoyan-agent` 的业务控制面后端（**Modular Monolith**：Spring Boot 3.3.6 + JDK 21 字节码 / JDK 25 运行时 Leyden AOT / SerialGC + MySQL 8.0 + Redis 7 双实例 + Flyway），与 Python AI/数据面（`kaoyan-agent/`）同仓协作。

## 职责边界（Phase 0 定稿）
- **域 A**：统一账号、RS256 JWT + `/.well-known/jwks.json`、Redis 多端会话管理与踢下线、RBAC（`USER`/`VIP`/`OPS`/`SUPER_ADMIN`）。
- **域 B**：限流策略与配额管理（共享 `../contracts/redis/sliding_window.lua`）、邀请码原子防超发核销、极简 `campaigns` + `survey_responses` 幂等领奖、日汇总表。
- **域 C**：统一用户纠错与运维工单（合并 `runtime.db:feedback` + `ops.db`）、乐观锁 `version` CAS、白名单状态机、`afterCommit` 投递 Redis Stream。
- **域 D**：异步邮件队列（`stream:mail:send` + 可选 SOCKS5 代理）、跨实例 SSE 站内推送（`/api/feed/stream`）。
- **新 SaaS 特性**：个人志愿清单（`/api/watchlist` 联动公告订阅）、我的反馈进度（`/api/feedback/mine`）、设备管理（`/api/sessions`）、零 bloat 流式 UTF-8 BOM CSV 导出（`/api/admin/audit/export.csv`）。
- **刻意保留在 Python/Rust**：`graph*.py`、`llm.py`、`rag_engine.py`、`datahub.py`、`apipool.py`（Fernet Key）、`threads`/`shares`/`user_memory`、`crawl_monitor`、`ops_worker`、`crawl-rs`。

## 本地验证（Docker）
```powershell
# 启动 MySQL 8.0 + Redis 7 + Java 控制面（上下文为仓库根目录，自动打入 contracts/redis/sliding_window.lua）
docker compose -f kaoyan-backend-java/docker-compose.dev.yml up --build -d

# 仅跑 Maven 单元/兼容测试（无需本地安装 mvn）
docker run --rm -v "${PWD}:/workspace" -w /workspace/kaoyan-backend-java maven:3.9.9-eclipse-temurin-25 `
  sh -c "cp /workspace/contracts/redis/sliding_window.lua src/main/resources/redis/sliding_window.lua && mvn -B test"

# SQLite -> MySQL 一次性 ETL 演练（默认只读 dry-run）
python kaoyan-backend-java/scripts/etl_sqlite_to_mysql.py --runtime <path/to/runtime.db> --ops <path/to/ops.db> --dry-run
```

## 内存预算（prod-node 4C / 7,556 MB）
- `kaoyan-backend-java`: `-Xms64m -Xmx256m` + Leyden AOT + SerialGC, `MemoryMax=640M`
- `mysql:8.0`: `--innodb-buffer-pool-size=256M --performance-schema=OFF`, `mem_limit: 640m`
- `redis-auth` (`:6379`): `--maxmemory 96mb --maxmemory-policy noeviction --appendonly yes`, `mem_limit: 192m`
- `redis-cache` (`:6380`): `--maxmemory 192mb --maxmemory-policy allkeys-lfu --appendonly no`, `mem_limit: 256m`
