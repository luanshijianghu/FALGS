"""
JWT Token Pydantic 模型
"""
from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class TokenPayload(BaseModel):
    """JWT Payload 结构（不含敏感字段）"""
    sub: str            # user_id (UUID)
    role: str           # 用户角色
    jti: str            # JWT ID，用于黑名单校验
    exp: datetime       # 过期时间
    iat: datetime       # 签发时间
    token_type: str     # "access" | "refresh"


class TokenPair(BaseModel):
    """登录成功返回的 Token 对"""
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Access Token 有效秒数")


class RefreshRequest(BaseModel):
    refresh_token: str


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)
