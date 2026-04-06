"""
模型档位健康管理 — Redis 滑动窗口失败计数 + 自动降级

失败权重（C 方案）：
  - reviewer 普通打回（q_score < 0.90）: weight=1
  - 耗尽最大重试次数（retry >= max_retry）: weight=2

降级条件：fail_window_seconds 内累计权重 >= fail_threshold
降级恢复：TTL 到期自动恢复，无需人工干预
降级行为：_resolve_agent_provider 跳过该档位，向上找第一个健康档

Redis key：
  llm:tier:{tier_name}:fail_score   → 滑动窗口失败权重（INCRBY + EXPIRE）
  llm:tier:{tier_name}:degraded     → 降级标志（SET 1 EX degrade_ttl）
"""
from __future__ import annotations

import asyncio
import structlog

logger = structlog.get_logger(__name__)

_KEY_FAIL     = "llm:tier:{tier}:fail_score"
_KEY_DEGRADED = "llm:tier:{tier}:degraded"

_pool_lock = asyncio.Lock()
_redis_pool = None


async def _get_redis():
    """懒加载 Redis 连接池（复用全局 settings.redis_url）。"""
    global _redis_pool
    if _redis_pool is None:
        async with _pool_lock:
            if _redis_pool is None:
                import redis.asyncio as aioredis
                from src.config import settings
                _redis_pool = aioredis.from_url(
                    settings.redis_url,
                    encoding="utf-8",
                    decode_responses=True,
                    max_connections=5,
                )
    return _redis_pool


class TierHealthManager:
    """
    档位健康管理器（全局单例）。

    配置延迟加载（首次调用时从 llm_factory._cfg.tier_health 读取），
    避免循环导入。
    """

    def __init__(self) -> None:
        self._cfg = None

    def _get_cfg(self):
        if self._cfg is None:
            from src.llm.factory import llm_factory
            self._cfg = llm_factory._cfg.tier_health
        return self._cfg

    # ── 写入 ──────────────────────────────────────────────────────────────

    async def record_failure(self, tier_name: str, weight: int = 1) -> None:
        """
        记录失败并检查是否触发降级。

        weight=1: reviewer 普通打回（q_score < 0.90）
        weight=2: 耗尽最大重试次数（更严重）

        使用 INCRBY + EXPIRE 近似滑动窗口：每次失败刷新 TTL，
        窗口内累计权重 >= fail_threshold 时写降级标志并清零计数。
        """
        cfg = self._get_cfg()
        if not cfg.enabled or not tier_name:
            return
        try:
            r = await _get_redis()
            fail_key     = _KEY_FAIL.format(tier=tier_name)
            degrade_key  = _KEY_DEGRADED.format(tier=tier_name)

            pipe = r.pipeline()
            pipe.incrby(fail_key, weight)
            pipe.expire(fail_key, cfg.fail_window_seconds)
            results = await pipe.execute()
            current_score = int(results[0])

            logger.debug(
                "tier_health.failure_recorded",
                tier=tier_name, weight=weight,
                score=current_score, threshold=cfg.fail_threshold,
            )

            if current_score >= cfg.fail_threshold:
                # 触发降级：写标志 + 清零计数（避免恢复后立即再次触发）
                pipe2 = r.pipeline()
                pipe2.set(degrade_key, "1", ex=cfg.degrade_ttl_seconds)
                pipe2.delete(fail_key)
                await pipe2.execute()
                logger.warning(
                    "tier_health.degraded",
                    tier=tier_name,
                    score=current_score,
                    degrade_ttl_seconds=cfg.degrade_ttl_seconds,
                )
        except Exception as e:
            logger.warning("tier_health.record_error", error=str(e))

    # ── 读取 ──────────────────────────────────────────────────────────────

    async def is_degraded(self, tier_name: str) -> bool:
        """
        检查档位是否处于降级状态。
        Redis 不可用时 fail-open（返回 False），不阻塞主流程。
        """
        cfg = self._get_cfg()
        if not cfg.enabled or not tier_name:
            return False
        try:
            r = await _get_redis()
            return bool(await r.exists(_KEY_DEGRADED.format(tier=tier_name)))
        except Exception:
            return False  # fail-open：Redis 异常不影响主流程

    async def find_healthy_idx(self, start_idx: int, providers: list) -> int:
        """
        从 start_idx 开始向上找第一个未降级的档位，返回其 index。

        全部降级时 fail-open 返回最高档 index，确保总有可用模型。
        """
        n = len(providers)
        for i in range(start_idx, n):
            tier_name = _provider_tier_name(providers[i])
            if not await self.is_degraded(tier_name):
                return i
        # 全部降级 → fail-open 使用最高档
        logger.warning(
            "tier_health.all_tiers_degraded_failopen",
            start_idx=start_idx,
            total=n,
        )
        return n - 1


def _provider_tier_name(provider) -> str:
    """从 LLMProvider 实例提取档位名称（用于 Redis key）。"""
    cfg = getattr(provider, "_cfg", None)
    if cfg and hasattr(cfg, "name"):
        return cfg.name
    return ""


# 全局单例
tier_health_manager = TierHealthManager()
