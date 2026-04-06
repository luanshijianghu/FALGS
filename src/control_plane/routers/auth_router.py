"""
认证路由 — /auth/login, /auth/refresh, /auth/logout
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from jose import JWTError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.control_plane.auth.jwt_handler import jwt_handler
from src.control_plane.auth.models import LoginRequest, RefreshRequest, TokenPair
from src.control_plane.auth.password import password_manager
from src.db.models.user import User
from src.db.session import get_db
from src.dependencies import CurrentUser

router = APIRouter(prefix="/auth", tags=["认证"])


@router.post("/login", response_model=TokenPair)
async def login(
    body: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenPair:
    """
    用户登录。

    安全设计：
    - 失败时统一返回 "账号或密码错误"，不透露用户是否存在（SEC-UNAUTH:FIX）
    - 失败 5 次锁定账户 15 分钟（SEC-BRUTE:FIX）
    - 登录成功后生成全新 Token（SEC-SESSION:FIX）
    """
    generic_error = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="账号或密码错误",
    )

    # 查询用户（用 username 或 email）
    result = await db.execute(
        select(User).where(
            (User.username == body.username) | (User.email == body.username)
        )
    )
    user = result.scalar_one_or_none()

    # 账户不存在 — 统一错误（不透露用户是否存在）
    if not user or not user.is_active:
        raise generic_error

    # 检查账户锁定
    if user.locked_until and user.locked_until > datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"账户已锁定，请 {settings.account_lockout_minutes} 分钟后重试",
        )

    # 验证密码
    if not password_manager.verify(body.password, user.hashed_password):
        # 增加失败计数
        new_count = user.failed_login_count + 1
        update_values: dict = {"failed_login_count": new_count}

        if new_count >= settings.max_failed_login_attempts:
            update_values["locked_until"] = datetime.now(timezone.utc) + timedelta(
                minutes=settings.account_lockout_minutes
            )
            update_values["failed_login_count"] = 0

        await db.execute(update(User).where(User.id == user.id).values(**update_values))
        await db.commit()
        raise generic_error

    # 登录成功 — 重置失败计数，生成新 Token
    await db.execute(
        update(User).where(User.id == user.id).values(
            failed_login_count=0,
            locked_until=None,
        )
    )
    await db.commit()

    token_pair = jwt_handler.create_token_pair(str(user.id), user.role)

    # 将 Refresh Token jti 存入 Redis 白名单
    rt_payload = jwt_handler.decode_token(token_pair.refresh_token)
    await jwt_handler.store_refresh_token(
        rt_payload.jti,
        str(user.id),
        timedelta(days=settings.jwt_refresh_token_expire_days),
    )

    return token_pair


@router.post("/refresh", response_model=TokenPair)
async def refresh_token(
    body: RefreshRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenPair:
    """
    刷新 Access Token。
    旧 Refresh Token 使用后立即吊销，签发全新 Token 对（Token 轮换）。
    """
    auth_error = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="刷新令牌无效或已过期",
    )

    try:
        payload = jwt_handler.decode_token(body.refresh_token)
    except JWTError:
        raise auth_error

    if payload.token_type != "refresh":
        raise auth_error

    # 检查白名单
    if not await jwt_handler.is_refresh_token_valid(payload.jti):
        raise auth_error

    # 查询用户
    result = await db.execute(select(User).where(User.id == uuid.UUID(payload.sub)))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise auth_error

    # 吊销旧 Refresh Token，签发新 Token 对（防重放）
    await jwt_handler.revoke_refresh_token(payload.jti)
    new_pair = jwt_handler.create_token_pair(str(user.id), user.role)

    new_rt_payload = jwt_handler.decode_token(new_pair.refresh_token)
    await jwt_handler.store_refresh_token(
        new_rt_payload.jti,
        str(user.id),
        timedelta(days=settings.jwt_refresh_token_expire_days),
    )

    return new_pair


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    current_user: CurrentUser,
) -> None:
    """
    用户注销 — 立即吊销当前 Access Token（SEC-SESSION:FIX）

    从 Authorization 头解析 jti，加入黑名单，确保 Token 立即失效。
    """
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        raw_token = auth_header[len("Bearer "):]
        try:
            payload = jwt_handler.decode_token(raw_token)
            await jwt_handler.blacklist_access_token(
                payload.jti,
                settings.jwt_access_token_expire_minutes * 60,
            )
        except Exception:
            pass  # Token 解析失败时静默，不影响注销流程
