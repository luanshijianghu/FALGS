"""
Langfuse 全链路追踪客户端 — 兼容 Langfuse SDK v4.x
TraceID 贯穿所有节点，支持完整 input / output / token / cost 可观测性
"""
from __future__ import annotations

from typing import Any, Optional

import structlog

from src.config import settings

logger = structlog.get_logger(__name__)


class _Span:
    """
    追踪 Span 上下文管理器（v4 API）

    用法：
        with tracer.span(name="supervisor", trace_id=tid, input=user_input) as span:
            ...
            span.set_output({"intent": intent, "confidence": 0.9})
            span.set_usage(input_tokens=100, output_tokens=50, cost_usd=0.001)
    """

    def __init__(
        self,
        tracer: "LangfuseTracer",
        name: str,
        trace_id: str,
        input: Any = None,
    ):
        self._tracer = tracer
        self._name = name
        self._trace_id = trace_id
        self._input = input
        self._obs_ctx = None
        self._span = None

    def __enter__(self):
        try:
            if self._tracer._client:
                from langfuse.types import TraceContext
                # OTel 要求 trace_id 为 32 位纯 hex，去除 UUID 连字符
                hex_trace_id = self._trace_id.replace("-", "")
                self._obs_ctx = self._tracer._client.start_as_current_observation(
                    name=self._name,
                    trace_context=TraceContext(trace_id=hex_trace_id),
                    as_type="span",
                    input=self._input,
                )
                self._span = self._obs_ctx.__enter__()
        except Exception:
            pass
        return self

    def __exit__(self, *args):
        try:
            if self._obs_ctx:
                self._obs_ctx.__exit__(*args)
        except Exception:
            pass

    def set_output(self, output: Any) -> None:
        """在 span 结束前写入输出结果（LLM 回答、路由决策、评审结论等）"""
        try:
            if self._span:
                self._span.update(output=output)
        except Exception:
            pass

    def set_usage(
        self,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        """写入 token 用量与成本（在业务 Agent span 结束前调用）"""
        try:
            if self._span:
                self._span.update(
                    usage_details={
                        "input": input_tokens,
                        "output": output_tokens,
                        "total": input_tokens + output_tokens,
                    },
                    cost_details={"total": cost_usd} if cost_usd > 0 else None,
                )
        except Exception:
            pass

    def event(self, name: str, **kwargs) -> None:
        """记录 Span 内事件（轻量打点，不影响 input/output）"""
        try:
            if self._span:
                self._span.create_event(name=name, metadata=kwargs)
            logger.debug(f"langfuse.event.{name}", trace_id=self._trace_id, **kwargs)
        except Exception:
            pass


class LangfuseTracer:
    """
    Langfuse 追踪器封装（v4.x）

    核心方法：
      trace()        — 请求开始时注册顶层 Trace（写入 input / user_id / session_id）
      update_trace() — 请求结束时回填 output 与 cost（双次写入，先开后合）
      span()         — 创建子 Span 上下文管理器（支持 input / output / usage）
      flush()        — 强制刷新缓冲区（每个请求结束时调用）

    降级策略：Langfuse 不可用时静默失败，不影响主流程
    """

    def __init__(self):
        self._client = None
        self._enabled = False
        self._initialize()

    def _initialize(self) -> None:
        pk = settings.langfuse_public_key.get_secret_value()
        sk = settings.langfuse_secret_key.get_secret_value()

        # 未填写 或 仍是占位符 → 静默禁用
        if not pk or not sk or "CHANGE_ME" in pk or "CHANGE_ME" in sk:
            logger.info("langfuse.disabled", reason="未配置 API Key，追踪已跳过")
            return

        try:
            from langfuse import Langfuse
            self._client = Langfuse(
                public_key=pk,
                secret_key=sk,
                host=settings.langfuse_host,
            )
            self._enabled = True
            logger.info("langfuse.initialized", host=settings.langfuse_host)
        except Exception as e:
            logger.warning("langfuse.init_failed", error=str(e))

    def span(
        self,
        name: str,
        trace_id: str = "",
        input: Any = None,
    ) -> _Span:
        """创建追踪 Span（上下文管理器），支持 input 参数"""
        return _Span(self, name, trace_id, input=input)

    def trace(
        self,
        name: str,
        trace_id: str,
        user_id: str = "",
        session_id: str = "",
        input: Any = None,
        metadata: dict | None = None,
    ) -> None:
        """
        请求开始时注册顶层 Trace。
        - input     : 用户原始消息（完整内容）
        - session_id: thread_id，在 Sessions 视图中聚合同一会话的多轮 Trace
        - user_id   : 当前操作用户 ID
        """
        if not self._client:
            return
        try:
            from langfuse.types import TraceContext
            from langfuse._client.propagation import propagate_attributes
            hex_trace_id = trace_id.replace("-", "")
            with propagate_attributes(
                user_id=user_id or None,
                session_id=session_id or None,
                trace_name=name,
            ):
                obs = self._client.start_observation(
                    name=name,
                    trace_context=TraceContext(trace_id=hex_trace_id),
                    input=input,
                    metadata=metadata or None,
                )
                obs.end()
        except Exception as e:
            logger.warning("langfuse.trace_error", error=str(e))

    def update_trace(
        self,
        trace_id: str,
        output: Any = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        """
        请求结束后回填 Trace 的 output 与成本数据。
        通过在同一 trace_id 上创建轻量 finalize span + set_trace_io 实现。
        """
        if not self._client:
            return
        try:
            from langfuse.types import TraceContext
            hex_trace_id = trace_id.replace("-", "")
            total = input_tokens + output_tokens
            obs = self._client.start_observation(
                name="_finalize",
                trace_context=TraceContext(trace_id=hex_trace_id),
                usage_details={
                    "input": input_tokens,
                    "output": output_tokens,
                    "total": total,
                } if total > 0 else None,
                cost_details={"total": cost_usd} if cost_usd > 0 else None,
            )
            if output is not None:
                obs.set_trace_io(output=output)
            obs.end()
        except Exception as e:
            logger.warning("langfuse.update_trace_error", error=str(e))

    def flush(self) -> None:
        """强制刷新缓冲区，每个请求结束时调用"""
        if self._client:
            try:
                self._client.flush()
            except Exception:
                pass


# 全局单例
tracer = LangfuseTracer()
