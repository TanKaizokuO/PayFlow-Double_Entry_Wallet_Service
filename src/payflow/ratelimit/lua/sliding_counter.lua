-- Sliding window counter: previous and current fixed windows, weighted.
-- KEYS[1]: hash {win, cur, prev}. ARGV: limit, window_ms, cost, ttl_ms
-- Returns {allowed, remaining, retry_after_ms, reset_ms}.
local limit = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local ttl_ms = tonumber(ARGV[4])

local time = redis.call('TIME')
local now_ms = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local win = math.floor(now_ms / window_ms)
local elapsed = now_ms - win * window_ms

local data = redis.call('HMGET', KEYS[1], 'win', 'cur', 'prev')
local stored = tonumber(data[1])
local cur = 0
local prev = 0
if stored == win then
    cur = tonumber(data[2])
    prev = tonumber(data[3])
elseif stored == win - 1 then
    prev = tonumber(data[2])
end

local estimate = prev * (window_ms - elapsed) / window_ms + cur
local allowed = 0
local retry_after_ms = 0
if estimate + cost <= limit then
    cur = cur + cost
    estimate = estimate + cost
    allowed = 1
elseif cur + cost <= limit and prev > 0 then
    -- Wait until the previous window's weight has decayed enough.
    local target = window_ms * (1 - (limit - cost - cur) / prev)
    retry_after_ms = math.max(1, math.ceil(target - elapsed))
else
    -- Wait for rotation, then for the current count (by then "previous") to decay.
    local extra = 0
    if cur > 0 then
        extra = math.max(0, window_ms * (1 - (limit - cost) / cur))
    end
    retry_after_ms = math.ceil(window_ms - elapsed + extra)
end

local reset_ms = window_ms - elapsed
if cur > 0 then
    reset_ms = reset_ms + window_ms
end

redis.call('HSET', KEYS[1], 'win', win, 'cur', cur, 'prev', prev)
redis.call('PEXPIRE', KEYS[1], ttl_ms)
return {allowed, math.max(0, math.floor(limit - estimate)), retry_after_ms, reset_ms}
