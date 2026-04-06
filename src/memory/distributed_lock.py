"""
Redis 分布式锁 — TTL=30s + 自动续期，保护并发访问
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
import structlog

logger = structlog.get_logger(__name__)

_LOCK_TTL_SECONDS = 30
_RETRY_INTERVAL = 0.1
# 续期间隔：每 TTL/3 秒续期一次，确保即使单次续期失败仍有余量
_RENEW_INTERVAL_FACTOR = 3


class RedisDistributedLock:
    """
    基于 Redis SET NX EX 的分布式互斥锁。

    特性：
    - TTL=30s 防止持锁进程崩溃后永久锁定
    - 只有锁的持有者才能释放（通过 lock_value 验证）
    - 支持 async context manager 自动释放
    """

    def __init__(self, redis_client: aioredis.Redis, ttl: int = _LOCK_TTL_SECONDS):
        self._redis = redis_client
        self._ttl = ttl

    @asynccontextmanager
    async def acquire(self, lock_name: str, timeout: float = 10.0):
        """
        获取分布式锁（上下文管理器）。

        用法：
            async with lock.acquire("rebuild_graph"):
                await rebuild_graph()
        """
        lock_key = f"lock:{lock_name}"
        lock_value = str(uuid.uuid4())
        acquired = False

        deadline = asyncio.get_event_loop().time() + timeout

        while asyncio.get_event_loop().time() < deadline:
            acquired = await self._redis.set(
                lock_key,
                lock_value,
                nx=True,     # 仅当键不存在时设置
                ex=self._ttl,
            )
            if acquired:
                break
            await asyncio.sleep(_RETRY_INTERVAL)

        if not acquired:
            raise TimeoutError(f"无法获取分布式锁: {lock_name}（超时 {timeout}s）")

        logger.debug("distributed_lock.acquired", lock=lock_name)

        stop_event = asyncio.Event()
        renew_task = asyncio.create_task(
            self._renew_lock(lock_key, lock_value, stop_event)
        )

        try:
            yield
        finally:
            stop_event.set()
            renew_task.cancel()
            try:
                await renew_task
            except asyncio.CancelledError:
                pass
            # 只有持有者才能释放锁（Lua 脚本保证原子性）
            await self._release(lock_key, lock_value)
            logger.debug("distributed_lock.released", lock=lock_name)

    async def _renew_lock(self, lock_key: str, lock_value: str, stop: asyncio.Event) -> None:
        """后台续期：每 TTL/3 秒续期一次，直到 stop 被触发。"""
        interval = self._ttl / _RENEW_INTERVAL_FACTOR
        _lua = """
        if redis.call("get", KEYS[1]) == ARGV[1] then
            return redis.call("expire", KEYS[1], ARGV[2])
        else
            return 0
        end
        """
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                break
            try:
                result = await self._redis.eval(_lua, 1, lock_key, lock_value, self._ttl)
                if not result:
                    logger.warning("distributed_lock.renew_lost", lock=lock_key)
                    break
                logger.debug("distributed_lock.renewed", lock=lock_key)
            except Exception as e:
                logger.warning("distributed_lock.renew_error", lock=lock_key, error=str(e))
                break

    async def _release(self, lock_key: str, lock_value: str) -> None:
        """原子性释放：仅持有者可释放"""
        lua_script = """
        if redis.call("get", KEYS[1]) == ARGV[1] then
            return redis.call("del", KEYS[1])
        else
            return 0
        end
        """
        await self._redis.eval(lua_script, 1, lock_key, lock_value)
