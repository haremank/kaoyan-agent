package com.kaoyan.platform.auth;

import com.kaoyan.platform.config.BizException;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Service;

import java.security.SecureRandom;
import java.time.Duration;
import java.time.Instant;
import java.util.*;
import java.util.regex.Pattern;

/**
 * Active device session management + rotating Refresh Token (HttpOnly cookie) backed by Redis.
 * F-01/F-05/F-09 hardened + Slice C refresh token rotation with replay detection.
 */
@Service
public class SessionService {
    private static final Pattern SID_RE = Pattern.compile("^[0-9a-f]{16}$");
    private static final SecureRandom RNG = new SecureRandom();
    private static final String USER_SESSIONS_PREFIX = "user_sids:";
    private static final String SESSION_PREFIX = "session:";
    private static final String REVOKED_SID_PREFIX = "auth:revoked:sid:";
    private static final String MIN_VER_PREFIX = "auth:minver:u:";
    private static final String REFRESH_PREFIX = "refresh:";
    private static final long USED_TOMBSTONE_MAX_S = 86_400L; // 24h replay-detection window (caps 96MB noeviction Redis)
    private static final long GRACE_WINDOW_MS = 10_000L;       // 10s multi-tab idempotent grace window (BS-01)

    private static final DefaultRedisScript<List> CREATE_SESSION_LUA = new DefaultRedisScript<>("""
            local idx_key = KEYS[1]
            local sid_prefix = KEYS[2]
            local rev_prefix = KEYS[3]
            local rt_key = KEYS[4]
            local new_sid = ARGV[1]
            local max_sessions = tonumber(ARGV[2])
            local refresh_ttl = tonumber(ARGV[3])
            local access_ttl = tonumber(ARGV[4])
            local user_id = ARGV[5]
            local username = ARGV[6]
            local ua = ARGV[7]
            local ip = ARGV[8]
            local now_iso = ARGV[9]
            local new_rt = ARGV[10]

            local t = redis.call('TIME')
            local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)
            local cutoff_ms = now_ms - (refresh_ttl * 1000)

            redis.call('ZREMRANGEBYSCORE', idx_key, '-inf', cutoff_ms)
            local existing = redis.call('ZRANGE', idx_key, 0, -1)
            local alive = {}
            for _, s in ipairs(existing) do
                if redis.call('EXISTS', sid_prefix .. s) == 1 then
                    table.insert(alive, s)
                else
                    redis.call('ZREM', idx_key, s)
                end
            end

            local kicked = {}
            local overflow = (#alive - max_sessions) + 1
            if overflow > 0 then
                for i = 1, overflow do
                    local old_sid = alive[i]
                    local old_rt = redis.call('HGET', sid_prefix .. old_sid, 'rt_cur')
                    if old_rt then
                        redis.call('DEL', 'refresh:' .. old_rt)
                    end
                    redis.call('DEL', sid_prefix .. old_sid)
                    redis.call('ZREM', idx_key, old_sid)
                    redis.call('SET', rev_prefix .. old_sid, '1', 'EX', access_ttl)
                    table.insert(kicked, old_sid)
                end
            end

            local s_key = sid_prefix .. new_sid
            redis.call('HSET', s_key,
                'sid', new_sid,
                'username', username,
                'ua', ua,
                'ip', ip,
                'created_at', now_iso,
                'last_seen_at', now_iso,
                'rt_cur', new_rt
            )
            redis.call('EXPIRE', s_key, refresh_ttl)
            redis.call('SET', rt_key, user_id .. ':' .. new_sid, 'EX', refresh_ttl)
            redis.call('ZADD', idx_key, now_ms, new_sid)
            redis.call('EXPIRE', idx_key, refresh_ttl)
            return kicked
            """, List.class);

