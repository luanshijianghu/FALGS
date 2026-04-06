"""
Agent 注册表路由 — /agents CRUD
"""
from __future__ import annotations

import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.control_plane.registry.agent_registry import AgentRegistryService
from src.db.session import get_db
from src.dependencies import AdminUser, OperatorUser

router = APIRouter(prefix="/agents", tags=["Agent 注册表"])
_svc = AgentRegistryService()


class AgentCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    system_prompt: str = Field(min_length=1)
    description: Optional[str] = None
    allowed_roles: List[str] = Field(default_factory=list)
    allowed_skills: List[uuid.UUID] = Field(default_factory=list)


class AgentResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: Optional[str]
    allowed_roles: List[str]
    version: int
    is_active: bool

    model_config = {"from_attributes": True}


@router.get("/", response_model=List[AgentResponse])
async def list_agents(
    current_user: OperatorUser,
    db: AsyncSession = Depends(get_db),
) -> List[AgentResponse]:
    agents = await _svc.list_active(db)
    return agents


@router.post("/", response_model=AgentResponse, status_code=status.HTTP_201_CREATED)
async def create_agent(
    body: AgentCreateRequest,
    current_user: AdminUser,
    db: AsyncSession = Depends(get_db),
) -> AgentResponse:
    agent = await _svc.create(
        db,
        name=body.name,
        system_prompt=body.system_prompt,
        allowed_roles=body.allowed_roles,
        allowed_skills=body.allowed_skills,
        description=body.description or "",
    )
    await db.commit()
    return agent


@router.put("/{agent_id}/blue-green", response_model=AgentResponse)
async def blue_green_switch(
    agent_id: uuid.UUID,
    body: dict,
    current_user: AdminUser,
    db: AsyncSession = Depends(get_db),
) -> AgentResponse:
    """蓝绿切换 Agent 系统提示词"""
    agent = await _svc.get_by_id(db, agent_id)
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent 不存在")

    updated = await _svc.blue_green_switch(db, agent.name, body.get("system_prompt", agent.system_prompt))
    await db.commit()
    return updated


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent(
    agent_id: uuid.UUID,
    current_user: AdminUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    deleted = await _svc.delete(db, agent_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent 不存在")
    await db.commit()
