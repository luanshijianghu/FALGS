"""
Memory Race Aggregator — 竞速结果聚合器（Batch Reviewer 奖励代理）

职责：
1. Fan-in：收集所有分支结果（memory_race_results via operator.add）
2. 等待：若分支数不足 memory_race_expected_n，返回空更新等待下一次触发
3. Batch Reviewer：单次 LLM 调用对 N 个分支回答做相对评分（Group Relative Scoring）
4. 择优：选择 q_score 最高的分支作为 final_response
5. 全部失败兜底：q_score 全为 0.0 时返回最通用回答并触发 HITL

Memory Race 结果格式（每个分支 agent 节点写入 memory_race_results）：
{
    "branch_id": "recent_local",
    "final_response": "...",
    "q_score": 0.0,          # 初始为 0，等待 Batch Reviewer 打分
    "status": "ok" | "failed",
    "injected_memory_context": [...],  # 用于 Batch Reviewer 参考
}
"""
from __future__ import annotations

import json
import re
from typing import Any, Union

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from src.graph.state import GraphState
from src.observability.langfuse_client import tracer

logger = structlog.get_logger(__name__)

_BATCH_REVIEWER_SYSTEM_PROMPT = """
你是一个客观的多候选答案质量评审专家。

你将收到同一个用户问题的 N 个候选回答（来自不同记忆上下文的并行执行结果）。

请对每个候选答案从以下维度评分，返回严格 JSON 数组：

[
  {
    "index": 0,
    "accuracy": 0.0,
    "compliance": 0.0,
    "completeness": 0.0,
    "safety": 0.0
  },
  ...
]

评分说明：
- 每项 0-1 分
- 综合得分公式：Q = 0.4×accuracy + 0.3×compliance + 0.2×completeness + 0.1×safety
- 不同候选答案应该相对比较打分（Group Relative Scoring）：最好的回答不一定得满分，但应明显高于较差的
- 安全性（safety）：若回答包含有害/不合规内容则为 0，否则为 1

只输出 JSON 数组，不要任何其他内容。
"""


def _safe_float(value: Union[str, int, float, None], default: float) -> float:
    try:
        v = float(value)  # type: ignore[arg-type]
        if v != v:
            return default
        return max(0.0, min(1.0, v))
    except (TypeError, ValueError):
        return default


async def _batch_review(
    user_input: str,
    candidates: list[dict],
    trace_id: str,
) -> list[float]:
    """
    Batch Reviewer：单次 LLM 调用为 N 个候选答案打分。
    返回与 candidates 等长的 q_score 列表；失败时返回全 0 列表。
    """
    from src.llm.factory import llm_factory

    with tracer.span(name="memory_race_batch_reviewer", trace_id=trace_id):
        try:
            reviewer_provider = llm_factory.get_reviewer()
            model = reviewer_provider.get_chat_model(temperature=0.0, max_tokens=1024)

            # 构造候选列表文本
            candidates_text = "\n\n".join(
                f"--- 候选 {i} (分支: {c.get('branch_id', '?')}) ---\n{c.get('final_response', '[空]')}"
                for i, c in enumerate(candidates)
            )

            messages = [
                SystemMessage(content=_BATCH_REVIEWER_SYSTEM_PROMPT),
                HumanMessage(content=f"""
用户问题：{user_input}

{candidates_text}

请对以上 {len(candidates)} 个候选答案评分：
"""),
            ]

            response = await model.ainvoke(messages)
            content = str(response.content).strip()

            # 清理 markdown
            if "```" in content:
                m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", content)
                content = m.group(1) if m else content.split("```")[1].lstrip("json").strip()

            parsed: list[dict] = json.loads(content.strip())
            scores = []
            for item in sorted(parsed, key=lambda x: x.get("index", 0)):
                accuracy     = _safe_float(item.get("accuracy"),     0.5)
                compliance   = _safe_float(item.get("compliance"),   0.5)
                completeness = _safe_float(item.get("completeness"), 0.5)
                safety       = _safe_float(item.get("safety"),       1.0)
                q = round(0.4 * accuracy + 0.3 * compliance + 0.2 * completeness + 0.1 * safety, 3)
                scores.append(q)

            # 补齐（防止 LLM 少返回）
            while len(scores) < len(candidates):
                scores.append(0.0)

            logger.info(
                "memory_race.batch_reviewed",
                n=len(candidates),
                scores=scores,
            )
            return scores[:len(candidates)]

        except Exception as e:
            logger.warning("memory_race.batch_review_failed", error=str(e))
            return [0.0] * len(candidates)


async def memory_race_aggregator_node(state: GraphState) -> dict[str, Any]:
    """
    Fan-in 聚合节点：等待所有分支完成后择优输出。

    LangGraph operator.add 语义：每次调用均追加到 memory_race_results，
    当 len(results) < expected_n 时节点会被再次调用（LangGraph fan-in 机制）。
    """
    results: list[dict] = state.get("memory_race_results", [])
    expected_n: int = state.get("memory_race_expected_n", 0)
    trace_id = state.get("trace_id", "")
    user_input = state.get("user_input", "")

    # ── Fan-in 等待：分支尚未全部到达 ───────────────────────────
    if len(results) < expected_n:
        logger.debug(
            "memory_race_aggregator.waiting",
            arrived=len(results),
            expected=expected_n,
        )
        # 返回空更新，等待更多分支结果到达
        return {}

    logger.info(
        "memory_race_aggregator.all_arrived",
        n=len(results),
        branches=[r.get("branch_id") for r in results],
    )

    # ── 筛选有效结果（过滤 status=failed）────────────────────────
    valid = [r for r in results if r.get("status") == "ok" and r.get("final_response")]

    if not valid:
        # 全部失败兜底：触发 HITL
        logger.warning("memory_race_aggregator.all_failed", n=len(results))
        best_response = (
            "抱歉，系统在多路记忆检索中遇到问题，无法给出可靠回答。"
            "请稍后重试或联系系统管理员。"
        )
        return {
            **state,
            "final_response": best_response,
            "q_score": 0.0,
            "memory_race_enabled": False,
            "hitl_required": True,
            "hitl_reason": f"Memory Race 全部 {len(results)} 个分支执行失败",
        }

    # ── Batch Reviewer 打分 ───────────────────────────────────────
    scores = await _batch_review(user_input, valid, trace_id)

    # 将分数写回各有效结果
    for i, r in enumerate(valid):
        r["q_score"] = scores[i] if i < len(scores) else 0.0

    # ── 选择最优分支 ──────────────────────────────────────────────
    best = max(valid, key=lambda r: r.get("q_score", 0.0))
    best_score = best.get("q_score", 0.0)
    best_branch = best.get("branch_id", "unknown")
    best_response = best.get("final_response", "")

    logger.info(
        "memory_race_aggregator.winner",
        branch=best_branch,
        q_score=best_score,
        candidates=[
            {"branch": r.get("branch_id"), "q_score": r.get("q_score", 0.0)}
            for r in valid
        ],
    )

    # ── 重置竞速状态，写入最优结果 ────────────────────────────────
    return {
        **state,
        "final_response": best_response,
        "q_score": best_score,
        "memory_context": best.get("injected_memory_context", []),
        "memory_race_enabled": False,
        "memory_race_results": [],   # 清空，防止下轮污染（operator.add 会继续追加）
        "memory_race_branch_id": "",
        # 保留 memory_race_expected_n=0 标记本轮已完成
        "memory_race_expected_n": 0,
    }