    private static final DefaultRedisScript<List> ROTATE_REFRESH_LUA = new DefaultRedisScript<>("""
            local old_key = KEYS[1]
            local new_key = KEYS[2]
            local old_rt = ARGV[1]
            local new_rt = ARGV[2]
            local refresh_ttl = tonumber(ARGV[3])
            local access_ttl = tonumber(ARGV[4])
            local now_iso = ARGV[5]
            local used_ttl = tonumber(ARGV[6])
            local grace_ms = tonumber(ARGV[7])

            local t = redis.call('TIME')
            local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)

            local val = redis.call('GET', old_key)
            if not val then
                return {'MISSING'}
            end

            local is_used = string.sub(val, 1, 5) == 'USED:'
            if is_used then
                -- Format: USED:{uid}:{sid}:{grace_new_rt}:{ts_ms} (or legacy USED:{uid}:{sid})
                local rest = string.sub(val, 6)
                local p1 = string.find(rest, ':', 1, true)
                if not p1 then
                    return {'MISSING'}
                end
                local uid = string.sub(rest, 1, p1 - 1)
                local after_uid = string.sub(rest, p1 + 1)
                local p2 = string.find(after_uid, ':', 1, true)
                local sid = p2 and string.sub(after_uid, 1, p2 - 1) or after_uid
                local s_key = 'session:' .. uid .. ':' .. sid
                local idx_key = 'user_sids:' .. uid
                local rev_key = 'auth:revoked:sid:' .. uid .. ':' .. sid
                local cur = redis.call('HGET', s_key, 'rt_cur')

                if p2 and cur then
                    local after_sid = string.sub(after_uid, p2 + 1)
                    local p3 = string.find(after_sid, ':', 1, true)
                    if p3 then
                        local grace_rt = string.sub(after_sid, 1, p3 - 1)
                        local ts_ms = tonumber(string.sub(after_sid, p3 + 1))
                        if ts_ms and now_ms >= ts_ms and (now_ms - ts_ms) <= grace_ms and cur == grace_rt then
                            return {'GRACE', uid, sid, grace_rt}
                        end
                    end
                end

                if cur then
                    redis.call('DEL', 'refresh:' .. cur)
                end
                redis.call('DEL', s_key)
                redis.call('ZREM', idx_key, sid)
                redis.call('SET', rev_key, '1', 'EX', access_ttl)
                return {'REUSED', uid, sid}
            end

            local sep = string.find(val, ':', 1, true)
            if not sep then
                redis.call('DEL', old_key)
                return {'MISSING'}
            end
            local uid = string.sub(val, 1, sep - 1)
            local sid = string.sub(val, sep + 1)
            local s_key = 'session:' .. uid .. ':' .. sid
            local idx_key = 'user_sids:' .. uid
            local rev_key = 'auth:revoked:sid:' .. uid .. ':' .. sid

            local cur = redis.call('HGET', s_key, 'rt_cur')
            if (not cur) or (cur ~= old_rt) then
                if cur then
                    redis.call('DEL', 'refresh:' .. cur)
                end
                redis.call('DEL', s_key)
                redis.call('ZREM', idx_key, sid)
                redis.call('SET', rev_key, '1', 'EX', access_ttl)
                return {'REUSED', uid, sid}
            end

            redis.call('SET', old_key, 'USED:' .. val .. ':' .. new_rt .. ':' .. tostring(now_ms), 'EX', used_ttl)
            redis.call('SET', new_key, val, 'EX', refresh_ttl)
            redis.call('HSET', s_key, 'rt_cur', new_rt, 'last_seen_at', now_iso)
            redis.call('EXPIRE', s_key, refresh_ttl)
            redis.call('ZADD', idx_key, now_ms, sid)
            redis.call('EXPIRE', idx_key, refresh_ttl)
            return {'OK', uid, sid, new_rt}
            """, List.class);

    private final StringRedisTemplate redis;
    private final long refreshTtlSeconds;
    private final long accessTtlSeconds;
    private final int maxConcurrentSessions;

    public record CreatedSession(String sessionId, String refreshToken) {}
    public record RotatedRefresh(long userId, String sessionId, String newRefreshToken) {}

    public SessionService(
            StringRedisTemplate redis,
            @Value("${kaoyan.auth.refresh-ttl-seconds:2592000}") long refreshTtlSeconds,
            @Value("${kaoyan.auth.access-ttl-seconds:900}") long accessTtlSeconds,
            @Value("${kaoyan.auth.max-concurrent-sessions:3}") int maxConcurrentSessions) {
        this.redis = redis;
        this.refreshTtlSeconds = refreshTtlSeconds;
        this.accessTtlSeconds = accessTtlSeconds;
        this.maxConcurrentSessions = Math.max(1, maxConcurrentSessions);
    }

    public long getRefreshTtlSeconds() {
        return refreshTtlSeconds;
    }

