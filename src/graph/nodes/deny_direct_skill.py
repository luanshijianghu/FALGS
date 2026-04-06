"""
deny_direct_skill 节点 — 直接 Skill 调用权限拒绝

触发场景：
1. 用户请求调用公共 Skill（无 Agent 归属），但当前角色不是 admin
2. 用户请求调用的 Skill 不存在
"""
from __future__ import annotations

import structlog

from src.graph.state import GraphState

logger = structlog.get_logger(__name__)


async def deny_direct_skill_node(state: GraphState) -> GraphState:
    intent = state.get("intent", "")
    user_role = state.get("user_role", "")

    # 从 intent 提取 skill 名称（格式：skill_direct:{skill_name} 或 deny_direct_skill）
    skill_name = ""
    if "skill_direct:" in intent:
        skill_name = intent.split("skill_direct:", 1)[1]

    if skill_name:
        # 区分"不存在"和"无权限"两种情况
        reason = state.get("_deny_reason", "")
        if reason == "not_found":
            message = f"技能 [{skill_name}] 不存在，请检查技能名称是否正确。"
        else:
            message = (
                f"权限不足：直接调用公共技能 [{skill_name}] 需要 admin 角色。"
                f"当前角色：{user_role or '未知'}。"
            )
    else:
        message = "权限不足：无法直接调用该技能。"

    logger.info(
        "deny_direct_skill",
        skill=skill_name,
        user_role=user_role,
        intent=intent,
    )

    return {
        **state,
        "current_agent": "deny_direct_skill",
        "final_response": message,
    }
