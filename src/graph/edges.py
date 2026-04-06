"""
LangGraph 条件边函数 — 路由决策逻辑
"""
from __future__ import annotations

from typing import Callable, Union

from langgraph.types import Send

from src.graph.state import GraphState


def route_after_rule_router(state: GraphState) -> str:
    """规则路由器后路由（快速路径绕过 LLM）"""
    next_agent = state.get("next_agent")
    if next_agent:
        return next_agent
    return "supervisor"


def make_supervisor_router(route_key_map: dict[str, str]) -> Callable[[GraphState], str]:
    """
    动态路由表工厂：根据 route_key_map 生成 Supervisor 后路由函数。

    route_key_map 示例：
      {"alarm": "alarm_admin", "asset": "asset_admin", "rule": "rule_admin"}

    动态编排器触发条件（Layer 2）：
      settings.dynamic_orchestrator_enabled=True
      且 supervisor_confidence < settings.dynamic_orchestrator_confidence_threshold
      且 intent 未命中任何已知路由目标（unknown/空）
    """
    def route_after_supervisor(state: GraphState) -> str:
        """Supervisor 意图路由后选择业务 Agent"""
        if state.get("hitl_required"):
            return "hitl"

        intent = state.get("next_agent") or state.get("intent", "")

        # parallel_planner 是特殊节点，不在 route_key_map 中，直接返回
        if intent == "parallel_planner":
            return "parallel_planner"

        # dynamic_orchestrator 已处理的情况（二次路由），直接按 intent 转发
        if state.get("dynamic_routed"):
            return route_key_map.get(intent, intent) if intent in route_key_map else intent

        # Layer 2：低置信度 + 未知意图 → 尝试动态编排器
        from src.config import settings
        if (
            settings.dynamic_orchestrator_enabled
            and state.get("supervisor_confidence", 1.0)
                < settings.dynamic_orchestrator_confidence_threshold
            and intent not in route_key_map
            and intent not in ("parallel_planner", "hitl")
        ):
            return "dynamic_orchestrator"

        return route_key_map.get(intent, "supervisor")

    return route_after_supervisor


def make_memory_selector_router(route_key_map: dict[str, str]) -> Callable:
    """
    memory_strategy_selector 后路由工厂。

    - memory_race_branches 非空：发出 N 个 Send，各分支携带不同 injected_memory_context
    - memory_race_branches 为空：按 next_agent/intent 正常路由到目标 Agent
    """
    def route_after_memory_selector(state: GraphState) -> Union[str, list[Send]]:
        branches: list[dict] = state.get("memory_race_branches", [])
        next_agent = state.get("next_agent") or state.get("intent", "")
        target_node = route_key_map.get(next_agent, next_agent)

        if branches and state.get("memory_race_enabled"):
            # Fan-out：为每个分支发出独立 Send，各自携带不同 injected_memory_context
            sends: list[Send] = []
            for branch in branches:
                branch_state = {
                    **state,
                    "injected_memory_context": branch["memories"],
                    "memory_race_branch_id": branch["branch_id"],
                    "memory_race_enabled": True,
                    # 清空上轮结果，防止 operator.add 污染
                    "memory_race_results": [],
                    # 清理并行执行上下文
                    "parallel_results": [],
                    # messages 保留（Agent 需要对话历史才能正确生成回答）
                    # 各竞速分支的 agent 节点在 race 路径下会 pop("messages")，
                    # 不向父 state 写入 messages，故不会因 operator.add 造成重复积累
                    "final_response": "",
                    "retry_count": 0,
                    "reviewer_feedback": "",
                    "reviewer_hints": [],
                    # 清空 branches 避免递归触发
                    "memory_race_branches": [],
                }
                sends.append(Send(target_node, branch_state))
            return sends

        # 不竞速：直接路由到目标 Agent
        return target_node or "supervisor"

    return route_after_memory_selector


def route_after_agent(state: GraphState) -> str:
    """业务 Agent 执行后路由"""
    # 用户主动取消 → 直接结束，不进入 Reviewer
    if state.get("cancelled"):
        return "cancelled"

    # Memory Race 竞速分支 → 汇入聚合器（fan-in）
    if state.get("memory_race_branch_id") and state.get("memory_race_enabled"):
        return "memory_race_aggregator"

    # P3：Send 并行子执行 → 汇入聚合器（fan-in）
    if state.get("parallel_task_id"):
        return "parallel_aggregator"

    # 有技能需要执行
    if state.get("skill_name"):
        return "skill_executor"

    # 有 A2A 协作请求
    if state.get("a2a_requests"):
        return "a2a_coordinator"

    # 进入 Reviewer 评审
    return "reviewer"


def route_after_reviewer(state: GraphState) -> str:
    """Reviewer 评分后路由"""
    q_score = state.get("q_score", 0.0)
    retry_count = state.get("retry_count", 0)

    from src.config import settings

    if q_score >= 0.90:
        return "memory_agent"  # 评分通过 → 写入记忆 → 输出

    if retry_count >= settings.langgraph_max_retry:
        return "hitl"  # 超过重试次数 → 人工介入

    # 重试：非业务 Agent 节点（编排/路由节点）不可直接重跑 → 降级到 supervisor
    _NON_RETRYABLE = frozenset({
        "parallel_planner", "a2a_coordinator", "rule_router",
        "memory_strategy_selector", "memory_race_aggregator",
    })
    current_agent = state.get("current_agent", "supervisor")
    if not current_agent or current_agent in _NON_RETRYABLE:
        return "supervisor"
    return current_agent


def route_after_hitl(state: GraphState) -> str:
    """
    HITL 处理后路由：
    - next_agent 有值 → 路由回原 Agent（仅高风险 Skill 审核场景）
    - next_agent 为空 → memory_agent（人工确认/实质回复，保存记忆后结束）
    - hitl_required 仍为 True → wait（暂停等待）
    """
    if not state.get("hitl_required"):
        next_agent = state.get("next_agent", "")
        if next_agent:
            return next_agent
        return "memory_agent"
    return "wait"
