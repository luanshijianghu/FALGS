"""
Anthropic Claude 提供商实现 — claude-opus-4-6 / claude-sonnet-4-6
"""
from __future__ import annotations

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage

from src.config import settings
from src.llm.base import LLMProvider



class AnthropicProvider(LLMProvider):
    """Anthropic Claude 提供商"""

    def __init__(self, model: str | None = None):
        self._model = model or settings.anthropic_primary_model
        self._api_key = settings.anthropic_api_key.get_secret_value()
        self._base_url = settings.anthropic_base_url or None

    @property
    def name(self) -> str:
        return f"anthropic/{self._model}"

    @property
    def context_window(self) -> int:
        return settings.anthropic_context_window

    def get_chat_model(self, **kwargs) -> BaseChatModel:
        extra = {}
        if self._base_url:
            extra["base_url"] = self._base_url
        return ChatAnthropic(
            model=self._model,
            api_key=self._api_key,
            max_tokens=kwargs.get("max_tokens", 4096),
            temperature=kwargs.get("temperature", 0.1),
            **extra,
        )

    def get_embedding_model(self):
        # Anthropic 暂不提供官方 embedding API，使用 OpenAI 作为 embedding 后端
        from langchain_openai import OpenAIEmbeddings
        extra = {}
        base_url = settings.embedding_base_url or settings.openai_base_url or None
        if base_url:
            extra["base_url"] = base_url
        return OpenAIEmbeddings(
            model=settings.embedding_model,
            api_key=settings.openai_api_key.get_secret_value(),
            dimensions=settings.memory_embedding_dim,
            **extra,
        )

    def count_tokens(self, messages: list[BaseMessage]) -> int:
        """简单估算：平均每个字符 0.25 Token"""
        total_chars = sum(len(str(m.content)) for m in messages)
        return max(1, total_chars // 4)

    def estimate_cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens * settings.anthropic_price_input_per_1m
            + output_tokens * settings.anthropic_price_output_per_1m
        ) / 1_000_000
