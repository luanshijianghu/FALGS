"""
单元测试 — LangGraph 规则路由与条件边
"""
from __future__ import annotations

import pytest

from src.graph.state import initial_state


class TestRuleRouter:
    @pytest.mark.asyncio
    async def test_alarm_keyword_routes_to_alarm(self):
        from src.graph.nodes.rule_router import rule_router_node
        state = initial_state("t1", "u1", "viewer", "查询今天的告警信息", "trace-1")
        result = await rule_router_node(state)
        assert result["next_agent"] == "alarm"

    @pytest.mark.asyncio
    async def test_asset_keyword_routes_to_asset(self):
        from src.graph.nodes.rule_router import rule_router_node
        state = initial_state("t1", "u1", "viewer", "查询服务器资产列表", "trace-1")
        result = await rule_router_node(state)
        assert result["next_agent"] == "asset"

    @pytest.mark.asyncio
    async def test_rule_keyword_routes_to_rule(self):
        from src.graph.nodes.rule_router import rule_router_node
        state = initial_state("t1", "u1", "viewer", "修改告警规则阈值", "trace-1")
        result = await rule_router_node(state)
        assert result["next_agent"] == "rule"

    @pytest.mark.asyncio
    async def test_unknown_input_routes_to_none(self):
        from src.graph.nodes.rule_router import rule_router_node
        state = initial_state("t1", "u1", "viewer", "你好，请问今天天气怎么样", "trace-1")
        result = await rule_router_node(state)
        assert result["next_agent"] is None  # 交给 Supervisor

    @pytest.mark.asyncio
    async def test_exact_command_routing(self):
        from src.graph.nodes.rule_router import rule_router_node
        state = initial_state("t1", "u1", "viewer", "/alarm show all", "trace-1")
        result = await rule_router_node(state)
        assert result["next_agent"] == "alarm"


class TestEdgeFunctions:
    def test_route_after_rule_router_with_agent(self):
        from src.graph.edges import route_after_rule_router
        state = {"next_agent": "alarm", "user_input": ""}
        assert route_after_rule_router(state) == "alarm"

    def test_route_after_rule_router_without_agent(self):
        from src.graph.edges import route_after_rule_router
        state = {"next_agent": None, "user_input": ""}
        assert route_after_rule_router(state) == "supervisor"

    def test_route_after_reviewer_pass(self):
        from src.graph.edges import route_after_reviewer
        state = {"q_score": 0.92, "retry_count": 0, "current_agent": "alarm_agent"}
        assert route_after_reviewer(state) == "memory_agent"

    def test_route_after_reviewer_retry(self):
        from src.graph.edges import route_after_reviewer
        state = {"q_score": 0.75, "retry_count": 1, "current_agent": "alarm_agent"}
        result = route_after_reviewer(state)
        assert result == "alarm_agent"

    def test_route_after_reviewer_hitl(self):
        from src.graph.edges import route_after_reviewer
        state = {"q_score": 0.60, "retry_count": 3, "current_agent": "alarm_agent"}
        assert route_after_reviewer(state) == "hitl"
