"""
长期记忆模型 — pgvector 向量存储
"""
from __future__ import annotations

import uuid
from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import Boolean, DateTime, ForeignKey, Numeric, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.config import settings
from src.db.models.base import Base, BaseMixin


class LongTermMemory(BaseMixin, Base):
    """
    长期记忆表：
    - embedding: pgvector Vector 列（1536 维，兼容 OpenAI/Anthropic 嵌入）
    - importance_score: 聚类去重依据
    - expires_at: TTL 过期时间（NULL 表示永不过期）
    - 使用 IVFFlat 索引加速余弦相似度搜索
    """
    __tablename__ = "long_term_memory"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(
        Vector(settings.memory_embedding_dim), nullable=True
    )
    memory_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="fact"
    )  # fact / preference / context / summary
    importance_score: Mapped[float] = mapped_column(
        Numeric(4, 3), nullable=False, default=0.5
    )
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source_thread_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    # 写入此记忆的 Agent 名称（用于 Memory Race Branch 3 跨 Agent 协同域检索）
    source_agent: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # TTL 过期时间：易变数据（fact/entity/context）设置过期，稳定数据（pattern/preference/lesson）为 NULL
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    user: Mapped["User"] = relationship(back_populates="memories")  # noqa: F821

    def __repr__(self) -> str:
        return f"<LongTermMemory id={self.id} type={self.memory_type} score={self.importance_score}>"
