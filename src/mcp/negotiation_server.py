"""
MCP 微观协商会话 — Layer 3：子 Agent 预飞行协商

核心思路：
    在 A2A 协调器真正调度子 Agent 之前，先让各子 Agent 的 LLM（通过其 system_prompt）
    对任务分配方案进行一轮协商。协商结果可能优化任务分配、消除重叠、补充依赖关系。

实现决策（绕过 MCP Transport 复杂性）：
    协商本身在同一进程内执行，不需要真正的 STDIO/SSE 连接。
    仅采用 MCP tool schema 格式定义协商报文，保持接口标准化。
    直接在进程内调用 LLM（通过 llm_factory），以各 Agent 的 system_prompt 构建视角。

协商协议（bulletin board 模式）：
    1. Coordinator（动态编排器/A2A 协调器）发布任务分配草案到共享黑板
    2. 每个子 Agent 读取黑板，用自身 LLM 生成意见（accept/refine/delegate）
    3. 轮次内多数 accept 则达成共识，否则更新黑板进入下一轮
    4. max_rounds 轮后强制共识，超时或错误时使用原始分配（非致命降级）

约束：
    - max_rounds ≤ settings.mcp_negotiation_max_rounds（默认 3）
    - 总超时 ≤ settings.mcp_negotiation_timeout（默认 15s）
    - 协商失败（超时/LLM 异常）→ 返回原始 a2a_requests，不阻塞主流程
    - 仅当 len(a2a_requests) >= 2 时才有协商价值（单 Agent 调用跳过）

MCP Schema 格式（标准化协商报文，便于未来替换为真实 MCP 传输）：
    NegotiationProposal:
        task_id:      str        任务唯一标识
        target_agent: str        建议由哪个 Agent 处理
        query:        str        任务描述
        rationale:    str        分配理由（LLM 生成）

    AgentOpinion:
        task_id:      str
        opinion:      "accept" | "refine" | "delegate"
        suggested_target: str    opinion=delegate 时建议转移的目标
        suggested_query:  str    opinion=refine 时优化后的任务描述
        confidence:   float      Agent 对本意见的置信度（0-1）
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Optional

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

logger = structlog.get_logger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# MCP 协商报文 Schema（进程内直接使用 Python dataclass，接口层面保持 MCP-compatible）
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class NegotiationProposal:
    """任务分配提案（黑板上的原始草案）。"""
    task_id: str
    target_agent: str
    query: str
    rationale: str = ""
    depends_on: list[str] = field(default_factory=list)
    soft_depends_on: list[str] = field(default_factory=list)


@dataclass
class AgentOpinion:
    """Agent 对提案的意见。"""
    task_id: str
    opinion: str        # "accept" | "refine" | "delegate"
    suggested_target: str = ""
    suggested_query: str = ""
    confidence: float = 1.0
    reason: str = ""


# 协商提示词（由 Coordinator 注入，约束协商格式）
_NEGOTIATION_SYSTEM = """\
你是一个 {agent_display_name}，正在参与多 Agent 协作任务分配协商。

以下是当前的任务分配草案：
{proposals_json}

你的职责范围：
{agent_description}

对于分配给你的每个任务，请评估：
1. 这个任务是否在你的能力范围内（能独立处理）？
2. 任务描述是否需要优化才能更好地执行？
3. 是否应该将任务委派给更合适的其他 Agent？

请以 JSON 数组格式返回意见（不要输出任何其他内容）：
[
  {{
    "task_id": "<task_id>",
    "opinion": "accept|refine|delegate",
    "suggested_target": "<若 delegate，建议的目标 Agent 名称，否则为空>",
    "suggested_query": "<若 refine，优化后的任务描述，否则为空>",
    "confidence": 0.0-1.0,
    "reason": "<简要说明（中文，20字以内）>"
  }},
  ...
]

