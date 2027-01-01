-- Single-source sliding window + daily quota check-and-consume script.
-- Shared by kaoyan-backend-java (Spring Data Redis) and kaoyan-agent (redis-py).
-- F-14 fix: uses Redis server TIME (immune to client clock skew) and skips ZADD when min_limit <= 0.
--
-- KEYS[1]: minute window ZSET key (e.g., rl:win:user:u:alice)
-- KEYS[2]: daily counter STRING key (e.g., rl:day:user:u:alice:2026-12-25)
--
-- ARGV[1]: now_ms_override (integer epoch ms for deterministic unit tests; 0 = use Redis server TIME)
-- ARGV[2]: window_ms       (integer sliding window length, e.g., 60000)
-- ARGV[3]: min_limit       (integer, 0 = unlimited)
-- ARGV[4]: day_limit       (integer, 0 = unlimited)
-- ARGV[5]: member          (unique member id for this request, e.g., req:<id>)
-- ARGV[6]: day_ttl_s       (integer seconds until next day boundary + buffer)
--
-- Returns 7-element array:
--   { allowed (1|0), reason ("ok"|"minute"|"day"),
--     min_used, min_remaining (-1 if unlimited),
--     day_used, day_remaining (-1 if unlimited),
--     retry_after_s }

local win_key   = KEYS[1]
local day_key   = KEYS[2]

local override_ms = tonumber(ARGV[1])
local now_ms = override_ms
if not now_ms or now_ms <= 0 then
    local t = redis.call('TIME')
    now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)
end

local window_ms = tonumber(ARGV[2])
local min_limit = tonumber(ARGV[3])
local day_limit = tonumber(ARGV[4])
local member    = ARGV[5]
local day_ttl_s = tonumber(ARGV[6])

local min_used = 0
if min_limit > 0 then
    local cutoff = now_ms - window_ms
    redis.call('ZREMRANGEBYSCORE', win_key, '-inf', cutoff)
    min_used = redis.call('ZCARD', win_key)
    if min_used >= min_limit then
        local oldest = redis.call('ZRANGE', win_key, 0, 0, 'WITHSCORES')
        local retry_s = 1
        if oldest and oldest[2] then
            local reset_ms = (tonumber(oldest[2]) + window_ms) - now_ms
            retry_s = math.max(1, math.ceil(reset_ms / 1000))
        end
        local day_used = tonumber(redis.call('GET', day_key) or '0')
        local day_rem = (day_limit > 0) and math.max(0, day_limit - day_used) or -1
        return {0, 'minute', min_used, 0, day_used, day_rem, retry_s}
    end
end

local day_used = tonumber(redis.call('GET', day_key) or '0')
if day_limit > 0 and day_used >= day_limit then
    local min_rem = (min_limit > 0) and math.max(0, min_limit - min_used) or -1
    local ttl = redis.call('TTL', day_key)
    if ttl == -1 then
        redis.call('EXPIRE', day_key, math.max(60, day_ttl_s))
        ttl = math.max(60, day_ttl_s)
    end
    local retry_s = (ttl and ttl > 0) and ttl or day_ttl_s
    return {0, 'day', min_used, min_rem, day_used, 0, retry_s}
end

local new_min_used = min_used
local added = 1
if min_limit > 0 then
    added = tonumber(redis.call('ZADD', win_key, now_ms, member)) or 0
    redis.call('PEXPIRE', win_key, window_ms + 5000)
    new_min_used = min_used + added
end

local new_day_used = day_used
if day_limit > 0 and added > 0 then
    new_day_used = redis.call('INCR', day_key)
    local cur_ttl = redis.call('TTL', day_key)
    if cur_ttl == -1 then
        redis.call('EXPIRE', day_key, math.max(60, day_ttl_s))
    end
end

local min_rem = (min_limit > 0) and math.max(0, min_limit - new_min_used) or -1
local day_rem = (day_limit > 0) and math.max(0, day_limit - new_day_used) or -1
return {1, 'ok', new_min_used, min_rem, new_day_used, day_rem, 0}
