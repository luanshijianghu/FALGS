"""
ConfigurableProvider — 由 ModelConfig 驱动的 LLMProvider 实现

与 UnifiedProvider 的区别：
  UnifiedProvider    → 从 settings（.env）读取配置，全局单例
  ConfigurableProvider → 从 ModelConfig（llm_models.yaml 条目）读取配置，
                         每个模型档位一个实例
"""
from __future__ import annotations

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage

from src.llm.base import LLMProvider
from src.llm.model_config import ModelConfig


class ConfigurableProvider(LLMProvider):
    """
    由显式 ModelConfig 驱动的 LLM Provider。
    支持 anthropic 和 openai（及所有兼容接口）。
    """

    def __init__(self, cfg: ModelConfig) -> None:
        self._cfg = cfg

    @property
    def name(self) -> str:
        return f"{self._cfg.provider}/{self._cfg.model}"

    @property
    def context_window(self) -> int:
        return self._cfg.context_window

    def thinking_budget_for_score(self, complexity_score: float) -> int:
        """
        根据复杂度分值计算 Extended Thinking 预算 Token 数。

        线性映射规则：
          complexity_score < 0.4          → 0（不开启，复杂度不足以值得额外思考开销）
          0.4 ≤ complexity_score ≤ 1.0   → [1024, thinking_budget_max] 线性插值
          thinking_budget_max = 0         → 始终返回 0（模型未配置 Extended Thinking）

        Claude Extended Thinking 最小预算为 1024 Token。
        """
        max_budget = self._cfg.thinking_budget_max
        if max_budget <= 0 or complexity_score < 0.4:
            return 0
        # 线性插值：score=0.4 → 1024；score=1.0 → thinking_budget_max
        budget = int(1024 + (complexity_score - 0.4) / 0.6 * (max_budget - 1024))
        return max(1024, min(max_budget, budget))

    def get_chat_model(self, **kwargs) -> BaseChatModel:
        provider = self._cfg.provider.lower()
        api_key = self._cfg.api_key
        base_url = self._cfg.base_url or None
        model = self._cfg.model
        temperature = kwargs.get("temperature", 0.1)
        max_tokens = kwargs.get("max_tokens", 4096)

        # Extended Thinking 参数（仅 Claude 模型支持）
        # thinking_budget > 0 时：强制 temperature=1（Claude API 要求），
        # 并扩大 max_tokens（预算 + 输出 Token，避免截断）
        thinking_budget: int = int(kwargs.get("thinking_budget", 0))
        thinking_extra_body: dict | None = None
        if thinking_budget > 0:
            thinking_extra_body = {
                "thinking": {"type": "enabled", "budget_tokens": thinking_budget}
            }
            temperature = 1        # Claude Extended Thinking 强制要求 temperature=1
            max_tokens = max(max_tokens, thinking_budget + 4096)  # 确保输出空间充足

        if provider == "anthropic":
            from langchain_anthropic import ChatAnthropic
            extra: dict = {}
            if base_url:
                extra["base_url"] = base_url
            if thinking_extra_body:
                # ChatAnthropic 通过 model_kwargs 透传额外参数
                extra["model_kwargs"] = thinking_extra_body
            return ChatAnthropic(
                model=model,
                api_key=api_key,
                max_tokens=max_tokens,
                temperature=temperature,
                streaming=True,
                **extra,
            )

        # openai 及所有兼容接口（含 LiteLLM 代理，透传 thinking 参数）
        from langchain_openai import ChatOpenAI
        extra = {}
        if base_url:
            extra["base_url"] = base_url
        if thinking_extra_body:
            # ChatOpenAI 通过 extra_body 透传 LiteLLM/OpenAI 不认识的字段
            extra["extra_body"] = thinking_extra_body
        return ChatOpenAI(
            model=model,
            api_key=api_key,
            max_tokens=max_tokens,
            temperature=temperature,
            streaming=True,
            **extra,
        )

    def get_embedding_model(self):
        # Embedding 模型统一走 settings（与 UnifiedProvider 共享同一嵌入配置）
        from src.config import settings
        from langchain_openai import OpenAIEmbeddings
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
            input_tokens * self._cfg.price_input_per_1m
            + output_tokens * self._cfg.price_output_per_1m
        ) / 1_000_000
