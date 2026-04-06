"""
LLM 提供商抽象基类
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage


class LLMProvider(ABC):
    """LLM 提供商抽象接口"""

    @property
    @abstractmethod
    def name(self) -> str:
        """提供商名称"""
        ...

    @property
    @abstractmethod
    def context_window(self) -> int:
        """模型上下文窗口大小（Token 数），用于裁剪阈值计算"""
        ...

    @abstractmethod
    def get_chat_model(self, **kwargs) -> BaseChatModel:
        """返回 LangChain ChatModel 实例"""
        ...

    @abstractmethod
    def get_embedding_model(self):
        """返回嵌入模型（用于长期记忆）"""
        ...

    @abstractmethod
    def count_tokens(self, messages: list[BaseMessage]) -> int:
        """估算消息列表的 Token 数量"""
        ...

    @abstractmethod
    def estimate_cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        """估算 USD 成本"""
        ...

    def thinking_budget_for_score(self, complexity_score: float) -> int:
        """
        根据复杂度分值返回 Extended Thinking 预算 Token 数。

        默认实现：返回 0（不启用 Extended Thinking）。
        支持 Extended Thinking 的 Provider（如 Claude）可覆盖此方法。

        返回值含义：
          0          → 不启用 Extended Thinking
          1024~N     → 启用，并分配 N 个思考 Token 预算
        """
        return 0
