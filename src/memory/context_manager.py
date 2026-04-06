"""
ContextManager — 记忆上下文协调器，在图执行前预加载相关记忆
"""
from __future__ import annotations

import structlog

from src.graph.state import GraphState

logger = structlog.get_logger(__name__)


class ContextManager:
    """
    上下文协调器：
    在每次图调用前，从 pgvector 召回相关记忆注入到 state。
    """

    async def preload_memory(self, state: GraphState) -> GraphState:
        """
        预加载记忆：
        1. 从用户输入生成查询向量
        2. pgvector 相似度检索 top-5
        3. 注入到 state.memory_context
        """
        user_id = state.get("user_id", "")
        user_input = state.get("user_input", "")

        if not user_id or not user_input:
            return state

        try:
            from src.memory.pgvector_store import PGVectorMemoryStore
            from src.db.session import AsyncSessionLocal

            async with AsyncSessionLocal() as db:
                store = PGVectorMemoryStore()
                memories = await store.search(
                    db=db,
                    user_id=user_id,
                    query=user_input,
                    top_k=5,
                )

            if memories:
                logger.debug("context_manager.memories_loaded", count=len(memories))
                return {**state, "memory_context": memories}

        except Exception as e:
            logger.warning("context_manager.preload_failed", error=str(e))

        return state
