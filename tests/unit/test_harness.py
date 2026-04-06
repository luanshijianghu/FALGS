"""
单元测试 — Harness 工程化中间件
"""
from __future__ import annotations

import pytest

from src.graph.harness.cost_breaker import CostBreaker, CostBudgetExceeded
from src.graph.harness.context_trimmer import trim_messages


class TestCostBreaker:
    def test_within_budget_passes(self):
        breaker = CostBreaker(budget_usd=1.0)
        breaker.check(0.5)  # 无异常

    def test_exceed_budget_raises(self):
        breaker = CostBreaker(budget_usd=1.0)
        with pytest.raises(CostBudgetExceeded) as exc_info:
            breaker.check(1.5)
        assert exc_info.value.current_cost == 1.5
        assert exc_info.value.budget == 1.0

    def test_remaining_budget(self):
        breaker = CostBreaker(budget_usd=2.0)
        assert breaker.remaining_budget(0.5) == 1.5
        assert breaker.remaining_budget(3.0) == 0.0


class TestContextTrimmer:
    def _make_messages(self, count: int):
        from langchain_core.messages import HumanMessage, AIMessage
        messages = []
        for i in range(count):
            if i % 2 == 0:
                messages.append(HumanMessage(content=f"用户消息 {i}"))
            else:
                messages.append(AIMessage(content=f"AI 回复 {i}"))
        return messages

    def test_no_trim_when_below_threshold(self):
        messages = self._make_messages(5)
        result = trim_messages(messages, current_tokens=10000)
        assert result == messages  # token_max=128000 时，10000/128000 < 0.8

    def test_level1_trim_at_80_percent(self):
        from src.config import settings
        messages = self._make_messages(30)
        # 模拟 85% 使用率
        tokens = int(settings.token_max * 0.85)
        result = trim_messages(messages, current_tokens=tokens)
        # 第一级：保留最近 20 条
        assert len(result) <= 20

    def test_system_messages_preserved(self):
        from langchain_core.messages import SystemMessage, HumanMessage
        from src.config import settings
        messages = [
            SystemMessage(content="系统提示词"),
            *[HumanMessage(content=f"消息 {i}") for i in range(30)],
        ]
        tokens = int(settings.token_max * 0.97)
        result = trim_messages(messages, current_tokens=tokens)
        # SystemMessage 始终保留
        assert any(isinstance(m, SystemMessage) for m in result)
