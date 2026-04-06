"""
统一 LLM Provider — 由 .env 中 LLM_PROVIDER / LLM_* 配置决定实际使用的模型。

支持：
  anthropic — 官方 Anthropic SDK（claude-opus-4-6 等）
  openai    — OpenAI SDK + 任何兼容接口
              （GPT-4o / Gemini / Azure OpenAI / Ollama / 国内中转等）

Embedding 始终使用 OpenAI-compatible 接口。
"""
from __future__ import annotations

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage

from src.config import settings
from src.llm.base import LLMProvider


class UnifiedProvider(LLMProvider):
    """
    根据 LLM_PROVIDER 配置动态路由到 Anthropic 或 OpenAI-compatible 后端。
    外部调用方无需感知底层 SDK 差异。
    """

    @property
    def name(self) -> str:
        return f"{settings.llm_provider}/{settings.llm_model}"

    @property
    def context_window(self) -> int:
        return settings.llm_context_window

    def get_chat_model(self, **kwargs) -> BaseChatModel:
        provider = settings.llm_provider.lower()
        api_key = settings.llm_api_key.get_secret_value()
        base_url = settings.llm_base_url or None
        model = settings.llm_model
        temperature = kwargs.get("temperature", 0.1)
        max_tokens = kwargs.get("max_tokens", 4096)

        if provider == "anthropic":
            from langchain_anthropic import ChatAnthropic
            extra = {}
            if base_url:
                extra["base_url"] = base_url
            return ChatAnthropic(
                model=model,
                api_key=api_key,
                max_tokens=max_tokens,
                temperature=temperature,
                streaming=True,   # 开启 token 流，让 astream_events 捕获 on_chat_model_stream
                **extra,
            )

        # openai 及所有兼容接口
        from langchain_openai import ChatOpenAI
        extra = {}
        if base_url:
            extra["base_url"] = base_url
        return ChatOpenAI(
            model=model,
            api_key=api_key,
            max_tokens=max_tokens,
            temperature=temperature,
            streaming=True,       # 开启 token 流，让 astream_events 捕获 on_chat_model_stream
            **extra,
        )

    def get_embedding_model(self):
        from langchain_openai import OpenAIEmbeddings
        # EMBEDDING_API_KEY 为空时回退到 LLM_API_KEY（openai provider 同一个 key）
        emb_key = settings.embedding_api_key.get_secret_value() or \
                  settings.llm_api_key.get_secret_value()
        emb_base_url = settings.embedding_base_url or settings.llm_base_url or None
        extra = {}
        if emb_base_url:
            extra["base_url"] = emb_base_url
        return OpenAIEmbeddings(
            model=settings.embedding_model,
            api_key=emb_key,
            dimensions=settings.memory_embedding_dim,
            **extra,
        )

    def count_tokens(self, messages: list[BaseMessage]) -> int:
        total_chars = sum(len(str(m.content)) for m in messages)
        return max(1, total_chars // 4)

    def estimate_cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens * settings.llm_price_input_per_1m
            + output_tokens * settings.llm_price_output_per_1m
        ) / 1_000_000
