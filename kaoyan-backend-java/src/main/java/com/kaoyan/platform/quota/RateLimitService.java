package com.kaoyan.platform.quota;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.core.script.DefaultRedisScript;
import org.springframework.stereotype.Service;

import java.time.Duration;
import java.time.LocalDate;
import java.time.LocalTime;
import java.time.ZoneId;
import java.time.ZonedDateTime;
import java.util.List;
import java.util.UUID;

@Service
public class RateLimitService {
    private static final Logger log = LoggerFactory.getLogger(RateLimitService.class);
    private static final ZoneId TZ_CN = ZoneId.of("Asia/Shanghai");

    private final StringRedisTemplate redis;
    @SuppressWarnings("rawtypes")
    private final DefaultRedisScript<List> slidingWindowScript;
    private final boolean defaultFailOpen;

    public record RateDecision(
            boolean allowed,
            String reason,
            long minUsed,
            long minRemaining,
            long dayUsed,
            long dayRemaining,
            long retryAfterSeconds
    ) {}

    public RateLimitService(
            @Qualifier("rateLimitRedisTemplate") StringRedisTemplate redis,
            @Qualifier("slidingWindowScript") @SuppressWarnings("rawtypes") DefaultRedisScript<List> slidingWindowScript,
            @Value("${kaoyan.rate-limit.fail-open:true}") boolean defaultFailOpen) {
        this.redis = redis;
        this.slidingWindowScript = slidingWindowScript;
        this.defaultFailOpen = defaultFailOpen;
    }

    public RateDecision checkAndConsume(String scope, String id, int minLimit, int dayLimit) {
        return checkAndConsume(scope, id, minLimit, dayLimit, defaultFailOpen);
    }

    public RateDecision checkAndConsume(String scope, String id, int minLimit, int dayLimit, boolean failOpen) {
        ZonedDateTime nowCn = ZonedDateTime.now(TZ_CN);
        String ymd = nowCn.toLocalDate().toString();
        long dayTtlS = "auth_login_user".equals(scope)
                ? 3600L
                : secondsUntilNextMidnight(nowCn) + 60;
        String winKey = "rl:win:" + scope + ":" + id;
        String dayKey = "rl:day:" + scope + ":" + id + ":" + ymd;
        String member = nowCn.toInstant().toEpochMilli() + ":" + UUID.randomUUID().toString().substring(0, 8);

        try {
            // Pass 0 for now_ms_override so Lua uses Redis server TIME (zero client clock skew).
            @SuppressWarnings("unchecked")
            List<Object> res = redis.execute(
                    slidingWindowScript,
                    List.of(winKey, dayKey),
                    "0",
                    "60000",
                    String.valueOf(minLimit),
                    String.valueOf(dayLimit),
                    member,
                    String.valueOf(dayTtlS)
            );
            if (res == null || res.size() < 7) {
                return failOpen
                        ? new RateDecision(true, "fallback_empty", 0, -1, 0, -1, 0)
                        : new RateDecision(false, "redis_error", 0, 0, 0, 0, 5);
            }
            boolean allowed = toLong(res.get(0)) == 1L;
            return new RateDecision(
                    allowed,
                    String.valueOf(res.get(1)),
                    toLong(res.get(2)),
                    toLong(res.get(3)),
                    toLong(res.get(4)),
                    toLong(res.get(5)),
                    toLong(res.get(6))
            );
        } catch (Exception e) {
            log.warn("Redis Lua rate limit unavailable scope={} failOpen={}: {}", scope, failOpen, e.getMessage());
            return failOpen
                    ? new RateDecision(true, "fail_open", 0, -1, 0, -1, 0)
                    : new RateDecision(false, "redis_unavailable", 0, 0, 0, 0, 5);
        }
    }

    public long currentDayUsed(String scope, String id) {
        String ymd = LocalDate.now(TZ_CN).toString();
        try {
            String v = redis.opsForValue().get("rl:day:" + scope + ":" + id + ":" + ymd);
            return v == null ? 0L : Long.parseLong(v);
        } catch (Exception e) {
            return 0L;
        }
    }

    private static long secondsUntilNextMidnight(ZonedDateTime nowCn) {
        ZonedDateTime next = nowCn.toLocalDate().plusDays(1).atTime(LocalTime.MIDNIGHT).atZone(TZ_CN);
        return Math.max(60L, Duration.between(nowCn, next).getSeconds());
    }

    private static long toLong(Object v) {
        if (v instanceof Number n) return n.longValue();
        if (v == null) return 0L;
        return Long.parseLong(String.valueOf(v));
    }
}
