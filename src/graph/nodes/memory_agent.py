"""
记忆管理员 Agent — 双轨写入：pgvector Raw Context + Mem0 结构化提取

写入策略：
  轨道 1（常规）：整段 Q&A 对 → pgvector context/lesson 记忆（上下文召回）
  轨道 2（Mem0）：LLM 提取原子事实/偏好 → pgvector fact/preference 记忆（精准查询）

两轨并行运行，Mem0 失败不影响常规写入（火与忘模式）。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import structlog

from src.graph.state import GraphState
from src.observability.langfuse_client import tracer

logger = structlog.get_logger(__name__)


def _truncate_at_sentence(text: str, max_chars: int) -> str:
    """
    在不超过 max_chars 的前提下，尽量在句子边界截断，避免内容不完整。

    优先级：
    1. 句子结束符（。！？… . ! ?）
    2. 段落换行符
    3. 硬截断（兜底）
    """
    if len(text) <= max_chars:
        return text
    chunk = text[:max_chars]
    boundaries = [m.end() for m in re.finditer(r"[。！？…\.!\?]+\s*", chunk)]
    if boundaries:
        return text[: boundaries[-1]].rstrip()
    last_nl = chunk.rfind("\n")
    if last_nl > max_chars // 2:
        return text[:last_nl]
    return chunk


async def memory_agent_node(state: GraphState) -> GraphState:
    """
    记忆写入节点：
    1. 提取本次对话的关键信息
    2. 计算重要性分数
    3. 异步写入 pgvector 长期记忆
    """
    user_id = state.get("user_id", "")
    user_input = state.get("user_input", "")
    final_response = state.get("final_response", "")
    thread_id = state.get("thread_id", "")
    trace_id = state.get("trace_id", "")
    retry_count = state.get("retry_count", 0)
    reviewer_feedback = state.get("reviewer_feedback", "")
    reviewer_hints: list[str] = state.get("reviewer_hints", [])
    source_agent = state.get("current_agent", "") or None
    # 并行路径：parallel_planner 触发后由 a2a_coordinator 合成最终答案，
    # current_agent 仍停留在 parallel_planner，修正为实际合成者
    if source_agent == "parallel_planner" and state.get("parallel_planned"):
        source_agent = "a2a_coordinator"

    if not user_id or not final_response:
        return {**state, "memory_written": False}

    # 兜底节点的回答（超出业务域或权限拒绝）不写入长期记忆
    # 避免闲聊/拒绝文案污染 pgvector 检索库，影响后续业务 Agent 的记忆召回质量
    _SKIP_AGENTS = {"direct_answer", "deny_direct_skill"}
    if source_agent in _SKIP_AGENTS:
        logger.debug("memory_agent.skip", source_agent=source_agent, reason="non-business response")
        return {**state, "memory_written": False}

    with tracer.span(name="memory_agent", trace_id=trace_id):
        try:
            from src.memory.pgvector_store import PGVectorMemoryStore
            from src.db.session import AsyncSessionLocal

            # 计算记忆重要性（简单规则：包含数字/决策词的提高重要性）
            importance = _calculate_importance(user_input, final_response)

            async with AsyncSessionLocal() as db:
                store = PGVectorMemoryStore()
                from src.memory.mem0_pipeline import get_mem0_pipeline
                pipeline = get_mem0_pipeline()

                # ── 轨道 1：常规 context 记忆（Raw Q&A）──────────────
                # context 类型设置 3 天 TTL（运维对话上下文时效性强）
                context_expires = datetime.now(timezone.utc) + timedelta(days=3)
                await store.write(
                    db=db,
                    user_id=user_id,
                    content=f"Q: {_truncate_at_sentence(user_input, 200)}\nA: {_truncate_at_sentence(final_response, 500)}",
                    memory_type="context",
                    importance_score=importance,
                    source_thread_id=thread_id,
                    source_agent=source_agent,
                    expires_at=context_expires,
                )

                # ── 成功教训：有重试历史时写入 lesson（经 Connect 去重）──
                # 将失败原因和最终有效策略沉淀为教训，重试越多重要性越高
                if retry_count > 0:
                    failure_summary = (
                        "\n".join(f"- {h}" for h in reviewer_hints)
                        if reviewer_hints
                        else reviewer_feedback
                    )
                    lesson_content = (
                        f"【成功教训】任务：{_truncate_at_sentence(user_input, 150)}\n"
                        f"初始失败原因：{_truncate_at_sentence(failure_summary, 200)}\n"
                        f"最终有效策略：{_truncate_at_sentence(final_response, 300)}"
                    )
                    lesson_importance = min(1.0, 0.7 + retry_count * 0.1)
                    lesson_result = await pipeline.write_lesson(
                        user_id=user_id,
                        content=lesson_content,
                        db=db,
                        store=store,
                        source_thread_id=thread_id,
                        source_agent=source_agent,
                        importance=lesson_importance,
                    )
                    logger.info(
                        "memory_agent.success_lesson_written",
                        user_id=user_id,
                        retry_count=retry_count,
                        importance=lesson_importance,
                        result=lesson_result,  # inserted/updated/skipped
                    )

                # ── 轨道 2：Mem0 结构化提取（Extract-Connect-Learn）─
                # 异步提取原子事实/偏好并连接到现有记忆（失败不影响轨道 1）
                try:
                    mem0_count = await pipeline.process(
                        user_id=user_id,
                        user_input=user_input,
                        response=final_response,
                        db=db,
                        store=store,
                        source_thread_id=thread_id,
                        source_agent=source_agent,
                    )
                    if mem0_count > 0:
                        logger.info(
                            "memory_agent.mem0_written",
                            user_id=user_id,
                            facts=mem0_count,
                        )
                except Exception as _e:
                    logger.warning("memory_agent.mem0_failed", error=str(_e))

                await db.commit()

            logger.info("memory_agent.written", user_id=user_id, importance=importance)
            return {**state, "memory_written": True}

        except Exception as e:
            # 记忆写入失败不影响主流程
            logger.warning("memory_agent.write_failed", error=str(e))
            return {**state, "memory_written": False}


def _calculate_importance(question: str, answer: str) -> float:
    """简单重要性评分规则"""
    text = (question + answer).lower()
    score = 0.5  # 基础分

    # 包含决策词 +0.2
    decision_keywords = ["配置", "修改", "删除", "创建", "阈值", "规则", "告警", "严重"]
    if any(kw in text for kw in decision_keywords):
        score += 0.2

    # 包含数字数据 +0.1
    if any(c.isdigit() for c in text):
        score += 0.1

    # 长回答 +0.1
    if len(answer) > 200:
        score += 0.1

    return min(1.0, round(score, 3))
