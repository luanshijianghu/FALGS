"""
Skill 注册表 CRUD 服务（元数据版）
- code 字段已从 DB 移除，脚本由 SkillInterceptor 从文件系统读取
"""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models.skill import SkillRegistry


class SkillRegistryService:
    """技能注册表服务（仅元数据管理）"""

    async def get_by_name(self, db: AsyncSession, name: str) -> Optional[SkillRegistry]:
        result = await db.execute(
            select(SkillRegistry).where(
                SkillRegistry.name == name,
                SkillRegistry.is_active == True,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, db: AsyncSession, skill_id: uuid.UUID) -> Optional[SkillRegistry]:
        result = await db.execute(
            select(SkillRegistry).where(SkillRegistry.id == skill_id)
        )
        return result.scalar_one_or_none()

    async def list_active(self, db: AsyncSession) -> list[SkillRegistry]:
        result = await db.execute(
            select(SkillRegistry).where(SkillRegistry.is_active == True)
        )
        return list(result.scalars().all())

    async def delete(self, db: AsyncSession, skill_id: uuid.UUID) -> bool:
        skill = await self.get_by_id(db, skill_id)
        if not skill:
            return False
        await db.delete(skill)
        await db.flush()
        return True
