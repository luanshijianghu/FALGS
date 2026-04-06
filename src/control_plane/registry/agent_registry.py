"""
Agent 注册表 CRUD 服务
"""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models.agent import AgentRegistry


class AgentRegistryService:
    """Agent 注册表服务 — 支持蓝绿版本切换 + 文件驱动 Agent 管理"""

    async def create(
        self,
        db: AsyncSession,
        name: str,
        system_prompt: str,
        allowed_roles: list[str],
        allowed_skills: list[uuid.UUID],
        description: str = "",
    ) -> AgentRegistry:
        agent = AgentRegistry(
            name=name,
            system_prompt=system_prompt,
            description=description,
            allowed_roles=allowed_roles,
            allowed_skills=allowed_skills,
        )
        db.add(agent)
        await db.flush()
        return agent

    async def get_by_name(self, db: AsyncSession, name: str) -> Optional[AgentRegistry]:
        result = await db.execute(
            select(AgentRegistry).where(AgentRegistry.name == name, AgentRegistry.is_active == True)
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, db: AsyncSession, agent_id: uuid.UUID) -> Optional[AgentRegistry]:
        result = await db.execute(
            select(AgentRegistry).where(AgentRegistry.id == agent_id)
        )
        return result.scalar_one_or_none()

    async def list_active(self, db: AsyncSession) -> list[AgentRegistry]:
        result = await db.execute(
            select(AgentRegistry).where(AgentRegistry.is_active == True)
        )
        return list(result.scalars().all())

    async def list_active_names(self, db: AsyncSession) -> list[str]:
        """返回所有活跃 Agent 的名称列表"""
        result = await db.execute(
            select(AgentRegistry.name).where(AgentRegistry.is_active == True)
        )
        return list(result.scalars().all())

    async def list_inactive_names(self, db: AsyncSession) -> list[str]:
        """返回所有停用（is_active=False）Agent 的名称列表"""
        result = await db.execute(
            select(AgentRegistry.name).where(AgentRegistry.is_active == False)
        )
        return list(result.scalars().all())

    async def deactivate(self, db: AsyncSession, name: str) -> bool:
        """
        停用 Agent（is_active=False）。
        若 Agent 不存在则返回 False。
        """
        result = await db.execute(
            select(AgentRegistry).where(AgentRegistry.name == name)
        )
        agent = result.scalar_one_or_none()
        if agent is None:
            return False
        agent.is_active = False
        await db.flush()
        return True

    async def activate(self, db: AsyncSession, name: str) -> bool:
        """
        重新启用 Agent（is_active=True）。
        若 Agent 不存在则返回 False。
        """
        result = await db.execute(
            select(AgentRegistry).where(AgentRegistry.name == name)
        )
        agent = result.scalar_one_or_none()
        if agent is None:
            return False
        agent.is_active = True
        await db.flush()
        return True

    async def sync_from_files(
        self,
        db: AsyncSession,
        configs: list[dict],
    ) -> dict[str, str]:
        """
        将文件系统中解析出的 Agent 配置 upsert 至 DB。
        规则：
        - 新增：DB 中不存在则 INSERT（is_active=True）
        - 更新：DB 中已存在则更新 system_prompt / description（不覆盖 is_active）
        返回：{"created": [...], "updated": [...]}
        """
        created: list[str] = []
        updated: list[str] = []

        for cfg in configs:
            name = cfg.get("name", "")
            if not name:
                continue

            result = await db.execute(
                select(AgentRegistry).where(AgentRegistry.name == name)
            )
            existing = result.scalar_one_or_none()

            if existing is None:
                agent = AgentRegistry(
                    name=name,
                    system_prompt=cfg.get("system_prompt", ""),
                    description=cfg.get("display_name", ""),
                    allowed_roles=cfg.get("allowed_roles", []),
                    allowed_skills=[],  # Skill UUID 待后续 POST /admin/skills/sync 同步
                    is_active=True,
                )
                db.add(agent)
                created.append(name)
            else:
                # 更新内容，但不覆盖 is_active（管理员可能已手动停用）
                existing.system_prompt = cfg.get("system_prompt", existing.system_prompt)
                existing.description = cfg.get("display_name", existing.description)
                existing.allowed_roles = cfg.get("allowed_roles", existing.allowed_roles)
                updated.append(name)

        await db.flush()
        return {"created": created, "updated": updated}

    async def blue_green_switch(
        self, db: AsyncSession, name: str, new_system_prompt: str
    ) -> AgentRegistry:
        """
        蓝绿切换：
        1. 创建新版本（version+1，is_active=False）
        2. 原子性切换（旧版本 is_active=False → 新版本 is_active=True）
        """
        current = await self.get_by_name(db, name)

        new_version = (current.version + 1) if current else 1
        new_agent = AgentRegistry(
            name=f"{name}_v{new_version}",
            system_prompt=new_system_prompt,
            allowed_roles=current.allowed_roles if current else [],
            allowed_skills=current.allowed_skills if current else [],
            version=new_version,
            is_active=False,
        )
        db.add(new_agent)
        await db.flush()

        # 原子切换
        if current:
            await db.execute(
                update(AgentRegistry)
                .where(AgentRegistry.name == name)
                .values(is_active=False)
            )
        await db.execute(
            update(AgentRegistry)
            .where(AgentRegistry.id == new_agent.id)
            .values(name=name, is_active=True)
        )
        await db.flush()

        return new_agent

    async def delete(self, db: AsyncSession, agent_id: uuid.UUID) -> bool:
        agent = await self.get_by_id(db, agent_id)
        if not agent:
            return False
        await db.delete(agent)
        await db.flush()
        return True
