"""
Memory Strategy Selector — 记忆竞速调度节点

职责：
1. 门控判断：confidence < threshold AND 分析意图关键词 AND a2a_depth == 0
2. 并行预取 N 个分支的记忆上下文（Recent-Local / LongTerm-Global / CrossAgent）
3. 将预取结果写入 state.memory_race_branches，由边函数 route_after_memory_selector 读取后发出 Send
4. AdaptiveSemaphore 积压 ≥ threshold 时退化为 N=1（单路径直接注入，不竞速）

分支策略：
  Branch 1 - recent_local:    7天内 + 当前 user_id（最新经验优先）
  Branch 2 - longterm_global: 无时间限制 + 当前 user_id（深度知识）
  Branch 3 - cross_agent:     其他 Agent 写入的 memory（跨域专家经验）
                               仅当 memory_race_n >= 3 时启用
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog

from src.config import get_settings
from src.graph.state import GraphState

logger = structlog.get_logger(__name__)
settings = get_settings()

# ── 分析意图关键词（触发竞速的语义条件）──────────────────────────
_ANALYSIS_KEYWORDS = frozenset([
    "分析", "诊断", "排查", "调查", "原因", "为什么", "怎么",
    "趋势", "对比", "历史", "回顾", "评估", "建议", "优化",
    "根因", "故障", "异常", "预测", "报告", "统计", "汇总",
])


def _should_trigger_race(state: GraphState) -> bool:
    """门控判断：满足所有条件时触发记忆竞速"""
    if not settings.memory_race_enabled:
        return False

    # 仅在 a2a_depth == 0 时触发（防止子 Agent 递归放大成本）
    if state.get("a2a_depth", 0) != 0:
        return False

    # Memory Race 路径不允许重叠触发（已在竞速中）
    if state.get("memory_race_enabled"):
        return False

    # 置信度门控
    confidence = state.get("agent_confidence", 1.0)
    if confidence >= settings.memory_race_confidence_threshold:
        return False

    # 意图关键词门控
    user_input = state.get("user_input", "").lower()
    if not any(kw in user_input for kw in _ANALYSIS_KEYWORDS):
        return False

    return True


async def _fetch_branch_memories(
    user_id: str,
    query: str,
    branch_id: str,
    top_k: int,
    current_agent: str,
) -> list[dict]:
    """获取指定分支的记忆上下文，异常时返回空列表（Fail-Safe）"""
    try:
        from src.memory.pgvector_store import PGVectorMemoryStore
        from src.db.session import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            store = PGVectorMemoryStore()

            if branch_id == "recent_local":
                cutoff = datetime.now(tz=timezone.utc) - timedelta(
                    days=settings.memory_race_recent_days
                )
                return await store.search(
                    db=db,
                    user_id=user_id,
                    query=query,
                    top_k=top_k,
                    created_after=cutoff,
                )

            elif branch_id == "longterm_global":
                return await store.search(
                    db=db,
                    user_id=user_id,
                    query=query,
                    top_k=top_k,
                )

            elif branch_id == "cross_agent":
                # 跨 Agent：检索其他 Agent 写入的 context/lesson 类记忆
                results = await store.search(
                    db=db,
                    user_id=user_id,
                    query=query,
                    top_k=top_k,
                )
                # 排除当前 Agent 自己写入的记忆（其已包含在 longterm 中）
                return [r for r in results if r.get("source_agent") != current_agent]

    except Exception as e:
        logger.warning(
            "memory_strategy_selector.branch_fetch_failed",
            branch=branch_id,
            error=str(e),
        )
        return []

    return []


async def memory_strategy_selector_node(state: GraphState) -> dict[str, Any]:
    """
    记忆策略选择节点。

    不触发竞速时：返回 memory_race_branches=[]，边函数正常路由到目标 Agent。
    触发竞速时：  返回 memory_race_branches=[{branch_id, memories}, ...]，
                 边函数 route_after_memory_selector 读取后发出 N 个 Send。
    """
    if not _should_trigger_race(state):
        logger.debug(
            "memory_strategy_selector.skip",
            confidence=state.get("agent_confidence"),
            a2a_depth=state.get("a2a_depth", 0),
        )
        return {"memory_race_branches": [], "memory_race_enabled": False}

    user_id = state.get("user_id", "")
    user_input = state.get("user_input", "")
    current_agent = state.get("current_agent", "")
    top_k = settings.memory_race_top_k
    n = settings.memory_race_n

    # ── AdaptiveSemaphore 积压检测 ───────────────────────────────
    try:
        from src.graph.harness.agent_monitor import AgentMonitor
        monitor = AgentMonitor()
        all_states = await monitor.get_all_states()
        total_queue = sum(s.get("queue_depth", 0) for s in all_states.values())
        if total_queue >= settings.memory_race_sem_degrade_threshold:
            logger.info(
                "memory_strategy_selector.degrade_n1",
                queue_depth=total_queue,
                threshold=settings.memory_race_sem_degrade_threshold,
            )
            n = 1
    except Exception:
        pass

    # ── 退化模式（N=1）：直接注入 longterm_global，不竞速 ─────────
    if n == 1:
        memories = await _fetch_branch_memories(
            user_id, user_input, "longterm_global", top_k, current_agent
        )
        return {
            "injected_memory_context": memories,
            "memory_race_branches": [],
            "memory_race_enabled": False,
        }

    # ── 并行预取各分支记忆 ────────────────────────────────────────
    branch_ids = ["recent_local", "longterm_global"]
    if n >= 3:
        branch_ids.append("cross_agent")

    fetch_tasks = [
        _fetch_branch_memories(user_id, user_input, bid, top_k, current_agent)
        for bid in branch_ids
    ]
    branch_memories: list[list[dict]] = await asyncio.gather(*fetch_tasks)

    actual_n = len(branch_ids)
    branches = [
        {"branch_id": bid, "memories": mems}
        for bid, mems in zip(branch_ids, branch_memories)
    ]

    logger.info(
        "memory_strategy_selector.race_prepared",
        user_id=user_id,
        n=actual_n,
        branches=branch_ids,
        branch_sizes=[len(m["memories"]) for m in branches],
    )

    return {
        "memory_race_branches": branches,
        "memory_race_expected_n": actual_n,
        "memory_race_enabled": True,
    }
