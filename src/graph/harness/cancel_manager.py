"""
用户主动打断机制 — 双层取消

Layer 1 (Hard Cancel)  : asyncio.Task.cancel() — 同进程立即传播 CancelledError
Layer 2 (Soft Cancel)  : Redis 标志位 — 跨进程/跨节点兜底，每个 Agent 节点执行前检查

多实例说明：
    Hard Cancel 只能取消本实例内的 Task。
    Soft Cancel（Redis 标志位）会被任意实例上的 is_cancel_requested() 感知，
    覆盖跨实例取消场景（Agent 节点在每次执行前检查）。
    register_task() 同时在 Redis 中记录 task_instance:{thread_id} → INSTANCE_ID，
    request_cancel() 若本实例无此 Task，会记录 owner 实例 ID 便于运维排查。

使用方式（session_router）：
    await cancel_manager.clear_cancel(thread_id)          # 新请求开始前清除旧标志
    task = asyncio.create_task(graph.ainvoke(...))
    await cancel_manager.register_task(thread_id, task)
    try:
        result = await task
    except asyncio.CancelledError:
        return ChatResponse(response="执行已被用户取消")
    finally:
        await cancel_manager.unregister_task(thread_id)

使用方式（取消端点 / /stop 命令）：
    await cancel_manager.request_cancel(thread_id)

使用方式（agent_node 软取消检查）：
    if await cancel_manager.is_cancel_requested(thread_id):
        return {cancelled: True, ...}
"""
from __future__ import annotations

import asyncio
import os
import socket
from typing import Optional

import structlog

logger = structlog.get_logger(__name__)

# Redis key 格式：agent:cancel:{thread_id}，值 "1"，TTL 60s
_CANCEL_PREFIX = "agent:cancel:"
_CANCEL_TTL = 60  # seconds

# 实例唯一标识（hostname:pid），用于跨实例 Task 归属追踪
_INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}"
# Redis key 格式：task_instance:{thread_id}，值 INSTANCE_ID，TTL 与 _CANCEL_TTL 对齐
_TASK_INSTANCE_PREFIX = "task_instance:"
_TASK_INSTANCE_TTL = 3600  # 1 小时，覆盖 HITL 等待窗口

# 进程内 Task 注册表（Hard Cancel）
_task_registry: dict[str, asyncio.Task] = {}
_lock = asyncio.Lock()

# 模块级 Redis 连接池单例（避免每次调用都新建连接）
_redis_pool = None
_redis_pool_lock = asyncio.Lock()


def _cancel_key(thread_id: str) -> str:
    return f"{_CANCEL_PREFIX}{thread_id}"


async def _get_redis():
    """
    返回共享的 Redis 连接池实例（懒加载单例）。
    使用连接池而非每次 from_url() 新建连接，避免高频取消时连接数激增。
    """
    global _redis_pool
    if _redis_pool is None:
        async with _redis_pool_lock:
            if _redis_pool is None:
                import redis.asyncio as aioredis
                from src.config import settings
                _redis_pool = aioredis.from_url(
                    settings.redis_url,
                    decode_responses=True,
                    max_connections=10,
                )
    return _redis_pool


# ─────────────────────────────────────────────────────────────────────────────
# Task 注册 / 注销
# ─────────────────────────────────────────────────────────────────────────────

async def register_task(thread_id: str, task: asyncio.Task) -> None:
    """注册正在运行的图执行 Task（同一 thread_id 只保留最新一个）"""
    async with _lock:
        _task_registry[thread_id] = task
    logger.debug("cancel_manager.task_registered", thread_id=thread_id, instance=_INSTANCE_ID)
    # 在 Redis 中记录该 thread_id 属于哪个实例，便于跨实例取消时定位
    try:
        r = await _get_redis()
        await r.setex(f"{_TASK_INSTANCE_PREFIX}{thread_id}", _TASK_INSTANCE_TTL, _INSTANCE_ID)
    except Exception:
        pass  # 记录失败不影响正常执行


