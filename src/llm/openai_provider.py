"""
OpenAI 提供商实现 — GPT-4o（备用）
"""
from __future__ import annotations

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_openai import ChatOpenAI, OpenAIEmbeddings

from src.config import settings
from src.llm.base import LLMProvider



class OpenAIProvider(LLMProvider):
    """OpenAI GPT 提供商（主备切换备选）"""

    def __init__(self, model: str | None = None):
        self._model = model or settings.openai_model
        self._api_key = settings.openai_api_key.get_secret_value()
        self._base_url = settings.openai_base_url or None

    @property
    def name(self) -> str:
        return f"openai/{self._model}"

    @property
    def context_window(self) -> int:
        return settings.openai_context_window

    def get_chat_model(self, **kwargs) -> BaseChatModel:
        extra = {}
        if self._base_url:
            extra["base_url"] = self._base_url
        return ChatOpenAI(
            model=self._model,
            api_key=self._api_key,
            max_tokens=kwargs.get("max_tokens", 4096),
            temperature=kwargs.get("temperature", 0.1),
            **extra,
        )

    def get_embedding_model(self):
        extra = {}
        # embedding_base_url 优先；未配置时降级使用聊天服务的 base_url
        base_url = settings.embedding_base_url or self._base_url or None
        if base_url:
            extra["base_url"] = base_url
        return OpenAIEmbeddings(
            model=settings.embedding_model,
            api_key=self._api_key,
            # Matryoshka 降维：text-embedding-3-large 原生 3072 维，通过此参数截断到
            # memory_embedding_dim（默认 1536），使 pgvector IVFFlat 索引可正常工作
            dimensions=settings.memory_embedding_dim,
            **extra,
        )

    def count_tokens(self, messages: list[BaseMessage]) -> int:
        total_chars = sum(len(str(m.content)) for m in messages)
        return max(1, total_chars // 4)

    def estimate_cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens * settings.openai_price_input_per_1m
            + output_tokens * settings.openai_price_output_per_1m
        ) / 1_000_000
