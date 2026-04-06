"""
会话模型 — 对话线程追踪
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.db.models.base import Base, BaseMixin


class Session(BaseMixin, Base):
    """
    对话会话表：
    - thread_id 为 LangGraph Checkpointer 的 key
    - user_id 来自 JWT，禁止客户端传递（SEC-IDOR:FIX）
    """
    __tablename__ = "sessions"

    thread_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    total_tokens_used: Mapped[int] = mapped_column(nullable=False, default=0)
    total_cost_usd: Mapped[float] = mapped_column(nullable=False, default=0.0)

    def __repr__(self) -> str:
        return f"<Session thread_id={self.thread_id} user_id={self.user_id}>"