    /**
     * F-R4-07: creates session hash, refresh token, ZSET index, and overflow eviction atomically
     * in one Redis Lua call using Redis server TIME (zero orphaned refresh tokens possible).
     */
    public CreatedSession createSessionWithRefresh(long userId, String username, String userAgent, String clientIp) {
        String sid = UUID.randomUUID().toString().replace("-", "").substring(0, 16);
        byte[] raw = new byte[32];
        RNG.nextBytes(raw);
        String rt = Base64.getUrlEncoder().withoutPadding().encodeToString(raw);
        String idxKey = USER_SESSIONS_PREFIX + userId;
        String sidPrefix = SESSION_PREFIX + userId + ":";
        String revPrefix = REVOKED_SID_PREFIX + userId + ":";
        String rtKey = REFRESH_PREFIX + rt;
        String ua = userAgent == null ? "" : userAgent.substring(0, Math.min(180, userAgent.length()));
        String ip = clientIp == null ? "" : clientIp.substring(0, Math.min(64, clientIp.length()));
        String nowIso = Instant.now().toString();

        redis.execute(
                CREATE_SESSION_LUA,
                List.of(idxKey, sidPrefix, revPrefix, rtKey),
                sid,
                String.valueOf(maxConcurrentSessions),
                String.valueOf(refreshTtlSeconds),
                String.valueOf(accessTtlSeconds),
                String.valueOf(userId),
                username,
                ua,
                ip,
                nowIso,
                rt
        );
        return new CreatedSession(sid, rt);
    }

    public String createSession(long userId, String username, String userAgent, String clientIp) {
        return createSessionWithRefresh(userId, username, userAgent, clientIp).sessionId();
    }

    public String issueRefreshToken(long userId, String sid) {
        byte[] raw = new byte[32];
        RNG.nextBytes(raw);
        String rt = Base64.getUrlEncoder().withoutPadding().encodeToString(raw);
        redis.opsForValue().set(REFRESH_PREFIX + rt, userId + ":" + sid, Duration.ofSeconds(refreshTtlSeconds));
        redis.opsForHash().put(SESSION_PREFIX + userId + ":" + sid, "rt_cur", rt);
        return rt;
    }

    /**
     * Rotates refresh token atomically via Lua script using Redis server TIME:
     * marks the previous token USED:{uid}:{sid}:{new_rt}:{ts_ms} with 10s multi-tab grace window
     * and 7d replay-detection tombstone.
     */
    public RotatedRefresh rotateRefreshToken(String oldRt) {
        if (oldRt == null || oldRt.length() < 20 || oldRt.length() > 128) {
            throw new BizException(HttpStatus.UNAUTHORIZED, "INVALID_REFRESH", "刷新凭证无效，请重新登录");
        }
        byte[] raw = new byte[32];
        RNG.nextBytes(raw);
        String newRt = Base64.getUrlEncoder().withoutPadding().encodeToString(raw);
        long usedTtl = Math.min(refreshTtlSeconds, USED_TOMBSTONE_MAX_S);
        @SuppressWarnings("unchecked")
        List<Object> res = redis.execute(
                ROTATE_REFRESH_LUA,
                List.of(REFRESH_PREFIX + oldRt, REFRESH_PREFIX + newRt),
                oldRt,
                newRt,
                String.valueOf(refreshTtlSeconds),
                String.valueOf(accessTtlSeconds),
                Instant.now().toString(),
                String.valueOf(usedTtl),
                String.valueOf(GRACE_WINDOW_MS)
        );
        if (res == null || res.isEmpty()) {
            throw new BizException(HttpStatus.UNAUTHORIZED, "INVALID_REFRESH", "登录已过期，请重新登录");
        }
        String status = String.valueOf(res.get(0));
        if ("REUSED".equals(status)) {
            throw new BizException(HttpStatus.UNAUTHORIZED, "REFRESH_REUSED", "检测到异常会话复用，已强制下线");
        }
        if ((!"OK".equals(status) && !"GRACE".equals(status)) || res.size() < 4) {
            throw new BizException(HttpStatus.UNAUTHORIZED, "INVALID_REFRESH", "登录已过期，请重新登录");
        }
        long userId = Long.parseLong(String.valueOf(res.get(1)));
        String sid = String.valueOf(res.get(2));
        String returnedRt = String.valueOf(res.get(3));
        return new RotatedRefresh(userId, sid, returnedRt);
    }

