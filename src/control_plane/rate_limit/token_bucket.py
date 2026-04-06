"""
Redis Lua 原子令牌桶限流器
"""
from __future__ import annotations

import time

import redis.asyncio as aioredis

# Lua 脚本：原子性令牌桶算法
# 参数：KEYS[1]=bucket_key, ARGV[1]=capacity, ARGV[2]=refill_rate(per_sec), ARGV[3]=tokens_requested, ARGV[4]=now
_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local requested = tonumber(ARGV[3])
local now = tonumber(ARGV[4])

local data = redis.call('HMGET', key, 'tokens', 'last_refill')
local tokens = tonumber(data[1])
local last_refill = tonumber(data[2])

if tokens == nil then
    tokens = capacity
    last_refill = now
end

-- 根据时间差补充令牌
local elapsed = math.max(0, now - last_refill)
local new_tokens = math.min(capacity, tokens + elapsed * refill_rate)

if new_tokens < requested then
    -- 令牌不足，更新状态但不消费
    redis.call('HMSET', key, 'tokens', new_tokens, 'last_refill', now)
    redis.call('EXPIRE', key, 3600)
    return 0
end

-- 消费令牌
new_tokens = new_tokens - requested
redis.call('HMSET', key, 'tokens', new_tokens, 'last_refill', now)
redis.call('EXPIRE', key, 3600)
return 1
"""


class TokenBucketRateLimiter:
    """
    Redis 令牌桶限流器 — Lua 脚本保证原子性（SEC-BRUTE:FIX）

    用法：
        limiter = TokenBucketRateLimiter(redis_client, capacity=60, refill_rate=1.0)
        allowed = await limiter.is_allowed("user:123")
    """

    def __init__(
        self,
        redis_client: aioredis.Redis,
        capacity: int = 60,
        refill_rate: float = 1.0,
    ):
        self._redis = redis_client
        self._capacity = capacity
        self._refill_rate = refill_rate
        self._script = self._redis.register_script(_TOKEN_BUCKET_LUA)

    async def is_allowed(self, key: str, tokens_requested: int = 1) -> bool:
        """
        检查请求是否允许通过。
        key: 限流维度标识（如 user_id、ip_address）
        """
        now = time.time()
        result = await self._script(
            keys=[f"rate_limit:{key}"],
            args=[self._capacity, self._refill_rate, tokens_requested, now],
        )
        return bool(result)
