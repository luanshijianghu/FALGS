"""
直接回答节点 — 兜底路径

当 Supervisor 无法将用户请求路由到任何业务 Agent（intent=unknown）时，
直接调用 LLM 作为通用助手回答，不走 Agent Harness（无工具调用/无重试/跳过 Reviewer）。

适用场景：
  - 通用知识问答（"你是什么模型"、"帮我写一段 Python"）
  - 所有业务 Agent 均不匹配的请求
  - Agent/LLM 调用异常时的最终降级
"""
from __future__ import annotations

import structlog

from src.graph.state import GraphState
from src.observability.langfuse_client import tracer

logger = structlog.get_logger(__name__)

_SYSTEM_PROMPT = """你是一个通用 AI 助手。请直接、准确地回答用户的问题。

注意：
- 你处于一个企业级智能运维平台中，主要服务于告警管理、资产管理、规则配置等运维场景
- 但对于超出上述范围的一般性问题，你同样可以正常作答
- 回答简洁清晰，不要过度发散"""


def _extract_tokens(response, messages=None) -> tuple[int, int]:
    """
    提取 LLM response 的 (input_tokens, output_tokens)。

    优先级：
    1. usage_metadata（LangChain 标准化字段，较新版本）
    2. response_metadata["usage"]（Anthropic / OpenAI 原始字段）
    3. 字符估算（~4字符/token）— Gemini 等流式接口不返回 token 时的兜底
    """
    if getattr(response, "usage_metadata", None):
        meta = response.usage_metadata
        inp = int(meta.get("input_tokens", 0))
        out = int(meta.get("output_tokens", 0))
        if inp or out:
            return inp, out
    raw = getattr(response, "response_metadata", None) or {}
    usage = raw.get("usage") or raw.get("token_usage") or {}
    inp = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    if inp or out:
        return inp, out
    # API 未返回 token（如 Gemini streaming）→ 按字符数估算
    inp_est = max(1, sum(len(str(m.content)) for m in messages) // 4) if messages else 0
    out_est = max(1, len(str(response.content)) // 4) if getattr(response, "content", None) else 0
    return inp_est, out_est


async def direct_answer_node(state: GraphState) -> GraphState:
    """
    直接调用 LLM 回答，不调用任何工具，不经过 Reviewer。
    注入最近 3 轮对话历史，支持追问类问题的上下文理解。
    异常时返回固定兜底文案，不抛出异常（保证节点幂等）。
    """
    user_input = state.get("user_input", "")
    trace_id = state.get("trace_id", "")

    with tracer.span(name="direct_answer", trace_id=trace_id, input=user_input) as span:
        try:
            from src.llm.factory import llm_factory
            from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
            from src.config import settings as _s

            provider = llm_factory.get_for_node("direct_answer")
            model = provider.get_chat_model(temperature=0.7, max_tokens=1024)

            # ── 注入最近 3 轮对话历史（支持"这个"/"他"等指代词追问）──────
            history_msgs: list = []
            state_messages = state.get("messages", [])
            recent = [m for m in state_messages if isinstance(m, (AIMessage, HumanMessage))][-6:]
            for m in recent:
                if isinstance(m, HumanMessage) and str(m.content).strip() != user_input:
                    history_msgs.append(HumanMessage(content=str(m.content)))
                elif isinstance(m, AIMessage):
                    # AI 回复截断至 500 字，避免撑爆 token 预算
                    history_msgs.append(AIMessage(content=str(m.content)[:500]))

            messages = [SystemMessage(content=_SYSTEM_PROMPT)]
            messages.extend(history_msgs)
            messages.append(HumanMessage(content=user_input))

            response = await model.ainvoke(messages)
            answer = str(response.content).strip()
            llm_factory.record_success()

            # ── Token 统计（兼容 usage_metadata / response_metadata / 字符估算）
            input_tokens, output_tokens = _extract_tokens(response, messages)
            new_cost = (
                input_tokens * _s.llm_price_input_per_1m
                + output_tokens * _s.llm_price_output_per_1m
            ) / 1_000_000

            span.set_output(answer)
            logger.info("direct_answer.done", input_preview=user_input[:60],
                        input_tokens=input_tokens, output_tokens=output_tokens)
            return {
                **state,
                "final_response": answer,
                "current_agent": "direct_answer",
                "total_input_tokens":  (state.get("total_input_tokens") or 0) + input_tokens,
                "total_output_tokens": (state.get("total_output_tokens") or 0) + output_tokens,
                "cost_usd": (state.get("cost_usd") or 0.0) + new_cost,
            }

        except Exception as e:
            llm_factory.record_failure() if 'llm_factory' in dir() else None
            logger.warning("direct_answer.error", error=str(e))
            return {
                **state,
                "final_response": "抱歉，当前服务暂时无法处理您的请求，请稍后重试。",
                "current_agent": "direct_answer",
            }