    /**
     * Best-effort logout revocation using refresh cookie when access JWT is missing/expired (BS-08).
     */
    public void revokeByRefreshToken(String rt) {
        if (rt == null || rt.length() < 20 || rt.length() > 128) return;
        String val = redis.opsForValue().get(REFRESH_PREFIX + rt);
        if (val == null || val.startsWith("USED:")) return;
        String[] parts = val.split(":");
        if (parts.length < 2) return;
        try {
            long uid = Long.parseLong(parts[0]);
            String sid = parts[1];
            revokeSessionOwned(uid, sid);
        } catch (Exception ignored) {
            // session already gone
        }
    }

    public List<Map<String, Object>> listSessions(long userId, String currentSid) {
        String idxKey = USER_SESSIONS_PREFIX + userId;
        Set<String> sids = redis.opsForZSet().reverseRange(idxKey, 0, 20);
        if (sids == null || sids.isEmpty()) return List.of();
        List<Map<String, Object>> result = new ArrayList<>();
        for (String sid : sids) {
            Map<Object, Object> entries = redis.opsForHash().entries(SESSION_PREFIX + userId + ":" + sid);
            if (entries == null || entries.isEmpty()) {
                redis.opsForZSet().remove(idxKey, sid);
                continue;
            }
            Map<String, Object> row = new LinkedHashMap<>();
            entries.forEach((k, v) -> {
                String ks = String.valueOf(k);
                if (!"rt_cur".equals(ks)) row.put(ks, v);
            });
            row.put("current", sid.equals(currentSid));
            result.add(row);
        }
        return result;
    }

    public void revokeSessionOwned(long userId, String sid) {
        if (sid == null || !SID_RE.matcher(sid).matches()) {
            throw new BizException(HttpStatus.NOT_FOUND, "SESSION_NOT_FOUND", "设备会话不存在");
        }
        String sKey = SESSION_PREFIX + userId + ":" + sid;
        Object curRt = redis.opsForHash().get(sKey, "rt_cur");
        if (curRt != null) {
            redis.delete(REFRESH_PREFIX + curRt);
        }
        Boolean deleted = redis.delete(sKey);
        Long removed = redis.opsForZSet().remove(USER_SESSIONS_PREFIX + userId, sid);
        if (!Boolean.TRUE.equals(deleted) && (removed == null || removed <= 0L)) {
            throw new BizException(HttpStatus.NOT_FOUND, "SESSION_NOT_FOUND", "设备会话不存在或无权操作");
        }
        redis.opsForValue().set(REVOKED_SID_PREFIX + userId + ":" + sid, "1", Duration.ofSeconds(accessTtlSeconds));
    }

    public void revokeAllSessions(long userId, String username, int newTokenVersion) {
        String idxKey = USER_SESSIONS_PREFIX + userId;
        Set<String> sids = redis.opsForZSet().range(idxKey, 0, -1);
        if (sids != null) {
            for (String sid : sids) {
                String sKey = SESSION_PREFIX + userId + ":" + sid;
                Object curRt = redis.opsForHash().get(sKey, "rt_cur");
                if (curRt != null) redis.delete(REFRESH_PREFIX + curRt);
                redis.delete(sKey);
                redis.opsForValue().set(REVOKED_SID_PREFIX + userId + ":" + sid, "1", Duration.ofSeconds(accessTtlSeconds));
            }
        }
        redis.delete(idxKey);
        redis.opsForValue().set(MIN_VER_PREFIX + username.toLowerCase(),
                String.valueOf(newTokenVersion), Duration.ofSeconds(accessTtlSeconds));
    }

    public boolean isRevoked(long userId, String sid, String subject, String role, int tokenVersion) {
        boolean isPrivileged = "OPS".equals(role) || "SUPER_ADMIN".equals(role);
        try {
            if (sid != null && Boolean.TRUE.equals(redis.hasKey(REVOKED_SID_PREFIX + userId + ":" + sid))) {
                return true;
            }
            if (subject != null && subject.startsWith("u:")) {
                String uname = subject.substring(2).toLowerCase();
                String minVerStr = redis.opsForValue().get(MIN_VER_PREFIX + uname);
                if (minVerStr != null && tokenVersion < Integer.parseInt(minVerStr)) {
                    return true;
                }
            }
            return false;
        } catch (Exception e) {
            return isPrivileged;
        }
    }
}
