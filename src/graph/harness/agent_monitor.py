"""
Agent State Monitor — 基于 Redis 的实时 Agent 负载追踪

职责：
- 每个 Agent 节点在开始/完成执行时汇报状态（fire-and-forget）
- 动态编排器读取各 Agent 的当前负载，以此指导调度决策
- 提供滑动窗口 Token 消耗率（tokens/min）用于过载判断

Redis 数据结构：
  agent:state:{agent_name}   — Hash
      busy          : "0"|"1"      当前是否有请求正在处理
      queue_depth   : int          等待队列深度（未完成请求数）
      avg_latency_ms: float        近期平均响应延迟（毫秒）
      last_error    : str          最近一次错误摘要（空串=无错误）
      updated_at    : float        unix timestamp（用于判断数据新鲜度）

  agent:token_rate:{agent_name}  — List（滑动时间窗口）
      每次完成时追加 {timestamp}:{tokens} 格式字符串
      读取时丢弃 >60s 的条目，计算 tokens/min

设计约束：
- 所有写操作使用 fire-and-forget（asyncio.create_task），不阻塞 Agent 主流程
- Redis 不可用时静默降级：负载数据缺失，动态编排器回退到均匀分配策略
- TTL 120s：若 Agent 进程崩溃，状态自动过期，避免永久标记 busy
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Optional

import structlog

logger = structlog.get_logger(__name__)

# 模块级 Redis 连接池单例（独立于 cancel_manager，避免相互影响）
_redis_pool = None
_redis_pool_lock = asyncio.Lock()

_STATE_PREFIX = "agent:state:"
_RATE_PREFIX = "agent:token_rate:"
_STATE_TTL = 120        # 秒：状态键过期时间
_RATE_WINDOW = 60       # 秒：Token 消耗率统计窗口
_RATE_MAX_ENTRIES = 200  # 每个 Agent 最多保留的速率条目数


@dataclass
class AgentLoadState:
    """单个 Agent 的当前负载快照。"""
    agent_name: str
    busy: bool = False
    queue_depth: int = 0
    avg_latency_ms: float = 0.0
    token_rate_per_min: float = 0.0     # tokens/min（近 60s 滑动窗口）
    last_error: str = ""
    updated_at: float = 0.0
    fresh: bool = True                  # False = 数据超过 _STATE_TTL，应降权

    @property
    def load_score(self) -> float:
        """
        负载评分（越小越空闲，越适合调度）。

        算法：
        - busy 标志 +1.0
        - queue_depth 每+1 贡献 0.2（上限 1.0）
        - token_rate 超 10000/min 时每多 10000 贡献 0.1（上限 0.5）
        - 有近期错误 +0.5
        - 数据不新鲜 +0.3（保守降权）
        总范围约 0.0-3.3
        """
        score = 0.0
        if self.busy:
            score += 1.0
        score += min(1.0, self.queue_depth * 0.2)
        if self.token_rate_per_min > 10_000:
            score += min(0.5, (self.token_rate_per_min - 10_000) / 10_000 * 0.1)
        if self.last_error:
            score += 0.5
        if not self.fresh:
            score += 0.3
        return score


class AgentMonitor:
    """
    Agent 状态监控器 — 读写 Redis 中的 Agent 负载状态。

    使用方式（在 create_agent_node 中）：
        # 节点开始时（fire-and-forget）
        asyncio.create_task(AgentMonitor.report_start(thread_id, agent_name))
        # 节点完成时（fire-and-forget）
        asyncio.create_task(AgentMonitor.report_done(thread_id, agent_name, tokens, latency_ms))

    动态编排器查询：
        states = await AgentMonitor.get_all_states(agent_names)
    """

    @staticmethod
    async def _get_redis():
        """懒加载 Redis 客户端（独立连接池，与 cancel_manager 隔离）。"""
        global _redis_pool
        if _redis_pool is None:
            async with _redis_pool_lock:
                if _redis_pool is None:
                    import redis.asyncio as aioredis
                    from src.config import settings
                    _redis_pool = aioredis.from_url(
                        settings.redis_url,
                        decode_responses=True,
                        max_connections=8,
                    )
        return _redis_pool

    @staticmethod
    async def report_start(thread_id: str, agent_name: str) -> None:
        """Agent 节点开始执行时汇报（queue_depth +1，标记 busy）。"""
        try:
            redis = await AgentMonitor._get_redis()
            if redis is None:
                return
            key = f"{_STATE_PREFIX}{agent_name}"
            pipe = redis.pipeline()
            pipe.hincrby(key, "queue_depth", 1)
            pipe.hset(key, "busy", "1")
            pipe.hset(key, "updated_at", str(time.time()))
            pipe.expire(key, _STATE_TTL)
            await pipe.execute()
        except Exception as e:
            logger.debug("agent_monitor.report_start_failed", agent=agent_name, error=str(e))

    @staticmethod
    async def report_done(
        thread_id: str,
        agent_name: str,
        tokens: int,
        latency_ms: float,
        error: str = "",
    ) -> None:
        """Agent 节点完成执行时汇报（更新延迟、Token 率、错误状态）。"""
        try:
            redis = await AgentMonitor._get_redis()
            if redis is None:
                return
            state_key = f"{_STATE_PREFIX}{agent_name}"
            rate_key = f"{_RATE_PREFIX}{agent_name}"
            now = time.time()

            pipe = redis.pipeline()
            # 减少 queue_depth（clamp to 0）
            pipe.hincrby(state_key, "queue_depth", -1)
            # 更新延迟（简单滑动均值：0.8*old + 0.2*new）
            pipe.hget(state_key, "avg_latency_ms")
            await pipe.execute()

            # 分步更新避免 pipeline 中读取依赖上一步结果
            old_latency_raw = await redis.hget(state_key, "avg_latency_ms")
            old_latency = float(old_latency_raw or 0.0)
            new_latency = old_latency * 0.8 + latency_ms * 0.2 if old_latency > 0 else latency_ms

            # 检查 queue_depth 是否归零
            queue_depth_raw = await redis.hget(state_key, "queue_depth")
            queue_depth = max(0, int(queue_depth_raw or 0))

            pipe = redis.pipeline()
            pipe.hset(state_key, "avg_latency_ms", str(round(new_latency, 1)))
            pipe.hset(state_key, "queue_depth", str(queue_depth))
            pipe.hset(state_key, "busy", "1" if queue_depth > 0 else "0")
            pipe.hset(state_key, "last_error", error[:200] if error else "")
            pipe.hset(state_key, "updated_at", str(now))
            pipe.expire(state_key, _STATE_TTL)

            # 追加 Token 速率条目
            if tokens > 0:
                rate_entry = f"{now}:{tokens}"
                pipe.rpush(rate_key, rate_entry)
                pipe.ltrim(rate_key, -_RATE_MAX_ENTRIES, -1)
                pipe.expire(rate_key, _RATE_WINDOW * 2)

            await pipe.execute()
        except Exception as e:
            logger.debug("agent_monitor.report_done_failed", agent=agent_name, error=str(e))

    @staticmethod
    async def get_all_states(
        agent_names: list[str],
    ) -> dict[str, AgentLoadState]:
        """
        批量读取多个 Agent 的负载快照。

        Redis 不可用时返回所有 Agent 的默认空闲状态（load_score=0.0），
        让动态编排器回退到纯能力匹配策略。
        """
        result: dict[str, AgentLoadState] = {}

        try:
            redis = await AgentMonitor._get_redis()
            if redis is None:
                raise RuntimeError("redis not available")

            now = time.time()
            pipe = redis.pipeline()

            # 批量读取状态 Hash
            for name in agent_names:
                pipe.hgetall(f"{_STATE_PREFIX}{name}")
            state_raws = await pipe.execute()

            # 批量读取速率 List
            pipe = redis.pipeline()
            for name in agent_names:
                pipe.lrange(f"{_RATE_PREFIX}{name}", 0, -1)
            rate_raws = await pipe.execute()

            for idx, name in enumerate(agent_names):
                raw: dict = state_raws[idx] or {}
                rate_entries: list = rate_raws[idx] or []

                updated_at = float(raw.get("updated_at", 0.0))
                fresh = (now - updated_at) < _STATE_TTL if updated_at else False

                # 计算滑动窗口 Token 消耗率
                token_rate = 0.0
                window_tokens = 0
                for entry in rate_entries:
                    try:
                        ts_str, tok_str = str(entry).split(":", 1)
                        ts = float(ts_str)
                        if now - ts <= _RATE_WINDOW:
                            window_tokens += int(tok_str)
                    except (ValueError, AttributeError):
                        continue
                if window_tokens > 0:
                    token_rate = window_tokens / (_RATE_WINDOW / 60)  # tokens/min

                result[name] = AgentLoadState(
                    agent_name=name,
                    busy=raw.get("busy", "0") == "1",
                    queue_depth=max(0, int(raw.get("queue_depth", 0))),
                    avg_latency_ms=float(raw.get("avg_latency_ms", 0.0)),
                    token_rate_per_min=token_rate,
                    last_error=raw.get("last_error", ""),
                    updated_at=updated_at,
                    fresh=fresh,
                )

        except Exception as e:
            logger.debug("agent_monitor.get_all_states_failed", error=str(e))
            # 降级：所有 Agent 视为空闲
            for name in agent_names:
                result[name] = AgentLoadState(agent_name=name, fresh=False)

        return result


def fire_report_start(thread_id: str, agent_name: str) -> None:
    """fire-and-forget：启动 report_start 异步任务，不阻塞调用方。"""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(
            AgentMonitor.report_start(thread_id, agent_name),
            name=f"monitor.start.{agent_name}",
        )
    except RuntimeError:
        pass  # 无 running loop（测试环境），静默跳过


def fire_report_done(
    thread_id: str,
    agent_name: str,
    tokens: int,
    latency_ms: float,
    error: str = "",
) -> None:
    """fire-and-forget：启动 report_done 异步任务，不阻塞调用方。"""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(
            AgentMonitor.report_done(thread_id, agent_name, tokens, latency_ms, error),
            name=f"monitor.done.{agent_name}",
        )
    except RuntimeError:
        pass
