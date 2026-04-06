"""
PGVector 长期记忆存储 — write/search/cluster_dedupe
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from collections import OrderedDict
from typing import Any, Optional

import structlog
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.models.memory import LongTermMemory

logger = structlog.get_logger(__name__)

# 模块级 embedding 缓存：避免 Memory Race 三分支对同一 query 重复调用 embedding API
# key=text, value=vector；最多缓存 256 条，超出时淘汰最早的
_EMBED_CACHE_MAXSIZE = 256
_embed_cache: OrderedDict[str, list[float]] = OrderedDict()


class PGVectorMemoryStore:
    """
    PostgreSQL + pgvector 长期记忆存储。

    功能：
    - write: 写入带向量的记忆条目
    - search: 余弦相似度检索
    - cluster_dedupe: 聚类去重（合并高相似度记忆）
    """

    def __init__(self):
        self._dim = settings.memory_embedding_dim
        self._probes = settings.memory_search_probes

    async def write(
        self,
        db: AsyncSession,
        user_id: str,
        content: str,
        memory_type: str = "context",
        importance_score: float = 0.5,
        source_thread_id: str | None = None,
        source_agent: str | None = None,
        expires_at: datetime | None = None,
    ) -> LongTermMemory:
        """写入记忆并生成嵌入向量"""
        embedding = await self._embed(content)

        memory = LongTermMemory(
            user_id=uuid.UUID(user_id),
            content=content,
            embedding=embedding,
            memory_type=memory_type,
            importance_score=importance_score,
            source_thread_id=source_thread_id,
            source_agent=source_agent,
            expires_at=expires_at,
        )
        db.add(memory)
        await db.flush()
        logger.debug("memory.written", user_id=user_id, type=memory_type, source_agent=source_agent)
        return memory

    async def search(
        self,
        db: AsyncSession,
        user_id: str,
        query: str,
        top_k: int = 5,
        memory_type: Optional[str] = None,
        min_similarity: float = 0.5,
        source_agent: Optional[str] = None,
        created_after: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """
        余弦相似度检索（使用 IVFFlat 索引）。

        新增参数：
          source_agent:  按写入 Agent 过滤（Memory Race Branch 3 跨 Agent 检索）
          created_after: 时间下界过滤（Memory Race Branch 1 近期局部记忆）
        """
        query_embedding = await self._embed(query)

        if query_embedding is None:
            return []

        await db.execute(
            text(f"SET LOCAL ivfflat.probes = {self._probes}")
        )

        now = datetime.now(timezone.utc)
        stmt = (
            select(
                LongTermMemory,
                (1 - LongTermMemory.embedding.cosine_distance(query_embedding)).label("similarity"),
            )
            .where(
                LongTermMemory.user_id == uuid.UUID(user_id),
                LongTermMemory.is_archived == False,  # noqa: E712
                # 过滤已过期记忆：expires_at 为 NULL（永不过期）或尚未到期
                (LongTermMemory.expires_at.is_(None) | (LongTermMemory.expires_at > now)),
            )
            .order_by(LongTermMemory.embedding.cosine_distance(query_embedding))
            .limit(top_k)
        )

        if memory_type:
            stmt = stmt.where(LongTermMemory.memory_type == memory_type)
        if source_agent:
            # SEC-IDOR:FIX — 验证 source_agent 是已知 Agent，防止枚举探测
            # user_id 过滤已保证数据隔离，此处额外防止信息泄露
            try:
                from src.graph.builder import get_active_configs
                known_agents = set(get_active_configs().keys())
                if known_agents and source_agent not in known_agents:
                    logger.warning(
                        "memory.search_unknown_source_agent",
                        source_agent=source_agent,
                        hint="跳过未知 source_agent 过滤，防止 Agent 枚举",
                    )
                    source_agent = None
            except Exception:
                pass  # 无法验证时保守处理：保留过滤，不因验证失败阻塞查询
            if source_agent:
                stmt = stmt.where(LongTermMemory.source_agent == source_agent)
        if created_after:
            stmt = stmt.where(LongTermMemory.created_at >= created_after)

        result = await db.execute(stmt)
        rows = result.all()

        memories = []
        for row, similarity in rows:
            if similarity >= min_similarity:
                memories.append({
                    "id": str(row.id),
                    "content": row.content,
                    "memory_type": row.memory_type,
                    "importance_score": float(row.importance_score),
                    "similarity": float(similarity),
                    "created_at": row.created_at.isoformat(),
                    "source_agent": row.source_agent,
                })

        return memories

    async def cluster_dedupe(
        self,
        db: AsyncSession,
        user_id: str,
        similarity_threshold: float = 0.95,
    ) -> int:
        """
        聚类去重：将相似度 >= threshold 的记忆标记为已归档。
        返回去重数量。
        """
        # 获取用户所有未归档记忆
        result = await db.execute(
            select(LongTermMemory)
            .where(
                LongTermMemory.user_id == uuid.UUID(user_id),
                LongTermMemory.is_archived == False,
                LongTermMemory.embedding.is_not(None),
            )
            .order_by(LongTermMemory.importance_score.desc())
        )
        memories = list(result.scalars().all())

        archived_count = 0
        kept_embeddings: list[tuple[str, list[float]]] = []

        for memory in memories:
            if memory.embedding is None:
                continue

            is_duplicate = False
            for kept_id, kept_emb in kept_embeddings:
                similarity = _cosine_similarity(memory.embedding, kept_emb)
                if similarity >= similarity_threshold:
                    # 归档低重要性的重复记忆
                    await db.execute(
                        update(LongTermMemory)
                        .where(LongTermMemory.id == memory.id)
                        .values(is_archived=True)
                    )
                    archived_count += 1
                    is_duplicate = True
                    break

            if not is_duplicate:
                kept_embeddings.append((str(memory.id), memory.embedding))

        if archived_count > 0:
            logger.info("memory.deduped", user_id=user_id, count=archived_count)

        return archived_count

    async def _embed(self, text: str) -> list[float] | None:
        """生成文本嵌入向量（带模块级 LRU 缓存，避免 Memory Race 重复调用）"""
        if text in _embed_cache:
            _embed_cache.move_to_end(text)  # LRU 更新
            return _embed_cache[text]
        try:
            from src.llm.factory import llm_factory
            embed_model = llm_factory.get_primary().get_embedding_model()
            embedding = await embed_model.aembed_query(text)
            if embedding:
                if len(_embed_cache) >= _EMBED_CACHE_MAXSIZE:
                    _embed_cache.popitem(last=False)  # 淘汰最旧条目
                _embed_cache[text] = embedding
            return embedding
        except Exception as e:
            logger.warning("memory.embed_failed", error=str(e))
            return None


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """计算两个向量的余弦相似度"""
    import math
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)
