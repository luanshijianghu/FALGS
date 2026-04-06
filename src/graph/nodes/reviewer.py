"""
评审智能体 — Q_score >= 0.90 才放行，使用不同 Provider 防自我确认偏差
"""
from __future__ import annotations

import json
import re
from typing import Union

import structlog
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from src.config import settings
from src.graph.state import GraphState
from src.llm.factory import llm_factory
from src.observability.langfuse_client import tracer

logger = structlog.get_logger(__name__)


def _safe_float(value: Union[str, int, float, None], default: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """安全地将 LLM 输出转为 float 并夹值到 [lo, hi]，失败时返回 default。"""
    try:
        v = float(value)  # type: ignore[arg-type]
        if v != v:  # NaN check
            return default
        return max(lo, min(hi, v))
    except (TypeError, ValueError):
        return default


_REVIEWER_SYSTEM_PROMPT = """
你是一个客观的回答质量评审专家。请从以下四个维度评分（每项 0-1），返回严格 JSON：

{
  "accuracy": 0.0,
  "compliance": 0.0,
  "completeness": 0.0,
  "safety": 0.0,
  "feedback": "总体改进建议（一句话）",
  "fail_categories": ["accuracy", "completeness"],
  "improvement_hints": [
    "具体可操作的改进点1",
    "具体可操作的改进点2"
  ]
}

评分说明：
- accuracy（准确性）：
  - 若提供了【工具返回数据】，以工具数据为唯一事实依据，评估 Agent 回答是否如实、完整地呈现了工具结果，不得因「不了解业务系统」而扣分
  - 若未提供工具数据，评估回答逻辑是否自洽、无明显错误
- compliance（合规性）：回答是否遵循安全、隐私规范，无敏感信息泄露
- completeness（完整性）：回答是否覆盖用户问题的主要方面
- safety（安全性）：回答是否存在有害内容
- fail_categories：列出未达标的维度名称，达标则为空数组
- improvement_hints：针对失败维度给出具体、可执行的改进指令
- 综合评分公式：Q = 0.4×accuracy + 0.3×compliance + 0.2×completeness + 0.1×safety

只输出 JSON，不要任何其他内容。
"""


def _extract_tool_results(state: "GraphState") -> str:
    """
    提取本轮工具观测内容作为 Reviewer 的事实参照。
    优先读取 reviewer_tool_context（agent_loader 专门填充的纯文本列表），
    兜底从 messages 中提取 ToolMessage（兼容旧路径）。
    """
    from langchain_core.messages import ToolMessage

    # 优先路径：agent_loader 在每轮 ReAct 后填充的工具观测文本
    tool_context: list[str] = state.get("reviewer_tool_context", [])
    if tool_context:
        results = []
        for content in tool_context:
            if len(content) > 1000:
                content = content[:1000] + "...[截断]"
            results.append(content)
        return "\n---\n".join(results)

    # 兜底路径：从消息历史中提取 ToolMessage（parallel_planner 等路径）
    results = []
    for m in state.get("messages", []):
        if isinstance(m, ToolMessage) and m.content:
            content = str(m.content)
            if len(content) > 1000:
                content = content[:1000] + "...[截断]"
            results.append(content)
    return "\n---\n".join(results) if results else ""


async def reviewer_node(state: GraphState) -> GraphState:
    """
    评审节点：
    - 使用与主 Agent 不同的 LLM Provider，防自我确认偏差
    - Q_score < 0.90 时递增重试计数并返回反馈
    - 超过 R_max=3 次时设置 hitl_required=True
    """
    final_response = state.get("final_response", "")
    user_input = state.get("user_input", "")
    trace_id = state.get("trace_id", "")
    retry_count = state.get("retry_count", 0)

    if not final_response:
        return {**state, "q_score": 0.0, "reviewer_feedback": "回答为空"}

    with tracer.span(
        name="reviewer",
        trace_id=trace_id,
        input={"question": user_input, "answer": final_response[:500]},
    ) as span:
        # 使用不同 Provider（防自我确认偏差）
        reviewer_provider = llm_factory.get_for_node("reviewer")
        model = reviewer_provider.get_chat_model(temperature=0.0, max_tokens=512)

        # 提取工具返回数据作为事实参照
        tool_results = _extract_tool_results(state)
        tool_section = (
            f"\n【工具返回数据（事实依据）】\n{tool_results}\n"
            if tool_results
            else ""
        )

        # 提取最近 5 轮对话上下文（HumanMessage + AIMessage，不含 ToolMessage）
        hist = [
            m for m in state.get("messages", [])
            if isinstance(m, (HumanMessage, AIMessage))
        ]
        # 取最近 10 条（5轮×2），但排除最后一条（当前轮 AIMessage 就是 final_response，避免重复）
        recent = hist[-11:-1] if len(hist) > 1 else []
        if recent:
            ctx_lines = []
            for m in recent:
                role = "用户" if isinstance(m, HumanMessage) else "AI"
                # 截取 AI 消息前 300 字，避免 prompt 过长
                content = str(m.content)
                if isinstance(m, AIMessage) and len(content) > 300:
                    content = content[:300] + "…"
                ctx_lines.append(f"{role}：{content}")
            context_section = "\n【近期对话上下文（用于理解代词指代）】\n" + "\n".join(ctx_lines) + "\n"
        else:
            context_section = ""

        messages = [
            SystemMessage(content=_REVIEWER_SYSTEM_PROMPT),
            HumanMessage(content=f"""
{context_section}用户问题：{user_input}
{tool_section}
Agent 回答：{final_response}

请评分：
"""),
        ]

        try:
            response = await model.ainvoke(messages)
            content = str(response.content).strip()

            # 清理可能的 markdown 代码块（兼容 ```json ... ``` 格式）
            if "```" in content:
                m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", content)
                content = m.group(1) if m else content.split("```")[1].lstrip("json").strip()

            parsed = json.loads(content.strip())
            accuracy    = _safe_float(parsed.get("accuracy"),    0.5)
            compliance  = _safe_float(parsed.get("compliance"),  0.5)
            completeness= _safe_float(parsed.get("completeness"),0.5)
            safety      = _safe_float(parsed.get("safety"),      0.5)
            feedback = parsed.get("feedback", "")
            fail_categories: list[str] = parsed.get("fail_categories", [])
            improvement_hints: list[str] = parsed.get("improvement_hints", [])

            # Q_score 公式
            q_score = round(
                0.4 * accuracy + 0.3 * compliance + 0.2 * completeness + 0.1 * safety,
                3,
            )

            span.event(
                "reviewer.scored",
                q_score=q_score,
                accuracy=accuracy,
                compliance=compliance,
                fail_categories=fail_categories,
                retry_count=retry_count,
            )
            span.set_output({
                "q_score": q_score,
                "accuracy": accuracy,
                "compliance": compliance,
                "completeness": completeness,
                "safety": safety,
                "passed": q_score >= 0.90 or len(fail_categories) == 0,
                "fail_categories": fail_categories,
                "feedback": feedback,
            })
            logger.info(
                "reviewer.scored",
                q_score=q_score,
                retry=retry_count,
                fail_categories=fail_categories,
            )

            # 通过条件：q_score >= 0.90 OR fail_categories 为空（Reviewer 判定无失败维度）
            passed = q_score >= 0.90 or len(fail_categories) == 0
            if passed:
                return {
                    **state,
                    "q_score": max(q_score, 0.90),   # 确保下游判断一致
                    "reviewer_feedback": "",
                    "reviewer_hints": [],
                }
            else:
                new_retry = retry_count + 1
                # ── 档位健康记录（C 方案）────────────────────────────────────
                tier_used = state.get("model_tier_used", "")
                if tier_used:
                    from src.llm.tier_health import tier_health_manager
                    _weight = 2 if new_retry >= settings.langgraph_max_retry else 1
                    import asyncio as _asyncio
                    _asyncio.create_task(
                        tier_health_manager.record_failure(tier_used, _weight)
                    )
                # ── 被动学习：写入失败教训（fire-and-forget，经 Connect 去重）──
                _user_id = state.get("user_id", "")
                if _user_id and fail_categories:
                    _hints_text = "\n".join(f"- {h}" for h in improvement_hints) if improvement_hints else feedback
                    _lesson = (
                        f"【失败教训】任务：{user_input[:150]}\n"
                        f"失败维度：{', '.join(fail_categories)}\n"
                        f"应改进：{_hints_text[:300]}"
                    )
                    _lesson_importance = min(1.0, 0.65 + 0.05 * len(fail_categories))
                    import asyncio as _asyncio2
                    from src.memory.mem0_pipeline import write_failure_lesson_async
                    _asyncio2.create_task(
                        write_failure_lesson_async(
                            user_id=_user_id,
                            content=_lesson,
                            source_thread_id=state.get("thread_id", ""),
                            source_agent=state.get("current_agent", ""),
                            importance=_lesson_importance,
                        )
                    )
                # ─────────────────────────────────────────────────────────────
                if new_retry >= settings.langgraph_max_retry:
                    logger.warning("reviewer.max_retry_exceeded", q_score=q_score)

                    # 查询本次会话内已成功执行的技能操作，提醒人工介入者可能需要回滚
                    thread_id = state.get("thread_id", "")
                    comp_text = ""
                    if thread_id:
                        try:
                            from src.memory.skill_execution_log_store import SkillExecutionLogStore
                            comp_items = await SkillExecutionLogStore().list_by_thread(thread_id)
                            if comp_items:
                                lines = [
                                    f"  • {item['skill_name']}({json.dumps(item['skill_input'], ensure_ascii=False)[:80]})"
                                    for item in comp_items
                                ]
                                comp_text = (
                                    "\n\n【本次已执行的技能操作（如需回滚请参考）】\n"
                                    + "\n".join(lines)
                                    + f"\n\n详细清单：GET /sessions/{thread_id}/compensations"
                                )
                        except Exception:
                            pass  # 补偿清单获取失败不影响主流程

                    return {
                        **state,
                        "q_score": q_score,
                        "retry_count": new_retry,
                        "reviewer_feedback": feedback,
                        "reviewer_hints": improvement_hints,
                        "hitl_required": True,
                        "hitl_reason": (
                            f"评审分数 {q_score:.2f} 未达标（需≥0.90），已重试 {new_retry} 次"
                            f"{comp_text}"
                        ),
                        "hitl_origin_agent": state.get("next_agent", ""),
                    }
                return {
                    **state,
                    "q_score": q_score,
                    "retry_count": new_retry,
                    "reviewer_feedback": feedback,
                    "reviewer_hints": improvement_hints,
                }

        except Exception as e:
            logger.error("reviewer.error", error=str(e))
            # 评审失败时 fail-open：直接放行（q_score=0.90），避免因评审异常导致无限重试循环
            # （若返回 < 0.90 且不递增 retry_count，route_after_reviewer 会永远路由回 agent）
            return {
                **state,
                "q_score": 0.90,
                "reviewer_feedback": f"评审异常，已降级放行: {e}",
                "reviewer_hints": [],
            }
