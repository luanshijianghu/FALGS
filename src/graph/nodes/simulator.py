"""
WAM Simulator — 技能调用预推演节点

借鉴 World Action Model 分层设计理念：
- 上层：Supervisor / 业务 Agent 进行宏观任务规划
- 下层（本模块）：集成世界模型（World Model）对高风险 Skill 调用进行精细推演

工作原理：
1. RAG 检索：从 skill_execution_logs 检索相似历史样本（pgvector 余弦相似度）
2. LLM 推演：将 skill 元信息、输入参数、相似历史、simulation_hints 发给 LLM
3. 结构化输出：返回 SimResult（决策 + 预测结果 + 置信度）

决策三态：
- APPROVE : 预测执行安全，建议放行
- REJECT  : 预测高风险/有害，建议拒绝（Agent 重规划）
- REVIEW  : 不确定，建议转人工介入（HITL）

调用方式（在 skill_tool.py 内联调用，不作为 LangGraph 图节点）：
    result = await simulate(skill_name, parameters, simulation_hints, similar_logs)
    if result.decision == "REJECT":
        return f"推演拒绝: {result.rejection_reason}"
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

logger = structlog.get_logger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# 推演结果数据对象
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class SimResult:
    """推演器返回的结构化结果"""
    decision: str                        # "APPROVE" | "REJECT" | "REVIEW"
    predicted_outcome: str = ""          # 预测执行后的输出摘要
    predicted_side_effects: str = ""     # 预测副作用（数据修改、状态变更等）
    risk_score: float = 0.0             # 综合风险评分（0=极低, 1=极高）
    confidence: float = 0.8             # 推演置信度（0-1）
    rejection_reason: str = ""          # 拒绝原因（decision=REJECT 时填充）
    review_reason: str = ""             # 转人工原因（decision=REVIEW 时填充）


# ─────────────────────────────────────────────────────────────────────────────
# 系统提示词
# ─────────────────────────────────────────────────────────────────────────────

_SIMULATOR_SYSTEM_PROMPT = """你是一个技能调用推演专家（World Model Simulator）。

你的任务是在技能真正执行**之前**，根据提供的信息预测该调用的潜在结果和风险，并给出一个执行决策。

## 决策规则

| 决策 | 含义 | 使用场景 |
|------|------|----------|
| APPROVE | 批准执行 | 预测安全，无重大副作用或副作用可接受 |
| REJECT  | 拒绝执行 | 预测会导致有害结果（不可逆数据损坏、权限越界、触发大规模告警等）|
| REVIEW  | 转人工审核 | 不确定性高（历史样本少、参数异常、影响范围未知）|

## 输出格式（严格 JSON，无代码块）

```json
{
  "decision": "APPROVE",
  "predicted_outcome": "将返回过去24小时的告警列表，约20-50条记录",
  "predicted_side_effects": "只读操作，无数据修改",
  "risk_score": 0.05,
  "confidence": 0.92,
  "rejection_reason": "",
  "review_reason": ""
}
```

## 注意事项
- risk_score 范围 0.0-1.0；读操作通常 0.0-0.2，写操作 0.3-0.7，不可逆危险操作 0.7-1.0
- confidence 表示你对自己预测的把握程度
- 若历史样本中有完全相同或高度相似的成功案例，confidence 应相应提高
- 若历史样本显示该类调用曾失败，risk_score 应相应提高
- 只输出 JSON，不要有任何额外文字"""


# ─────────────────────────────────────────────────────────────────────────────
# 核心推演函数
# ─────────────────────────────────────────────────────────────────────────────

async def simulate(
    skill_name: str,
    parameters: dict,
    simulation_hints: str,
    similar_logs: list[dict],
    risk_level: str = "high",
) -> SimResult:
    """
    对一次技能调用进行 LLM 推演，返回 SimResult。

    参数：
    - skill_name       : 技能名称
    - parameters       : 调用参数
    - simulation_hints : 来自 SKILL.md 的风险提示文本
    - similar_logs     : 从 SkillExecutionLogStore 检索到的历史样本
    - risk_level       : 技能声明的风险等级
    """
    from src.llm.factory import llm_factory

    try:
        provider = llm_factory.get_primary()
        model = provider.get_chat_model(temperature=0.1)

        # ── 构造推演上下文 ────────────────────────────────────
        params_str = json.dumps(parameters, ensure_ascii=False, indent=2)

        # 历史样本摘要（最多取 5 条，控制 Token）
        history_lines = []
        for i, log in enumerate(similar_logs[:5], 1):
            decision = log.get("sim_decision", "SKIPPED")
            success = log.get("actual_success")
            result_snippet = str(log.get("actual_result") or "")[:120]
            error_snippet = str(log.get("actual_error") or "")[:80]
            sim_correct = log.get("sim_was_correct")
            similarity = log.get("similarity", 0.0)
            history_lines.append(
                f"样本{i}（相似度={similarity:.2f}）："
                f"推演={decision}, 实际成功={success}, "
                f"推演准确={sim_correct}, "
                f"结果摘要={result_snippet or error_snippet}"
            )
        history_text = "\n".join(history_lines) if history_lines else "暂无历史样本"

        hints_text = simulation_hints if simulation_hints else "（无额外提示）"

        user_content = f"""## 待推演的技能调用

**技能名称**: {skill_name}
**声明风险等级**: {risk_level}
**调用参数**:
```json
{params_str}
```

## 风险提示（来自技能声明）
{hints_text}

## 相似历史执行样本
{history_text}

请根据以上信息进行推演并输出 JSON 决策。"""

        messages = [
            SystemMessage(content=_SIMULATOR_SYSTEM_PROMPT),
            HumanMessage(content=user_content),
        ]

        response = await model.ainvoke(messages)
        raw = str(response.content).strip()

        # 提取 JSON（处理可能的 markdown 代码块）
        if "```" in raw:
            import re
            json_match = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", raw)
            raw = json_match.group(1) if json_match else raw

        data = json.loads(raw)

        decision = str(data.get("decision", "REVIEW")).upper()
        if decision not in ("APPROVE", "REJECT", "REVIEW"):
            decision = "REVIEW"

        def _clamp(val, default: float) -> float:
            """安全 float 转换并夹值到 [0, 1]，LLM 返回非法值时使用默认值。"""
            try:
                v = float(val)
                return max(0.0, min(1.0, v)) if v == v else default  # NaN check
            except (TypeError, ValueError):
                return default

        result = SimResult(
            decision=decision,
            predicted_outcome=str(data.get("predicted_outcome", "")),
            predicted_side_effects=str(data.get("predicted_side_effects", "")),
            risk_score=_clamp(data.get("risk_score"), 0.5),
            confidence=_clamp(data.get("confidence"), 0.7),
            rejection_reason=str(data.get("rejection_reason", "")),
            review_reason=str(data.get("review_reason", "")),
        )

        logger.info(
            "simulator.completed",
            skill=skill_name,
            decision=result.decision,
            risk_score=result.risk_score,
            confidence=result.confidence,
        )
        return result

    except Exception as e:
        # 推演失败时降级为 REVIEW（转人工），不阻塞主流程
        logger.warning("simulator.failed", skill=skill_name, error=str(e))
        return SimResult(
            decision="REVIEW",
            risk_score=0.5,
            confidence=0.0,
            review_reason=f"推演器异常，建议人工审核: {e}",
        )
