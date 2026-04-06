"""
GraphState — 全系统数据契约（核心 TypedDict）

设计原则：
- 所有字段均有明确语义，无歧义
- user_id / user_role 来自 JWT，禁止客户端直接传递（SEC-IDOR:FIX）
- messages 使用 Annotated[list, add_messages] 支持追加语义
- 并行分支（Send API / Memory Race）各自返回 {**state, ...}，所有字段必须有 reducer
  否则 LangGraph 遇到并发写入同一 key 时抛 INVALID_CONCURRENT_GRAPH_UPDATE

Reducer 策略：
  _last      — 取最后写入值（pass-through 字段，两个分支值相同，任取其一即可）
  _or_bool   — True 传播（hitl_required / cancelled，任一分支触发即生效）
  operator.add  — 列表累积（parallel_results / memory_race_results / reviewer_tool_context）
  add_messages  — 消息追加（messages 专用）
"""
from __future__ import annotations

import operator
from typing import Annotated, Any, Optional

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict


def _last(a: Any, b: Any) -> Any:
    """取最后写入的非 None 值（并行分支 pass-through 字段）。"""
    return b if b is not None else a


def _or_bool(a: bool, b: bool) -> bool:
    """True 一旦出现就保持（hitl_required / cancelled 等触发标志）。"""
    return bool(a) or bool(b)


class GraphState(TypedDict, total=False):
    # ── 身份与会话（并行分支 pass-through，值恒定，_last 取任意一个即可）────
    thread_id: Annotated[str, _last]
    user_id:   Annotated[str, _last]
    user_role: Annotated[str, _last]
    trace_id:  Annotated[str, _last]

    # ── 对话历史 ──────────────────────────────────────────────
    messages:   Annotated[list[BaseMessage], add_messages]  # 完整对话历史（追加语义）
    user_input: Annotated[str, _last]                       # 当前用户输入（并行分支 pass-through）

    # ── 路由与处理状态 ────────────────────────────────────────
    current_agent: Annotated[str, _last]          # 当前处理节点名（各分支写自己的名字，_last 即可）
    next_agent:    Annotated[Optional[str], _last]
    intent:        Annotated[str, _last]

    # ── 重试与评审 ────────────────────────────────────────────
    retry_count:       Annotated[int, _last]
    q_score:           Annotated[float, _last]
    reviewer_feedback: Annotated[str, _last]
    reviewer_hints:    Annotated[list[str], _last]

    # ── 自我意识 ──────────────────────────────────────────────
    agent_confidence: Annotated[float, _last]

    # ── 技能执行 ──────────────────────────────────────────────
    skill_name:    Annotated[Optional[str], _last]
    skill_input:   Annotated[Optional[dict], _last]
    skill_results: Annotated[dict[str, Any], _last]

    # ── 记忆上下文 ────────────────────────────────────────────
    memory_context: Annotated[list[dict], _last]
    memory_written: Annotated[bool, _last]

    # ── Memory Race（记忆竞速）─────────────────────────────────
    injected_memory_context: Annotated[Optional[list[dict]], _last]
    memory_race_branch_id:   Annotated[str, _last]
    memory_race_expected_n:  Annotated[int, _last]
    # 各分支结果累积（fan-in 时自动追加）
    memory_race_results: Annotated[list[dict], operator.add]
    memory_race_enabled: Annotated[bool, _last]
    memory_race_branches: Annotated[list[dict], _last]

    # ── 成本与 Token ──────────────────────────────────────────
    # 注意：agent_node 返回的是"旧值 + 本次增量"的累计总值，而非纯增量，
    # 不能用 operator.add（会双重计数）。并行场景取最大值更接近真实，
    # 但 _last 实现简单且误差可接受，精确累计留待后续优化。
    cost_usd:            Annotated[float, _last]
    total_input_tokens:  Annotated[int, _last]
    total_output_tokens: Annotated[int, _last]

    # ── A2A 协作 ──────────────────────────────────────────────
    a2a_depth:    Annotated[int, _last]
    a2a_requests: Annotated[list[dict], _last]

    # ── 并行规划 ──────────────────────────────────────────────
    plan:             Annotated[list[dict], _last]
    parallel_planned: Annotated[bool, _last]

    # ── LangGraph Send API 并行路径 ───────────────────────────
    # 各分支结果追加到列表，fan-in 后由 a2a_coordinator 合成
    parallel_results: Annotated[list[dict], operator.add]
    parallel_task_id: Annotated[str, _last]

    # ── HITL（人工介入）───────────────────────────────────────
    hitl_required:     Annotated[bool, _or_bool]   # 任一分支触发 HITL 即生效
    hitl_reason:       Annotated[str, _last]
    hitl_response:     Annotated[Optional[str], _last]
    hitl_origin_agent: Annotated[str, _last]

    # ── 用户主动取消 ──────────────────────────────────────────
    cancelled: Annotated[bool, _or_bool]           # True 一旦出现就保持

    # ── 上下文规范化（Context Normalizer）────────────────────
    # rule_router 填充：代词指代解析结果，供 Supervisor/rule_router 跨域判断
    # 格式："实体: <ip/hostname> | 涉及域: asset,alarm"（空字符串表示无指代）
    context_hint: Annotated[str, _last]

    # ── 动态编排（Layer 2）────────────────────────────────────
    supervisor_confidence: Annotated[float, _last]
    task_complexity:       Annotated[float, _last]   # Supervisor LLM 打出的任务复杂度（0.0~1.0）
    dynamic_routed:        Annotated[bool, _last]

    # ── MCP 微观协商（Layer 3）────────────────────────────────
    negotiation_rounds: Annotated[int, _last]
    negotiation_plan:   Annotated[list[dict], _last]

    # ── WAM Simulator 推演器 ──────────────────────────────────
    sim_risk_level:      Annotated[str, _last]
    sim_approved:        Annotated[Optional[bool], _last]
    sim_result:          Annotated[dict[str, Any], _last]
    sim_confidence:      Annotated[float, _last]
    sim_rejection_reason: Annotated[str, _last]

    # ── 安全网关 ──────────────────────────────────────────────
    gateway_blocked: Annotated[bool, _or_bool]
    gateway_reason:  Annotated[str, _last]
    risk_score:      Annotated[float, _last]

    # ── Reviewer 事实依据 ─────────────────────────────────────
    # 并行分支各自产出工具观测，fan-in 时合并供 Reviewer 综合评分
    reviewer_tool_context: Annotated[list[str], operator.add]

    # ── 并行 Agent 独立结果快照 ──────────────────────────────
    # parallel_aggregator 完成后填充，各分支独立追加
    agent_responses_snapshot: Annotated[list[dict], operator.add]

    # ── 模型档位追踪 ──────────────────────────────────────────
    model_tier_used: Annotated[str, _last]

    # ── 最终输出 ──────────────────────────────────────────────
    final_response: Annotated[str, _last]
    error:          Annotated[Optional[str], _last]


