"""
FailoverCheckpointer — Postgres 主 + Redis 备用 Checkpointer
"""
from __future__ import annotations

import structlog

logger = structlog.get_logger(__name__)

# 连续失败次数阈值
_FAILOVER_THRESHOLD = 3
# Redis 备用 TTL（24小时）
_REDIS_TTL_SECONDS = 86400


class FailoverCheckpointer:
    """
    故障转移 Checkpointer：
    - 主：PostgreSQL（langgraph-checkpoint-postgres）
    - 备：Redis（langgraph-checkpoint-redis，TTL=24h）

    当 Postgres 连续 3 次失败后自动切换到 Redis 备用。
    状态持久化延迟目标：Δt ≤ 50ms
    """

    def __init__(self, pg_conn_string: str, redis_url: str):
        self._pg_conn_string = pg_conn_string
        self._redis_url = redis_url
        self._failure_count = 0
        self._using_redis = False
        self._pg_checkpointer = None
        self._redis_checkpointer = None

    async def initialize(self) -> None:
        """初始化两个 Checkpointer"""
        try:
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
            self._pg_checkpointer = await AsyncPostgresSaver.from_conn_string(
                self._pg_conn_string
            )
            await self._pg_checkpointer.setup()
            logger.info("checkpointer.postgres.initialized")
        except Exception as e:
            logger.warning("checkpointer.postgres.init_failed", error=str(e))

        try:
            from langgraph.checkpoint.redis.aio import AsyncRedisSaver
            self._redis_checkpointer = AsyncRedisSaver.from_conn_string(
                self._redis_url
            )
            await self._redis_checkpointer.setup()
            logger.info("checkpointer.redis.initialized")
        except Exception as e:
            logger.warning("checkpointer.redis.init_failed", error=str(e))

    def get_active(self):
        """获取当前活跃的 Checkpointer"""
        if self._using_redis and self._redis_checkpointer:
            return self._redis_checkpointer
        if self._pg_checkpointer:
            return self._pg_checkpointer
        return self._redis_checkpointer

    def record_failure(self) -> None:
        self._failure_count += 1
        if self._failure_count >= _FAILOVER_THRESHOLD and not self._using_redis:
            logger.warning(
                "checkpointer.failover",
                from_="postgres",
                to="redis",
                failures=self._failure_count,
            )
            self._using_redis = True

    def record_success(self) -> None:
        self._failure_count = 0
        if self._using_redis:
            logger.info("checkpointer.recovered", to="postgres")
            self._using_redis = False
