# Cross-Language Contracts (Java Control Plane ↔ Python AI Data Plane ↔ Frontend)

Single source of truth for the Monorepo multi-directory layout (`contracts/` ← `kaoyan-backend-java/`, `kaoyan-agent/`, `kaoyan-agent/frontend/`).
Updated 2027-01-01 after live `prod-node` verification and dual-line 10-way Neon audit (`KY-SEP-P1`).

## 1. Auth & JWKS Contract (RS256, 0 RTT on `/api/ask`) — **STATUS: ACTIVE**
- **Issuer (`iss`)**: `kaoyan-backend-java`
- **Audience (`aud`)**: `kaoyan-api` (MUST be verified by both Java and Python)
- **Token Purpose (`token_use`)**: `access` (MUST reject refresh/internal tokens)
- **Algorithm**: `RS256` with `kid` header rotation (`>=2048`-bit RSA; keep dual keys >=`330s` during rotation)
- **Discovery**: `GET /.well-known/jwks.json` (cached 60s at Nginx, 300s in Python memory with singleflight refresh & unknown-`kid` cooldown)
- **Access JWT TTL**: `15m` (Rotating HttpOnly Refresh Cookie stored in `redis-auth`, 10s multi-tab grace window, 24h `USED:` replay tombstone)
- **Claims**:
  ```json
  {
    "iss": "kaoyan-backend-java",
    "aud": "kaoyan-api",
    "token_use": "access",
    "sub": "u:<username>",
    "uid": 1001,
    "role": "USER",
    "tier": "user",
    "sid": "<16-hex-session-id>",
    "ver": 1,
    "jti": "<uuid>",
    "iat": 1735130000,
    "exp": 1735130900
  }
  ```
- **Role Mapping**: `USER` (`user`), `VIP` (`vip`), `OPS` (`admin`), `SUPER_ADMIN` (`admin`).
- **Immediate Revocation / Device Kick (`redis-auth`)**:
  - `auth:revoked:sid:{uid}:{sid}` (TTL = access JWT TTL)
  - `auth:minver:u:{lowercase_username}` (TTL = access JWT TTL)
- **Truth Authority Rule**: For verified Java RS256 JWTs, Java MySQL + `redis-auth` revocation is authoritative; Python MUST NOT reject a valid Java JWT using a stale SQLite `runtime.db:users.token_version`.
- **Argon2id Compatibility**: Python `auth.py` uses `PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)`; Spring Security configures `new Argon2PasswordEncoder(16, 32, 1, 19456, 2)`.

## 2. Dual-Instance Redis 7 Policy & Key Namespace — **STATUS: ACTIVE**
Live `prod-node` isolates fault domains into **two password-protected Redis 7.4 instances** (never share):
1. **`redis-auth` (`127.0.0.1:6379`)**: `maxmemory 96mb`, `maxmemory-policy noeviction`, `appendonly yes`, `appendfsync everysec`, `auto-aof-rewrite-percentage 100`, `auto-aof-rewrite-min-size 32mb`.
   - Every volatile key MUST carry a TTL; every Stream XADD MUST carry `MAXLEN ~ 10000`.
   - Keys: `rl:win:{scope}:{id}`, `rl:day:{scope}:{id}:{YYYY-MM-DD}` (`contracts/redis/sliding_window.lua`, UTC+8 day boundary), `session:{uid}:{sid}`, `user_sids:{uid}`, `refresh:{token}`, `auth:revoked:sid:{uid}:{sid}`, `auth:minver:u:{uname}`.
   - Pub/Sub Channel: `channel:feed:publish` (Java Outbox → `FeedSseHub`).
2. **`redis-cache` (`127.0.0.1:6380`)**: `maxmemory 192mb`, `maxmemory-policy allkeys-lfu`, `appendonly no`, `save ""`.
   - Keys: `ky:ans:v1:{data_rev}:{prompt_rev}:{sha256}` (L2 exact slot answer cache), `ky:sse:s:{req_id}` & `ky:sse:m:{req_id}` (SSE Streams resumability buffer, **PLANNED** wiring).

## 3. Redis Streams & Async Event Status Table (`MAXLEN ~ 10000`)
| Stream / Channel | Direction | Status | Notes |
|---|---|---|---|
| `channel:feed:publish` | Java Outbox → Java `FeedSseHub` | **ACTIVE** | In-process/multi-replica `<5ms` Pub/Sub |
| `stream:ops:fix_tasks` | Java Outbox → Python `ops_worker` | **PLANNED** | Java writes via `outbox_events`; Python consumer pending |
| `stream:feed:publish` | Python / Java → Java Fanout | **PLANNED** | Durable audit log written by Java Outbox; `feed_items` consumer pending |
| `stream:usage:ask` | Python → Java | **PLANNED** | Schema v1: `{schema_version, request_id, owner, model, stage, prompt_tokens, completion_tokens, cached_tokens, ttft_ms, ts}` |
| `stream:ops:events` | Python → Java | **PLANNED** | Schema v1: `{schema_version, request_id, source, kind, route, status_code, error_class, fingerprint, payload_json, ts}` |
| `stream:ops:fix_results` | Python `ops_worker` → Java | **PLANNED** | Schema v1: `{schema_version, ticket_id, run_id, status, summary, ts}` |
| `stream:mail:send` / `stream:mail:dlq` | — | **DEPRECATED** | Removed; Java `MailQueueService` uses MySQL `mail_outbox_jobs` as SSOT |

## 4. Internal Guest Migration Callback (Java → Python) — **STATUS: PLANNED**
- **`POST /internal/v1/guest-migrate`** (127.0.0.1 only, `X-Internal-Signature` HMAC-SHA256 + `X-Internal-Timestamp` ±60s replay guard):
  - Request: `{ "device_id": "...", "target_owner": "u:alice", "migrate_guest": true, "idempotency_key": "..." }`
  - Python atomically reassigns **all 7 owner-scoped tables**: `threads`, `shares`, `assets`, `user_memory`, `user_memory_history`, `user_memory_vec`, and `user_memory_fts` (delete + re-insert owner on FTS5).
  - Idempotent: repeating `idempotency_key` returns HTTP 200 `{ "ok": true, "migrated_threads": 0 }`.

## 5. Timezone & Unified Error Envelope
- **Time**: Storage/wire format is RFC3339 UTC (`Z`); business daily boundaries (quotas, "今日发现", event dedup) use **UTC+8 (`Asia/Shanghai`)** converted to UTC `[start_utc, end_utc)`.
- **Error Envelope**:
  ```json
  {
    "code": "INVALID_STATE_TRANSITION",
    "message": "工单当前状态不允许此流转",
    "request_id": "req_..."
  }
  ```
- **Correlation**: Nginx injects `proxy_set_header X-Request-Id $request_id;` on all upstream proxy blocks.

## 6. Automated Contract Drift Gate
Run from repo root (also wired into `.github/workflows/ci.yml`):
```bash
python contracts/scripts/check_contracts_sync.py
```
Checks: `sliding_window.lua` SHA-256 parity (`contracts/` == `kaoyan-backend-java/`), required Auth/Redis contract clauses, and zero leaked domains/internal IPs inside `contracts/`.