async def unregister_task(thread_id: str) -> None:
    """Task 完成或取消后注销"""
    async with _lock:
        _task_registry.pop(thread_id, None)
    # 清除 Redis 中的实例归属记录
    try:
        r = await _get_redis()
        await r.delete(f"{_TASK_INSTANCE_PREFIX}{thread_id}")
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# 取消请求 — Hard + Soft 双层
# ─────────────────────────────────────────────────────────────────────────────

async def request_cancel(thread_id: str) -> bool:
    """
    发起取消请求：
    1. 调用进程内 Task.cancel()（Hard Cancel，立即传播 CancelledError）
    2. 写 Redis 标志位（Soft Cancel，供跨进程 / 跨实例 / 尚未注册 Task 的场景兜底）

    返回 True 表示找到并取消了正在运行的 Task（本实例 Hard Cancel 成功）。
    跨实例情况下返回 False，但 Soft Cancel 标志已写入，Agent 节点下次检查时会停止。
    """
    cancelled_task = False

    # Layer 1: Hard Cancel（仅本实例有效）
    async with _lock:
        task = _task_registry.get(thread_id)

    if task and not task.done():
        task.cancel()
        cancelled_task = True
        logger.info("cancel_manager.hard_cancel", thread_id=thread_id, instance=_INSTANCE_ID)
    else:
        # 本实例无此 Task，尝试从 Redis 查询归属实例（仅用于日志诊断）
        try:
            r = await _get_redis()
            owner = await r.get(f"{_TASK_INSTANCE_PREFIX}{thread_id}")
            if owner and owner != _INSTANCE_ID:
                logger.info(
                    "cancel_manager.cross_instance_cancel",
                    thread_id=thread_id,
                    owner_instance=owner,
                    this_instance=_INSTANCE_ID,
                    hint="Hard Cancel 无法跨实例，Soft Cancel 将由目标实例的 Agent 节点感知",
                )
        except Exception:
            pass

    # Layer 2: Soft Cancel（Redis flag，所有实例均可感知）
    try:
        r = await _get_redis()
        await r.setex(_cancel_key(thread_id), _CANCEL_TTL, "1")
        logger.info(
            "cancel_manager.soft_cancel_flag_set",
            thread_id=thread_id,
            ttl=_CANCEL_TTL,
        )
    except Exception as e:
        logger.warning("cancel_manager.redis_set_failed", thread_id=thread_id, error=str(e))

    return cancelled_task


# ─────────────────────────────────────────────────────────────────────────────
# 取消状态查询（Agent 节点软取消检查）
# ─────────────────────────────────────────────────────────────────────────────

async def is_cancel_requested(thread_id: str) -> bool:
    """
    检查 Redis 是否存在取消标志。
    在每个 agent_node 执行开始前调用，实现跨进程软取消。
    失败时返回 False（不阻塞正常执行流程）。
    """
    if not thread_id:
        return False
    try:
        r = await _get_redis()
        return bool(await r.exists(_cancel_key(thread_id)))
    except Exception as e:
        logger.warning("cancel_manager.redis_check_failed", thread_id=thread_id, error=str(e))
        return False


# ─────────────────────────────────────────────────────────────────────────────
# 清除取消标志（新请求开始时调用）
# ─────────────────────────────────────────────────────────────────────────────

async def clear_cancel(thread_id: str) -> None:
    """
    在新请求开始前清除上次可能残留的取消标志，确保新请求能正常执行。
    同时注销残留的已完成 Task 引用。
    """
    # 清除 Redis 标志
    try:
        r = await _get_redis()
        await r.delete(_cancel_key(thread_id))
    except Exception as e:
        logger.warning("cancel_manager.redis_clear_failed", thread_id=thread_id, error=str(e))

    # 清除已完成/取消的 Task 引用
    async with _lock:
        task = _task_registry.get(thread_id)
        if task and task.done():
            _task_registry.pop(thread_id, None)
