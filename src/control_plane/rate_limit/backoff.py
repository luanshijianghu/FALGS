"""
tenacity 指数退避装饰器 — LLM 调用重试
"""
from __future__ import annotations

import structlog
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    before_sleep_log,
)

from src.config import settings

logger = structlog.get_logger(__name__)

# LLM 调用重试策略（最多 3 次，指数退避 1s→2s→4s）
llm_retry = retry(
    retry=retry_if_exception_type((ConnectionError, TimeoutError, Exception)),
    stop=stop_after_attempt(settings.langgraph_max_retry),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    reraise=True,
)


def with_retry(max_attempts: int = 3, min_wait: float = 1.0, max_wait: float = 10.0):
    """
    参数化指数退避装饰器工厂。
    用法：@with_retry(max_attempts=3)
    """
    return retry(
        stop=stop_after_attempt(max_attempts),
        wait=wait_exponential(multiplier=1, min=min_wait, max=max_wait),
        reraise=True,
    )


async def retry_async(coro_factory, max_attempts: int = 3):
    """
    异步上下文重试辅助函数（不使用装饰器时使用）。
    coro_factory: 无参数工厂函数，每次返回新的协程
    """
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(max_attempts),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        reraise=True,
    ):
        with attempt:
            return await coro_factory()
