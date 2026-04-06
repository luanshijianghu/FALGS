"""
业务指标 — Prometheus Counter/Gauge (6 类指标)
"""
from __future__ import annotations

import structlog

logger = structlog.get_logger(__name__)


class Metrics:
    """
    业务指标收集器。

    6 类核心指标：
    1. session_total: 会话总数（按状态）
    2. agent_invocations_total: Agent 调用次数（按 Agent 名）
    3. llm_tokens_total: LLM Token 使用量（按 Provider）
    4. llm_cost_usd_total: LLM 成本总量（按 Provider）
    5. skill_executions_total: 技能执行次数（按结果）
    6. reviewer_scores: Reviewer 评分分布（直方图）

    注：优先使用 Prometheus 客户端库；不可用时降级为结构化日志。
    """

    def __init__(self):
        self._enabled = False
        self._counters: dict = {}
        self._gauges: dict = {}
        self._initialize()

    def _initialize(self) -> None:
        try:
            from prometheus_client import Counter, Gauge, Histogram

            self._session_total = Counter(
                "agents_session_total",
                "会话总数",
                ["status"],
            )
            self._agent_invocations = Counter(
                "agents_agent_invocations_total",
                "Agent 调用次数",
                ["agent_name", "success"],
            )
            self._llm_tokens = Counter(
                "agents_llm_tokens_total",
                "LLM Token 使用量",
                ["provider", "token_type"],
            )
            self._llm_cost = Counter(
                "agents_llm_cost_usd_total",
                "LLM 成本 (USD)",
                ["provider"],
            )
            self._skill_executions = Counter(
                "agents_skill_executions_total",
                "技能执行次数",
                ["skill_name", "success"],
            )
            self._reviewer_scores = Histogram(
                "agents_reviewer_scores",
                "Reviewer 评分分布",
                buckets=[0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95, 1.0],
            )
            self._enabled = True
            logger.info("metrics.prometheus.initialized")

        except ImportError:
            logger.info("metrics.prometheus.not_available", reason="prometheus_client 未安装")

    def inc_session(self, status: str = "created") -> None:
        if self._enabled:
            self._session_total.labels(status=status).inc()

    def inc_agent_invocation(self, agent_name: str, success: bool = True) -> None:
        if self._enabled:
            self._agent_invocations.labels(
                agent_name=agent_name, success=str(success)
            ).inc()
        logger.debug("metric.agent_invocation", agent=agent_name, success=success)

    def add_tokens(self, provider: str, input_tokens: int, output_tokens: int) -> None:
        if self._enabled:
            self._llm_tokens.labels(provider=provider, token_type="input").inc(input_tokens)
            self._llm_tokens.labels(provider=provider, token_type="output").inc(output_tokens)

    def add_cost(self, provider: str, cost_usd: float) -> None:
        if self._enabled:
            self._llm_cost.labels(provider=provider).inc(cost_usd)

    def inc_skill_execution(self, skill_name: str, success: bool = True) -> None:
        if self._enabled:
            self._skill_executions.labels(
                skill_name=skill_name, success=str(success)
            ).inc()

    def observe_reviewer_score(self, score: float) -> None:
        if self._enabled:
            self._reviewer_scores.observe(score)
        logger.debug("metric.reviewer_score", score=score)


# 全局单例
metrics = Metrics()
