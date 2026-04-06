"""
集成测试 — 基础图流转（需要 LLM API Key 配置）
"""
from __future__ import annotations

import pytest


@pytest.mark.asyncio
@pytest.mark.integration
async def test_graph_compiles():
    """验证图可以成功编译"""
    from src.graph.builder import compile_graph
    graph = await compile_graph()
    assert graph is not None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_rule_router_to_alarm_no_llm():
    """
    规则路由 → 告警 Agent（不调用 LLM，仅测试图流转）
    注意：需要配置 ANTHROPIC_API_KEY 才能运行
    """
    import os
    if not os.getenv("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY 未配置")

    from src.graph.builder import compile_graph
    from src.graph.state import initial_state
    from src.config import settings

    graph = await compile_graph()
    state = initial_state(
        thread_id="test-thread-001",
        user_id="test-user-001",
        user_role="operator",
        user_input="查询最近1小时内的严重告警",
        trace_id="test-trace-001",
    )

    config = {
        "configurable": {"thread_id": "test-thread-001"},
        "recursion_limit": settings.langgraph_recursion_limit,
    }

    result = await graph.ainvoke(state, config=config)

    assert result.get("final_response"), "应该有最终响应"
    assert result.get("current_agent"), "应该记录当前 Agent"
