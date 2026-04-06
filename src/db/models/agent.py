"""
Agent 注册表模型 — 支持蓝绿切换
"""
from __future__ import annotations

import uuid

from sqlalchemy import ARRAY, Boolean, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.db.models.base import Base, BaseMixin


class AgentRegistry(BaseMixin, Base):
    """
    Agent 注册表：
    - allowed_roles: RBAC 角色白名单
    - allowed_skills: 授权技能 UUID 列表
    - version / is_active: 蓝绿切换标记
    """
    __tablename__ = "agents_registry"

    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=True)
    allowed_roles: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False, default=list)
    allowed_skills: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    def __repr__(self) -> str:
        return f"<AgentRegistry name={self.name} version={self.version} active={self.is_active}>"
