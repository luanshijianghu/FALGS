"""
A2A（Agent-to-Agent）协作工具 — AgentType 枚举防幻觉
"""
from __future__ import annotations

from enum import Enum
from typing import Any

import structlog
from langchain_core.tools import tool
from pydantic import BaseModel, Field

logger = structlog.get_logger(__name__)

# A2A 最大调用深度，防止循环调用
_MAX_A2A_DEPTH = 3


class AgentType(str, Enum):
    """
    可协作的 Agent 类型枚举 — 使用枚举防止 LLM 幻觉出不存在的 Agent
    """
    ALARM_ADMIN = "alarm_admin"
    ASSET_ADMIN = "asset_admin"
    RULE_ADMIN = "rule_admin"


class A2ARequest(BaseModel):
    target_agent: AgentType = Field(description="目标 Agent 类型")
    query: str = Field(description="发给目标 Agent 的问题或请求", max_length=2000)
    context: dict = Field(default_factory=dict, description="附加上下文信息")


class A2AResponse(BaseModel):
    target_agent: str
    result: str
    success: bool
    error: str = ""


def create_a2a_tool(current_agent: str, a2a_depth: int):
    """
    工厂函数：创建绑定了当前 Agent 上下文的 A2A 工具。
    depth 检查防止无限递归。
    """

    @tool("request_collaboration", args_schema=A2ARequest)
    async def request_collaboration(
        target_agent: AgentType,
        query: str,
        context: dict = {},
    ) -> str:
        """向另一个专业 Agent 发起协作请求"""
        if a2a_depth >= _MAX_A2A_DEPTH:
            logger.warning(
                "a2a.depth_exceeded",
                depth=a2a_depth,
                from_agent=current_agent,
                target=target_agent,
            )
            return f"A2A 调用深度超限（最大 {_MAX_A2A_DEPTH}），无法继续协作"

        logger.info(
            "a2a.request",
            from_agent=current_agent,
            to_agent=target_agent.value,
            depth=a2a_depth + 1,
        )

        # 实际调用在 agent 节点内处理（通过 state.a2a_requests 队列）
        # 此处返回占位符，由图的 a2a_coordinator 节点处理
        return f"[A2A协作请求已发送给 {target_agent.value}，等待结果]"

    return request_collaboration
