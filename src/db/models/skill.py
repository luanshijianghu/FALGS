"""
Skill 注册表模型 — 元数据存于 DB，脚本从文件系统加载
"""
from __future__ import annotations

from sqlalchemy import ARRAY, Boolean, Integer, SmallInteger, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.db.models.base import Base, BaseMixin


class SkillRegistry(BaseMixin, Base):
    """
    技能注册表（仅元数据）：
    - allowed_modules: 白名单模块列表
    - timeout_seconds / mem_limit_mb: 沙箱资源限制
    - 脚本由 SkillInterceptor 从 skills/{name}/scripts/*.py 读取
    """
    __tablename__ = "skills_registry"

    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=True)
    allowed_modules: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False, default=list)
    timeout_seconds: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=10)
    mem_limit_mb: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=256)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    def __repr__(self) -> str:
        return f"<SkillRegistry name={self.name} version={self.version}>"
