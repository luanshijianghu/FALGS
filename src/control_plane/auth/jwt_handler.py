"""
JWT 处理器 — Access Token (15min) + Refresh Token (7d) + jti 黑名单
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import redis.asyncio as aioredis
from jose import JWTError, jwt

from src.config import settings
from src.control_plane.auth.models import TokenPayload, TokenPair

# Refresh Token Redis 键前缀（白名单）
_RT_PREFIX = "rt:whitelist:"
# Access Token 黑名单前缀（登出/密码修改后吊销）
_AT_BLACKLIST_PREFIX = "at:blacklist:"


class JWTHandler:
    """
    JWT 签发与校验处理器。

    安全设计：
    - Access Token TTL=15min，防止长期泄露（SEC-SESSION:FIX）
    - Refresh Token 存入 Redis 白名单，注销时立即删除（SEC-SESSION:FIX）
    - jti 唯一标识符防 Token 重放（SEC-LOGIC:FIX）
    """

    def __init__(self, redis_client: Optional[aioredis.Redis] = None):
        self._redis = redis_client
        self._secret = settings.jwt_secret_key.get_secret_value()
        self._algorithm = settings.jwt_algorithm

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _create_token(self, sub: str, role: str, token_type: str, ttl: timedelta) -> str:
        jti = str(uuid.uuid4())
        now = self._now()
        payload = {
            "sub": sub,
            "role": role,
            "jti": jti,
            "iat": now,
            "exp": now + ttl,
            "token_type": token_type,
        }
        return jwt.encode(payload, self._secret, algorithm=self._algorithm)

    def create_token_pair(self, user_id: str, role: str) -> TokenPair:
        """签发 Access + Refresh Token 对"""
        access_ttl = timedelta(minutes=settings.jwt_access_token_expire_minutes)
        refresh_ttl = timedelta(days=settings.jwt_refresh_token_expire_days)

        access_token = self._create_token(user_id, role, "access", access_ttl)
        refresh_token = self._create_token(user_id, role, "refresh", refresh_ttl)
        return TokenPair(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=int(access_ttl.total_seconds()),
        )

    def decode_token(self, token: str) -> TokenPayload:
        """
        解码并验证 Token。
        抛出 JWTError 时由上层统一处理为 401（不透露具体原因，SEC-UNAUTH:FIX）
        """
        try:
            payload = jwt.decode(token, self._secret, algorithms=[self._algorithm])
            return TokenPayload(**payload)
        except JWTError as e:
            raise JWTError(f"Token 无效: {e}") from e

    async def store_refresh_token(self, jti: str, user_id: str, ttl: timedelta) -> None:
        """将 Refresh Token jti 存入 Redis 白名单"""
        if self._redis:
            key = f"{_RT_PREFIX}{jti}"
            await self._redis.setex(key, int(ttl.total_seconds()), user_id)

    async def is_refresh_token_valid(self, jti: str) -> bool:
        """校验 Refresh Token 是否在白名单中"""
        if not self._redis:
            return True
        return bool(await self._redis.exists(f"{_RT_PREFIX}{jti}"))

    async def revoke_refresh_token(self, jti: str) -> None:
        """吊销 Refresh Token（注销 / 密码修改）"""
        if self._redis:
            await self._redis.delete(f"{_RT_PREFIX}{jti}")

    async def blacklist_access_token(self, jti: str, remaining_ttl: int) -> None:
        """将 Access Token jti 加入黑名单（remaining_ttl 秒后自动删除）"""
        if self._redis and remaining_ttl > 0:
            await self._redis.setex(f"{_AT_BLACKLIST_PREFIX}{jti}", remaining_ttl, "1")

    async def is_access_token_blacklisted(self, jti: str) -> bool:
        """检查 Access Token 是否被吊销"""
        if not self._redis:
            return False
        return bool(await self._redis.exists(f"{_AT_BLACKLIST_PREFIX}{jti}"))


# 延迟初始化，在 main.py lifespan 中注入 redis
jwt_handler = JWTHandler()
