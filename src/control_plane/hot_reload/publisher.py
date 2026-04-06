"""
Redis Pub/Sub 事件发布 — 触发蓝绿切换
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as aioredis
import structlog

logger = structlog.get_logger(__name__)

_CHANNEL = "agents:hot_reload"


class HotReloadPublisher:
    """向所有实例广播热更新事件"""

    def __init__(self, redis_client: aioredis.Redis):
        self._redis = redis_client

    async def publish_agent_update(self, agent_name: str, new_version: int) -> None:
        payload = {
            "event": "agent_updated",
            "agent_name": agent_name,
            "new_version": new_version,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        count = await self._redis.publish(_CHANNEL, json.dumps(payload))
        logger.info("hot_reload.published", agent_name=agent_name, subscribers=count)

    async def publish_skill_update(self, skill_name: str, new_version: int) -> None:
        payload = {
            "event": "skill_updated",
            "skill_name": skill_name,
            "new_version": new_version,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._redis.publish(_CHANNEL, json.dumps(payload))

    async def publish_graph_rebuild(self) -> None:
        """触发全量图重编译"""
        payload = {
            "event": "graph_rebuild",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        await self._redis.publish(_CHANNEL, json.dumps(payload))
