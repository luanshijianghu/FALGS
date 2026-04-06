"""
FastAPI 全局依赖注入 — get_current_user / require_role / get_db
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.control_plane.auth.jwt_handler import jwt_handler
from src.control_plane.rbac.permissions import Permission, Role, has_permission
from src.db.models.user import User
from src.db.session import get_db

_bearer = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    """
    提取并验证 JWT，返回当前用户 ORM 对象。

    安全设计（SEC-UNAUTH:FIX）：
    - 认证失败统一返回 "认证失败" 不透露具体原因
    - 从 DB 重新加载用户，防 Token 缓存过期用户信息
    - 检查账户是否被锁定
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="认证失败",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if not credentials:
        raise credentials_exception

    try:
        payload = jwt_handler.decode_token(credentials.credentials)
    except JWTError:
        raise credentials_exception

    # 仅接受 Access Token
    if payload.token_type != "access":
        raise credentials_exception

    # 检查 Access Token 是否被吊销（注销/密码修改后）
    if await jwt_handler.is_access_token_blacklisted(payload.jti):
        raise credentials_exception

    # 从 DB 加载用户（确保用户仍然有效）
    result = await db.execute(select(User).where(User.id == uuid.UUID(payload.sub)))
    user = result.scalar_one_or_none()

    if not user or not user.is_active:
        raise credentials_exception

    # 检查账户锁定状态
    if user.locked_until and user.locked_until > datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="账户已被临时锁定，请稍后再试",
        )

    return user


def require_role(*roles: Role):
    """
    角色权限依赖工厂（垂直鉴权）。
    用法：Depends(require_role(Role.ADMIN, Role.OPERATOR))
    """
    async def _check(current_user: Annotated[User, Depends(get_current_user)]) -> User:
        if Role(current_user.role) not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="权限不足",
            )
        return current_user
    return _check


def require_permission(permission: Permission):
    """
    细粒度权限依赖工厂。
    用法：Depends(require_permission(Permission.AGENT_WRITE))
    """
    async def _check(current_user: Annotated[User, Depends(get_current_user)]) -> User:
        if not has_permission(current_user.role, permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="权限不足",
            )
        return current_user
    return _check


# 便捷类型别名
CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[User, Depends(require_role(Role.ADMIN))]
OperatorUser = Annotated[User, Depends(require_role(Role.ADMIN, Role.OPERATOR))]
DB = Annotated[AsyncSession, Depends(get_db)]
