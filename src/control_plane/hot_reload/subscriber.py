"""
蓝绿切换监听器 — asyncio Task 后台运行
"""
from __future__ import annotations

import asyncio
import json
from typing import Callable

import redis.asyncio as aioredis
import structlog

logger = structlog.get_logger(__name__)

_CHANNEL = "agents:hot_reload"


class HotReloadSubscriber:
    """
    监听 Redis Pub/Sub 热更新事件，触发回调函数重新编译图。
    在 main.py lifespan 中作为后台 Task 运行。
    """

    def __init__(self, redis_client: aioredis.Redis):
        self._redis = redis_client
        self._handlers: dict[str, list[Callable]] = {}
        self._task: asyncio.Task | None = None

    def on(self, event: str, handler: Callable) -> None:
        """注册事件处理器"""
        self._handlers.setdefault(event, []).append(handler)

    async def start(self) -> None:
        """启动后台监听 Task"""
        self._task = asyncio.create_task(self._listen(), name="hot_reload_subscriber")
        logger.info("hot_reload.subscriber.started")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("hot_reload.subscriber.stopped")

    async def _listen(self) -> None:
        """监听 Redis Pub/Sub，断线后自动重连（指数退避，最长 30s）"""
        retry_delay = 1.0

        while True:
            pubsub = self._redis.pubsub()
            try:
                await pubsub.subscribe(_CHANNEL)
                retry_delay = 1.0   # 连接成功后重置退避时间
                logger.info("hot_reload.subscriber.listening", channel=_CHANNEL)

                async for message in pubsub.listen():
                    if message["type"] != "message":
                        continue
                    try:
                        payload = json.loads(message["data"])
                        event = payload.get("event", "")
                        handlers = self._handlers.get(event, [])
                        for handler in handlers:
                            try:
                                if asyncio.iscoroutinefunction(handler):
                                    await handler(payload)
                                else:
                                    handler(payload)
                            except Exception as e:
                                logger.error("hot_reload.handler_error", event=event, error=str(e))
                    except Exception as e:
                        logger.error("hot_reload.parse_error", error=str(e))

            except asyncio.CancelledError:
                await pubsub.unsubscribe(_CHANNEL)
                raise
            except Exception as e:
                logger.warning(
                    "hot_reload.subscriber.disconnected",
                    error=str(e),
                    retry_in=retry_delay,
                )
                try:
                    await pubsub.unsubscribe(_CHANNEL)
                except Exception:
                    pass
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 30.0)   # 指数退避，上限 30s
