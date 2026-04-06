"""
异步数据库引擎 — SQLAlchemy 2.0 AsyncEngine
"""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from src.config import settings


def create_engine() -> AsyncEngine:
    """
    创建异步数据库引擎。
    生产环境使用连接池，测试环境使用 NullPool。
    """
    pool_kwargs: dict = {}
    if settings.app_env == "test":
        pool_kwargs["poolclass"] = NullPool

    return create_async_engine(
        settings.database_url,
        echo=settings.app_env == "development",
        pool_pre_ping=True,      # 连接健康检查
        pool_size=10,
        max_overflow=20,
        pool_timeout=30,
        pool_recycle=3600,       # 1小时回收，防止 PG 主动断开
        **pool_kwargs,
    )


# 全局引擎单例
engine: AsyncEngine = create_engine()