def initial_state(
    thread_id: str,
    user_id: str,
    user_role: str,
    user_input: str,
    trace_id: str,
) -> GraphState:
    """创建初始图状态"""
    return GraphState(
        thread_id=thread_id,
        user_id=user_id,
        user_role=user_role,
        user_input=user_input,
        trace_id=trace_id,
        messages=[],
        current_agent="",
        next_agent="",
        intent="",
        retry_count=0,
        q_score=0.0,
        reviewer_feedback="",
        reviewer_hints=[],
        agent_confidence=1.0,
        skill_name=None,
        skill_input=None,
        skill_results={},
        memory_context=[],
        memory_written=False,
        injected_memory_context=None,
        memory_race_branch_id="",
        memory_race_expected_n=0,
        memory_race_results=[],
        memory_race_enabled=False,
        memory_race_branches=[],
        cost_usd=0.0,
        total_input_tokens=0,
        total_output_tokens=0,
        a2a_depth=0,
        a2a_requests=[],
        plan=[],
        parallel_planned=False,
        parallel_results=[],
        parallel_task_id="",
        hitl_required=False,
        hitl_reason="",
        hitl_response=None,
        hitl_origin_agent="",
        cancelled=False,
        context_hint="",
        supervisor_confidence=1.0,
        task_complexity=-1.0,          # -1 = 未评分（Supervisor 未介入时保留，由规则打分兜底）
        dynamic_routed=False,
        negotiation_rounds=0,
        negotiation_plan=[],
        sim_risk_level="low",
        sim_approved=None,
        sim_result={},
        sim_confidence=0.0,
        sim_rejection_reason="",
        gateway_blocked=False,
        gateway_reason="",
        risk_score=0.0,
        reviewer_tool_context=[],
        agent_responses_snapshot=[],
        model_tier_used="",
        final_response="",
        error=None,
    )
