"""
Skill 注册表路由 — /skills CRUD
"""
from __future__ import annotations

import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.control_plane.registry.skill_registry import SkillRegistryService
from src.db.session import get_db
from src.dependencies import AdminUser, OperatorUser

router = APIRouter(prefix="/skills", tags=["Skill 注册表"])
_svc = SkillRegistryService()


class SkillCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    code: str = Field(min_length=1)
    allowed_modules: List[str] = Field(default_factory=list)
    description: Optional[str] = None
    timeout_seconds: int = Field(default=10, ge=1, le=60)
    mem_limit_mb: int = Field(default=256, ge=64, le=512)


class SkillResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: Optional[str]
    allowed_modules: List[str]
    timeout_seconds: int
    mem_limit_mb: int
    version: int
    is_active: bool

    model_config = {"from_attributes": True}


@router.get("/", response_model=List[SkillResponse])
async def list_skills(
    current_user: OperatorUser,
    db: AsyncSession = Depends(get_db),
) -> List[SkillResponse]:
    return await _svc.list_active(db)


@router.post("/", response_model=SkillResponse, status_code=status.HTTP_201_CREATED)
async def create_skill(
    body: SkillCreateRequest,
    current_user: AdminUser,
    db: AsyncSession = Depends(get_db),
) -> SkillResponse:
    skill = await _svc.create(
        db,
        name=body.name,
        code=body.code,
        allowed_modules=body.allowed_modules,
        description=body.description or "",
        timeout_seconds=body.timeout_seconds,
        mem_limit_mb=body.mem_limit_mb,
    )
    await db.commit()
    return skill


@router.delete("/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_skill(
    skill_id: uuid.UUID,
    current_user: AdminUser,
    db: AsyncSession = Depends(get_db),
) -> None:
    deleted = await _svc.delete(db, skill_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill 不存在")
    await db.commit()
