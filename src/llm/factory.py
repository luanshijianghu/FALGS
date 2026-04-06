"""
LLM 工厂 — 多档模型选择

优先读取 llm_models.yaml 中的 models 列表（有序，index 0 = 最便宜）；
文件不存在或无模型时，自动 fallback 到 .env 单模型配置（向后兼容）。

对外 API（全部向后兼容）：
  get_primary()              → models[-1]（最强档，原语义不变）
  get_reviewer()             → models[N//2]（中档，原语义不变）
  get_routing()              → models[0]（最便宜档，新增）
  get(tier)                  → 按 name 或 index 取（新增）
  get_for_node(node_name)    → 按 node_models 配置取（新增）
  get_by_complexity(score)   → 按复杂度分值取，返回 (tier_idx, provider)（新增）
  get_observable_model(...)  → 带可观测性的 chat model（签名扩展）
"""
from __future__ import annotations

import time as _time

import structlog

from src.llm.base import LLMProvider
from src.llm.model_config import LLMModelsConfig, load_llm_models_config

logger = structlog.get_logger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# 可观测性薄包装（不变）
# ─────────────────────────────────────────────────────────────────────────────

class _ObservableModel:
    """
    薄 wrapper：每次 ainvoke() 记录时延 + 字符量（structlog DEBUG，不影响 Langfuse span）。
    bind_tools() / astream() 返回包装后的新实例，保持链式调用语义不变。
    """

    def __init__(self, model, agent_name: str = ""):
        self._model = model
        self._agent = agent_name

    def bind_tools(self, tools) -> "_ObservableModel":
        return _ObservableModel(self._model.bind_tools(tools), self._agent)

    async def ainvoke(self, messages, **kwargs):
        t0 = _time.monotonic()
        try:
            response = await self._model.ainvoke(messages, **kwargs)
            logger.debug(
                "llm.call",
                agent=self._agent,
                latency_ms=int((_time.monotonic() - t0) * 1000),
                input_chars=sum(len(str(m.content)) for m in messages),
                output_chars=len(str(response.content)),
            )
            return response
        except Exception:
            logger.warning(
                "llm.call_error",
                agent=self._agent,
                latency_ms=int((_time.monotonic() - t0) * 1000),
            )
            raise

    def __getattr__(self, name):
        return getattr(self._model, name)


# ─────────────────────────────────────────────────────────────────────────────
# LLMFactory
# ─────────────────────────────────────────────────────────────────────────────

class LLMFactory:
    """
    LLM 工厂。

    模型来源优先级：
      1. llm_models.yaml（有序列表，支持多档）
      2. .env LLM_* 配置（fallback，单模型兼容旧部署）
    """

    def __init__(self) -> None:
        self._cfg: LLMModelsConfig = load_llm_models_config()
        self._providers: list[LLMProvider] = []
        self._by_name: dict[str, LLMProvider] = {}
        self._build_providers()

    # ── 内部初始化 ────────────────────────────────────────────────────────────

    def _build_providers(self) -> None:
        if self._cfg.models:
            from src.llm.configurable_provider import ConfigurableProvider
            for mc in self._cfg.models:
                p = ConfigurableProvider(mc)
                self._providers.append(p)
                self._by_name[mc.name] = p
            logger.info(
                "llm.factory_init",
                source="llm_models.yaml",
                models=[m.name for m in self._cfg.models],
            )
        else:
            # Fallback：读 .env 配置，与旧版行为完全一致
            from src.llm.unified_provider import UnifiedProvider
            fallback = UnifiedProvider()
            self._providers = [fallback]
            self._by_name["default"] = fallback
            logger.info(
                "llm.factory_init",
                source=".env fallback",
                provider=fallback.name,
            )

    # ── 计算复杂度阈值 ────────────────────────────────────────────────────────

    def _thresholds(self) -> list[float]:
        """返回将 [0,1] 分段的阈值列表（N 个模型 → N-1 个阈值）。"""
        custom = self._cfg.complexity_thresholds
        n = len(self._providers)
        if n <= 1:
            return []
        if custom and len(custom) == n - 1:
            return sorted(custom)
        # 自动均分
        return [i / n for i in range(1, n)]

    # ── 公开 API ──────────────────────────────────────────────────────────────

    @property
    def model_count(self) -> int:
        return len(self._providers)

    def get(self, tier: int | str) -> LLMProvider:
        """
        按 index 或 name 取模型。
        支持负数 index（-1 = 最后一个 = 最强）。
        """
        if isinstance(tier, str):
            if tier in self._by_name:
                return self._by_name[tier]
            # 尝试解析为整数字符串（如 "0", "-1"）
            try:
                tier = int(tier)
            except ValueError:
                logger.warning("llm.unknown_tier", tier=tier, fallback="last")
                return self._providers[-1]
        # int index（支持负数）
        try:
            return self._providers[int(tier)]
        except IndexError:
            logger.warning("llm.tier_out_of_range", tier=tier, fallback="last")
            return self._providers[-1]

    def get_for_node(self, node_name: str) -> LLMProvider:
        """
        按 node_models 配置取模型。
        未配置的节点默认返回 models[0]（最便宜档）。
        """
        tier = self._cfg.node_models.get(node_name, 0)
        return self.get(tier)

    def get_by_complexity(self, score: float) -> tuple[int, LLMProvider]:
        """
        按复杂度分值（0.0 ~ 1.0）选模型。
        返回 (tier_index, provider)，供调用方在 retry 时做相对偏移。
        """
        thresholds = self._thresholds()
        n = len(self._providers)
        if n == 1 or not thresholds:
            return 0, self._providers[0]
        idx = 0
        for t in thresholds:
            if score < t:
                break
            idx += 1
        idx = min(idx, n - 1)
        return idx, self._providers[idx]

    # ── 向后兼容方法（原有调用方无需修改）────────────────────────────────────

    def get_primary(self) -> LLMProvider:
        """返回最强档（models[-1]）。原语义不变。"""
        return self._providers[-1]

    def get_reviewer(self) -> LLMProvider:
        """返回中档（models[N//2]）。原语义不变。"""
        n = len(self._providers)
        return self._providers[n // 2]

    def get_routing(self) -> LLMProvider:
        """返回最便宜档（models[0]）。新增，供基础节点使用。"""
        return self._providers[0]

    def record_failure(self) -> None:
        logger.warning("llm.call_failed")

    def record_success(self) -> None:
        pass  # 仅保留接口，日志由 _ObservableModel 负责

    def get_observable_model(
        self,
        agent_name: str = "",
        provider: LLMProvider | None = None,
        **kwargs,
    ) -> _ObservableModel:
        """
        返回带调用可观测性的 chat model（structlog DEBUG 级别日志）。

        provider 参数：
          - 传入已解析的 LLMProvider → 直接使用（供 agent_loader 传入复杂度解析结果）
          - 不传 → 使用 get_primary()（向后兼容）
        """
        p = provider if provider is not None else self.get_primary()
        return _ObservableModel(p.get_chat_model(**kwargs), agent_name)


# 全局单例
llm_factory = LLMFactory()