只返回分配给你（{agent_name}）的任务意见，忽略其他 Agent 的任务。"""


class MicroNegotiationSession:
    """
    单次 A2A 调度的预飞行协商会话（进程内 bulletin board 模式）。

    lifecycle:
        session = MicroNegotiationSession(a2a_requests, active_configs, state)
        refined_requests = await session.negotiate()
    """

    def __init__(
        self,
        a2a_requests: list[dict],
        active_configs: dict,   # dict[str, AgentConfig]
        state: Any,             # GraphState（用于 trace_id 等上下文）
    ) -> None:
        self._original_requests = a2a_requests
        self._active_configs = active_configs
        self._state = state
        self._proposals: list[NegotiationProposal] = [
            NegotiationProposal(
                task_id=req.get("task_id") or f"t{i}",
                target_agent=req.get("target_agent", ""),
                query=req.get("query", ""),
                depends_on=list(req.get("depends_on", [])),
                soft_depends_on=list(req.get("soft_depends_on", [])),
            )
            for i, req in enumerate(a2a_requests)
        ]

    async def negotiate(self) -> list[dict]:
        """
        执行协商，返回优化后的 a2a_requests 列表。
        协商失败/超时时返回原始 a2a_requests。
        """
        from src.config import settings

        if not settings.mcp_negotiation_enabled:
            return self._original_requests

        if len(self._proposals) < 2:
            # 单任务无需协商
            return self._original_requests

        try:
            refined = await asyncio.wait_for(
                self._run_negotiation(
                    max_rounds=settings.mcp_negotiation_max_rounds,
                ),
                timeout=settings.mcp_negotiation_timeout,
            )
            logger.info(
                "micro_negotiation.completed",
                original_count=len(self._original_requests),
                refined_count=len(refined),
            )
            return refined
        except asyncio.TimeoutError:
            logger.warning(
                "micro_negotiation.timeout",
                timeout=settings.mcp_negotiation_timeout,
                hint="使用原始任务分配",
            )
            return self._original_requests
        except Exception as e:
            logger.warning(
                "micro_negotiation.failed",
                error=str(e),
                hint="使用原始任务分配",
            )
            return self._original_requests

    async def _run_negotiation(self, max_rounds: int) -> list[dict]:
        """
        执行 max_rounds 轮协商，返回最终的 a2a_requests。

        每轮：
          1. 并发收集各目标 Agent 对其分配任务的意见
          2. 更新黑板（refine/delegate → 修改提案）
          3. 若所有意见都是 accept → 达成共识，提前退出
        """
        rounds_used = 0

        for round_num in range(1, max_rounds + 1):
            rounds_used = round_num

            # 按目标 Agent 分组（一个 Agent 可能有多个任务）
            agent_to_proposals: dict[str, list[NegotiationProposal]] = {}
            for p in self._proposals:
                agent_to_proposals.setdefault(p.target_agent, []).append(p)

            # 并发收集各 Agent 意见
            tasks = [
                self._collect_opinions(agent_name, proposals)
                for agent_name, proposals in agent_to_proposals.items()
                if agent_name in self._active_configs
            ]
            all_opinions_nested = await asyncio.gather(*tasks, return_exceptions=True)

            all_opinions: list[AgentOpinion] = []
            for result in all_opinions_nested:
                if isinstance(result, list):
                    all_opinions.extend(result)
                elif isinstance(result, BaseException):
                    logger.debug("micro_negotiation.agent_opinion_error", error=str(result))

            # 统计共识情况
            accept_count = sum(1 for o in all_opinions if o.opinion == "accept")
            total_count = len(all_opinions)

            logger.debug(
                "micro_negotiation.round",
                round=round_num,
                accept=accept_count,
                total=total_count,
            )

            # 多数 accept 或无有效意见 → 达成共识
            if total_count == 0 or accept_count == total_count:
                break

            # 更新黑板
            changed = self._apply_opinions(all_opinions)
            if not changed:
                break   # 黑板无变化，协商收敛

        # 将 proposals 转换回 a2a_requests 格式
        result = []
        for p in self._proposals:
            # 找到对应的原始 request（保留原始字段，如 context）
            orig = next(
                (r for r in self._original_requests
                 if r.get("task_id") == p.task_id),
                None,
            )
            merged = dict(orig or {})
            merged.update({
                "task_id": p.task_id,
                "target_agent": p.target_agent,
                "query": p.query,
                "depends_on": p.depends_on,
                "soft_depends_on": p.soft_depends_on,
            })
            result.append(merged)

        # 记录协商轮数到 state（可观测性）
        self._state["negotiation_rounds"] = rounds_used
        self._state["negotiation_plan"] = [
            {
                "task_id": p.task_id,
                "target_agent": p.target_agent,
                "query": p.query[:200],
            }
            for p in self._proposals
        ]

        return result

    async def _collect_opinions(
        self,
        agent_name: str,
        proposals: list[NegotiationProposal],
    ) -> list[AgentOpinion]:
        """
        以 agent_name 的视角，让 LLM 对分配给它的提案给出意见。
        LLM 使用该 Agent 的 system_prompt 构建视角。
        """
        config = self._active_configs.get(agent_name)
        if config is None:
            return []

        proposals_json = json.dumps(
            [
                {
                    "task_id": p.task_id,
                    "target_agent": p.target_agent,
                    "query": p.query,
                }
                for p in proposals
            ],
            ensure_ascii=False,
            indent=2,
        )

        system_content = _NEGOTIATION_SYSTEM.format(
            agent_display_name=getattr(config, "display_name", agent_name),
            agent_name=agent_name,
            agent_description=getattr(config, "description", "无职责描述"),
            proposals_json=proposals_json,
        )

        try:
            from src.llm.factory import llm_factory
            provider = llm_factory.get_primary()
            model = provider.get_chat_model(temperature=0.1, max_tokens=512)

            response = await model.ainvoke([
                SystemMessage(content=system_content),
                HumanMessage(content="请给出你对以上任务分配的意见。"),
            ])
            content = str(response.content).strip()

            # 兼容 Markdown 代码块包裹
            import re
            if "```" in content:
                m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", content)
                content = m.group(1) if m else content

            parsed = json.loads(content)
            opinions = []
            for item in (parsed if isinstance(parsed, list) else [parsed]):
                opinions.append(AgentOpinion(
                    task_id=str(item.get("task_id", "")),
                    opinion=str(item.get("opinion", "accept")),
                    suggested_target=str(item.get("suggested_target", "")),
                    suggested_query=str(item.get("suggested_query", "")),
                    confidence=float(item.get("confidence", 1.0)),
                    reason=str(item.get("reason", "")),
                ))
            return opinions

        except Exception as e:
            logger.debug(
                "micro_negotiation.llm_opinion_failed",
                agent=agent_name,
                error=str(e),
            )
            # 降级：对所有分配任务返回 accept（不阻塞协商流程）
            return [
                AgentOpinion(task_id=p.task_id, opinion="accept")
                for p in proposals
            ]

    def _apply_opinions(self, opinions: list[AgentOpinion]) -> bool:
        """
        将意见应用到黑板（proposals 列表）。

        规则：
        - refine：更新 query（若 suggested_query 非空）
        - delegate：更新 target_agent（若 suggested_target 非空且在 active_configs 中）
        - accept：不变

        返回 True 表示黑板发生了变化（继续下一轮协商）。
        """
        proposal_map = {p.task_id: p for p in self._proposals}
        changed = False

        for opinion in opinions:
            p = proposal_map.get(opinion.task_id)
            if p is None:
                continue

            if opinion.opinion == "refine" and opinion.suggested_query:
                p.query = opinion.suggested_query
                changed = True

            elif opinion.opinion == "delegate" and opinion.suggested_target:
                # 只委派到已知 Agent
                if opinion.suggested_target in self._active_configs:
                    p.target_agent = opinion.suggested_target
                    changed = True

        return changed
