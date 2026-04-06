"""
并行聚合器节点 — LangGraph Send API 的 fan-in 节点

职责：
- 当 parallel_planner 检测到全部子任务相互独立时，通过 Send API 将任务分发给各 Agent
- 各 Agent 执行完毕后，通过 operator.add reducer 将结果写入 parallel_results
- 本节点在所有并行分支完成后被 LangGraph 调用一次，收集结果并 LLM 合成最终答案

与 a2a_coordinator 的分工：
- 独立任务（无 depends_on）→ Send API → parallel_aggregator（原生 checkpoint + Studio 可见）
- 有依赖任务              → a2a_coordinator（波次执行，手动依赖注入）
"""
from __future__ import annotations

import structlog
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig

from src.graph.state import GraphState
from src.llm.factory import llm_factory
from src.observability.langfuse_client import tracer

logger = structlog.get_logger(__name__)

# P4：低置信度阈值，低于此值在合成时加注"该结果存在不确定性"
_LOW_CONFIDENCE_THRESHOLD = 0.5

_SYNTHESIS_SYSTEM_PROMPT = """\
你是一个结果整合专家。用户提出了一个复杂请求，系统已将其拆解为多个子任务并行执行，现在你需要将各子任务的结果综合成一个连贯、完整的最终答案。

要求：
1. 用自然语言整合所有子任务结果，避免机械拼接
2. 保留关键数据和结论
3. 如果各子任务结果相互关联，请点明关联关系
4. 如有执行失败的子任务，简要说明缺少该部分内容的原因
5. 如有标注"[低置信度]"的结果，在整合时明确提示该部分内容存在不确定性，建议用户核实
6. 回答语言与用户问题语言保持一致"""


async def parallel_aggregator_node(state: GraphState, config: RunnableConfig = None) -> GraphState:
    """
    LangGraph Send API fan-in 节点。

    由于 parallel_results 使用 operator.add reducer，所有并行分支的结果
    在到达本节点前已被 LangGraph 自动累积，本节点直接读取完整结果列表。

    修复点：
    - P0: 从 parallel_results 中的成本增量准确累积 cost_usd/tokens
    - P1: 接收不含 messages 的干净子结果（由 agent_loader 保证）
    - P4: 标记低置信度结果，指导合成 LLM 添加不确定性注释
    """
    parallel_results = state.get("parallel_results", [])
    user_input = state.get("user_input", "")
    trace_id = state.get("trace_id", "")

    with tracer.span(name="parallel_aggregator", trace_id=trace_id, input=user_input) as span:
        if not parallel_results:
            logger.warning("parallel_aggregator.empty_results", user_input=user_input)
            return {
                **state,
                "parallel_results": [],
                "parallel_task_id": "",
                "parallel_planned": False,
                "final_response": "并行执行未产生有效结果，请重试。",
            }

        # P0：从各分支结果中累积成本增量
        # Send 子状态的 cost 已在 builder.py 重置为 0，各分支只记录自身增量
        total_sub_cost = sum(r.get("cost_usd", 0.0) for r in parallel_results)
        total_sub_input = sum(r.get("input_tokens", 0) for r in parallel_results)
        total_sub_output = sum(r.get("output_tokens", 0) for r in parallel_results)

        # P4：区分高/低置信度结果
        success_parts: list[str] = []
        failed_parts: list[str] = []
        low_confidence_targets: list[str] = []

        for r in parallel_results:
            if not r.get("success"):
                failed_parts.append(f"[{r['target']} 失败] {r.get('error', '执行失败')}")
                continue
            confidence = r.get("confidence", 1.0)
            label = r["target"]
            if confidence < _LOW_CONFIDENCE_THRESHOLD:
                low_confidence_targets.append(label)
                success_parts.append(f"[{label} 执行结果][低置信度:{confidence:.0%}]\n{r['response']}")
            else:
                success_parts.append(f"[{label} 执行结果]\n{r['response']}")

        span.event(
            "aggregator.collecting",
            total=len(parallel_results),
            success=len(success_parts),
            failed=len(failed_parts),
            low_confidence=len(low_confidence_targets),
            sub_cost_usd=total_sub_cost,
        )
        logger.info(
            "parallel_aggregator.collecting",
            total=len(parallel_results),
            success=len(success_parts),
            failed=len(failed_parts),
            low_confidence=low_confidence_targets,
        )

        if not success_parts:
            logger.warning("parallel_aggregator.all_failed")
            return {
                **state,
                "parallel_results": [],
                "parallel_task_id": "",
                "parallel_planned": False,
                "final_response": "所有并行子任务均失败：\n" + "\n".join(failed_parts),
                "agent_responses_snapshot": [],
                "cost_usd": state.get("cost_usd", 0.0) + total_sub_cost,
                "total_input_tokens": state.get("total_input_tokens", 0) + total_sub_input,
                "total_output_tokens": state.get("total_output_tokens", 0) + total_sub_output,
            }

        # 使用 reviewer（轻量）模型合成，降低成本
        try:
            provider = llm_factory.get_for_node("parallel_aggregator")
            model = provider.get_chat_model(temperature=0.3, max_tokens=2048)
            sub_results_text = "\n\n".join(success_parts)
            failed_text = (
                "\n\n【部分子任务失败】\n" + "\n".join(failed_parts)
                if failed_parts else ""
            )

            prompt_messages = [
                SystemMessage(content=_SYNTHESIS_SYSTEM_PROMPT),
                HumanMessage(content=(
                    f"用户原始请求：{user_input}\n\n"
                    f"各子任务执行结果：\n{sub_results_text}"
                    f"{failed_text}\n\n"
                    f"请综合以上结果，给出完整的最终答案。"
                )),
            ]

            # 注：LangGraph Send API fan-in 节点的 on_chat_model_stream 回调
            # 无法可靠传播至外部 astream_events，因此合成内容流式推送由
            # session_router.py 的 on_chain_end(LangGraph) 分块发出。
            response = await model.ainvoke(prompt_messages, config=config)
            llm_factory.record_success()
            synthesized = str(response.content).strip()
        except Exception as e:
            logger.warning("parallel_aggregator.synthesis_failed", error=str(e))
            synthesized = "\n\n".join(success_parts + failed_parts)

        span.event(
            "aggregator.done",
            success_count=len(success_parts),
            total_cost_usd=total_sub_cost,
        )
        span.set_output(synthesized)
        span.set_usage(total_sub_input, total_sub_output, total_sub_cost)

        # 构建各 Agent 独立结果快照，供 session_router 推送独立对话框
        agent_responses_snapshot = [
            {"agent": r.get("target", ""), "content": r.get("response", "")}
            for r in parallel_results
            if r.get("target") and r.get("response")
        ]

        return {
            **state,
            "parallel_results": [],       # 清理，防止污染后续节点
            "parallel_task_id": "",
            "parallel_planned": False,    # 重置
            "final_response": synthesized,
            # 各 Agent 独立结果快照：由 session_router 的 on_chain_end 读取后推送给前端
            "agent_responses_snapshot": agent_responses_snapshot,
            # P0: 准确累积各并行分支的成本
            "cost_usd": state.get("cost_usd", 0.0) + total_sub_cost,
            "total_input_tokens": state.get("total_input_tokens", 0) + total_sub_input,
            "total_output_tokens": state.get("total_output_tokens", 0) + total_sub_output,
        }
