"""
HITL（Human-In-The-Loop）中断节点
"""
from __future__ import annotations

import structlog
from langchain_core.messages import AIMessage

from src.graph.state import GraphState

logger = structlog.get_logger(__name__)


async def hitl_node(state: GraphState) -> GraphState:
    """
    人工介入节点。

    触发条件：
    1. Reviewer 评分连续 3 次未达标
    2. Agent 明确判定需要人工确认
    3. 成本预算超限

    LangGraph interrupt_before=["hitl"] 会在此节点前暂停执行，
    等待外部通过 /sessions/{thread_id}/resume 接口注入人工回复。
    """
    hitl_reason = state.get("hitl_reason", "需要人工介入")
    hitl_response = state.get("hitl_response")

    if hitl_response:
        origin_agent = state.get("hitl_origin_agent", "")
        logger.info("hitl.resumed", reason=hitl_reason, origin_agent=origin_agent)

        # 判断人工回复语义：
        # - 简单确认词（"确认"/"通过"/"ok" 等）→ 注入 reviewer_hints，路由回原 Agent 重试
        # - 有实质内容（>10字）→ 直接作为最终答案返回
        _CONFIRM_WORDS = {"确认", "通过", "ok", "yes", "是", "同意", "继续", "执行", "approve"}
        is_confirm = hitl_response.strip().lower() in _CONFIRM_WORDS

        if is_confirm:
            # 人工确认"接受当前答案" → 直接进入记忆存储，不再重试
            # 保留 Agent 已生成的 final_response，加一条确认标注
            current_response = state.get("final_response", "")
            logger.info("hitl.confirmed_accept", origin_agent=origin_agent)
            return {
                **state,
                "hitl_required": False,
                "hitl_response": None,
                "next_agent": "",       # 不路由回 Agent
                "final_response": current_response,
                "messages": state.get("messages", []) + [
                    AIMessage(content=f"[人工已确认接受] {current_response}")
                ],
            }

        # 有实质内容的人工回复 → 直接作为最终答案
        return {
            **state,
            "hitl_required": False,
            "hitl_response": None,
            "next_agent": "",
            "final_response": hitl_response,
            "messages": state.get("messages", []) + [
                AIMessage(content=f"[人工处理] {hitl_response}")
            ],
        }

    # 等待人工介入（图在此暂停）
    logger.warning("hitl.waiting", reason=hitl_reason, thread_id=state.get("thread_id"))

    thread_id = state.get("thread_id", "")
    wait_message = (
        f"当前问题需要人工专家处理：{hitl_reason}\n"
        f"请等待运维人员介入，或通过 /sessions/{thread_id}/resume 接口提供回答。"
    )

    return {
        **state,
        "hitl_required": True,
        "final_response": wait_message,
        "messages": state.get("messages", []) + [AIMessage(content=wait_message)],
    }
