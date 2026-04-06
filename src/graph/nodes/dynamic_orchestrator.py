"""
动态编排器节点 — Layer 2：能力感知的负载均衡路由

触发条件：
    Supervisor 意图置信度 < settings.dynamic_orchestrator_confidence_threshold（默认 0.4）
    表示 LLM 无法高置信度匹配到已知的静态路由键时，启用动态能力搜索。

路由算法：
    1. 用 CapabilityRegistry.search(user_input) 获取语义相似的候选 Agent 列表
       （pgvector 余弦搜索 + 关键词降级）
    2. 用 AgentMonitor.get_all_states(candidates) 获取各候选 Agent 的负载状态
    3. 综合评分 = 语义相似度 × 负载因子（load_score 越低越优先）
    4. 选择综合评分最高的 Agent 路由
    5. 无合适候选时降级回 Supervisor 重新判断

负载因子公式：
    load_factor = max(0.1, 1.0 - load_state.load_score / 3.3)
    （load_score ≤ 3.3 时 factor ≥ 0.1，确保非零权重）

综合评分：
    final_score = similarity × load_factor

设计约束：
- 完全后向兼容：仅在 supervisor_confidence < threshold 时启用
- settings.dynamic_orchestrator_enabled = False 时此节点永不触发
- 动态路由到的 Agent 必须在 active_configs 中存在（防止路由到不存在的节点）
- 找不到合适候选时设 next_agent=None，由 Supervisor 再次处理
"""
from __future__ import annotations

from typing import Optional

import structlog

from src.graph.state import GraphState
from src.graph.harness.capability_registry import get_capability_registry
from src.graph.harness.agent_monitor import AgentMonitor
from src.observability.langfuse_client import tracer

logger = structlog.get_logger(__name__)


async def dynamic_orchestrator_node(state: GraphState) -> GraphState:
    """
    动态编排器节点。

    输入（来自 state）：
        user_input          — 用户原始输入（用于能力搜索）
        supervisor_confidence — Supervisor 的路由置信度（应 < threshold）
        trace_id            — 追踪 ID

    输出（追加到 state）：
        next_agent          — 动态选出的目标 Agent（或 None 降级到 supervisor）
        dynamic_routed      — 标记本次路由由动态编排器完成
        current_agent       — "dynamic_orchestrator"
    """
    user_input = state.get("user_input", "")
    trace_id = state.get("trace_id", "")
    supervisor_confidence = state.get("supervisor_confidence", 0.0)

    from src.config import settings

    with tracer.span(name="dynamic_orchestrator", trace_id=trace_id) as span:
        span.event(
            "dynamic_orchestrator.triggered",
            confidence=supervisor_confidence,
            threshold=settings.dynamic_orchestrator_confidence_threshold,
        )

        # ── 1. 获取活跃 Agent 配置 ────────────────────────────────────
        try:
            from src.graph.builder import get_active_configs
            active_configs = get_active_configs()
        except Exception:
            active_configs = {}

        if not active_configs:
            logger.warning(
                "dynamic_orchestrator.no_active_agents",
                hint="active_configs 为空，回退到 supervisor",
            )
            return {
                **state,
                "current_agent": "dynamic_orchestrator",
                "dynamic_routed": False,
                "next_agent": None,
            }

        # ── 2. 语义能力搜索 ────────────────────────────────────────────
        registry = get_capability_registry()
        top_k = min(5, len(active_configs))

        try:
            candidates = await registry.search(
                query=user_input,
                top_k=top_k,
                active_configs=active_configs,
            )
        except Exception as e:
            logger.warning("dynamic_orchestrator.search_failed", error=str(e))
            candidates = []

        if not candidates:
            logger.info(
                "dynamic_orchestrator.no_candidates",
                query=user_input[:100],
            )
            return {
                **state,
                "current_agent": "dynamic_orchestrator",
                "dynamic_routed": False,
                "next_agent": None,
            }

        # ── 3. 负载状态查询 ────────────────────────────────────────────
        candidate_names = [c.agent_name for c in candidates]
        try:
            load_states = await AgentMonitor.get_all_states(candidate_names)
        except Exception as e:
            logger.debug("dynamic_orchestrator.load_query_failed", error=str(e))
            load_states = {}

        # ── 4. 综合评分 ────────────────────────────────────────────────
        best_agent: Optional[str] = None
        best_score: float = -1.0

        scored_log = []
        for match in candidates:
            name = match.agent_name
            # 只路由到 active_configs 中真实存在的 Agent
            if name not in active_configs:
                continue

            similarity = match.similarity
            load_state = load_states.get(name)
            if load_state:
                # load_score 范围约 0-3.3，归一化到负载因子 [0.1, 1.0]
                load_factor = max(0.1, 1.0 - load_state.load_score / 3.3)
            else:
                load_factor = 0.7   # 无数据时使用中等负载因子

            final_score = similarity * load_factor
            scored_log.append((name, similarity, load_factor, final_score))

            if final_score > best_score:
                best_score = final_score
                best_agent = name

        logger.info(
            "dynamic_orchestrator.scored",
            candidates=scored_log,
            winner=best_agent,
            best_score=round(best_score, 3),
        )
        span.event(
            "dynamic_orchestrator.routed",
            winner=best_agent,
            best_score=best_score,
            candidate_count=len(candidates),
        )

        if best_agent is None:
            return {
                **state,
                "current_agent": "dynamic_orchestrator",
                "dynamic_routed": False,
                "next_agent": None,
            }

        return {
            **state,
            "current_agent": "dynamic_orchestrator",
            "next_agent": best_agent,
            "intent": best_agent,
            "dynamic_routed": True,
        }
