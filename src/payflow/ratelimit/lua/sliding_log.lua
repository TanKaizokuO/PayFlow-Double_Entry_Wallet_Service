-- Sliding window log. KEYS[1]: ZSET of accepted requests scored in microseconds.
-- ARGV: limit, window_ms, cost, ttl_ms, random_suffix
-- Returns {allowed, remaining, retry_after_ms, reset_ms}. Rejected requests are not logged.
local limit = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local ttl_ms = tonumber(ARGV[4])
local window_us = window_ms * 1000

local time = redis.call('TIME')
local now_us = tonumber(time[1]) * 1000000 + tonumber(time[2])

redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_us - window_us)
local count = redis.call('ZCARD', KEYS[1])

local allowed = 0
local retry_after_ms = 0
if count + cost <= limit then
    local stamp = string.format('%.0f', now_us)
    for i = 1, cost do
        redis.call('ZADD', KEYS[1], now_us, stamp .. '-' .. ARGV[5] .. '-' .. i)
    end
    count = count + cost
    allowed = 1
else
    -- The request fits once this many of the oldest entries have left the window.
    local index = math.min(count, count + cost - limit) - 1
    local entry = redis.call('ZRANGE', KEYS[1], index, index, 'WITHSCORES')
    retry_after_ms = math.ceil((tonumber(entry[2]) + window_us - now_us) / 1000)
end

local reset_ms = 0
local newest = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
if newest[2] then
    reset_ms = math.ceil((tonumber(newest[2]) + window_us - now_us) / 1000)
end

redis.call('PEXPIRE', KEYS[1], ttl_ms)
return {allowed, math.max(0, limit - count), retry_after_ms, reset_ms}
