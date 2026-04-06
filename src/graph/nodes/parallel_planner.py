"""
并行规划器节点 — 复杂请求的意图拆解与并行任务调度

职责：
1. 使用 LLM 结构化输出将复杂的用户请求拆解为独立子任务（Planning）
2. 校验 target_agent 合法性，过滤幻觉名称（Validation）
3. 将任务写入 a2a_requests，保留 task_id + depends_on 供协调器波次调度（Execution）
4. 设置 parallel_planned=True，触发 A2A 协调器使用 LLM 合成最终答案（Aggregation）

触发条件：Supervisor 判断请求跨越多个业务域时，输出 next_agent="parallel_planner"
"""
from __future__ import annotations

import warnings
import structlog
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

# LangChain + Pydantic v2 兼容性问题：with_structured_output 内部会将解析后的模型对象
# 存入 AIMessage.parsed 字段，Pydantic v2 序列化时发现该字段类型注解为 None 而实际是对象，
# 触发 UserWarning。此行为不影响功能，过滤该警告避免日志噪声。
warnings.filterwarnings(
    "ignore",
    message="Pydantic serializer warnings",
    category=UserWarning,
)

from src.graph.state import GraphState
from src.llm.factory import llm_factory
from src.observability.langfuse_client import tracer

logger = structlog.get_logger(__name__)


# ── 结构化输出 Schema ────────────────────────────────────────────────────────

class _TaskItem(BaseModel):
    task_id: str = Field(description="唯一任务标识，如 T1、T2")
    description: str = Field(default="", description="任务说明")
    target_agent: str = Field(description="目标 Agent 的 name 字段（必须来自可用列表）")
    query: str = Field(description="发给该 Agent 的完整指令（含足够上下文）")
    depends_on: list[str] = Field(
        default_factory=list,
        description="硬依赖前置任务的 task_id 列表，无依赖则为空数组。硬依赖任务必须等待前置任务完成后再启动。",
    )
    soft_depends_on: list[str] = Field(
        default_factory=list,
        description=(
            "软依赖前置任务的 task_id 列表，无软依赖则为空数组。"
            "软依赖任务与前置任务同时并行启动；若本任务首次执行返回空结果，"
            "则等待软依赖任务结果并利用其补充信息（如主机名、资产信息）重试。"
        ),
    )
    task_complexity: float = Field(
        default=-1.0,
        description=(
            "该子任务的复杂度评分（0.0~1.0）。"
            "0~0.3：简单查询，直接检索即可；"
            "0.3~0.6：中等复杂度，需要多步推理或聚合；"
            "0.6~1.0：高复杂度，需要深度分析、跨系统关联或复杂决策。"
        ),
    )


class _PlanOutput(BaseModel):
    tasks: list[_TaskItem] = Field(description="子任务列表")
    reason: str = Field(default="", description="拆解依据说明")


def _has_cycle(tasks: list["_TaskItem"]) -> bool:
    """
    使用 Kahn 算法检测 DAG 是否存在循环依赖。
    同时检查 depends_on（硬依赖）和 soft_depends_on（软依赖），防止互等死锁。
    返回 True 表示存在环路（无法安全调度）。
    """
    # 构建 task_id 集合与入度表
    task_ids = {t.task_id for t in tasks if t.task_id}
    in_degree: dict[str, int] = {tid: 0 for tid in task_ids}
    adj: dict[str, list[str]] = {tid: [] for tid in task_ids}

    for task in tasks:
        # 硬依赖 + 软依赖均参与环路检测，防止软依赖互等导致死锁
        all_deps = list(task.depends_on) + list(task.soft_depends_on)
        for dep in all_deps:
            if dep in task_ids and task.task_id in task_ids:
                in_degree[task.task_id] = in_degree.get(task.task_id, 0) + 1
                adj.setdefault(dep, []).append(task.task_id)

    queue = [tid for tid, deg in in_degree.items() if deg == 0]
    processed = 0
    while queue:
        node = queue.pop()
        processed += 1
        for neighbor in adj.get(node, []):
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    return processed != len(task_ids)


_PLANNER_SYSTEM_PROMPT = """\
你是一个任务规划专家，负责将复杂的用户请求拆解为可执行的子任务。

可用 Agent 列表（name → 职责）：
{agents_block}

任务拆解规则：
1. 识别用户请求中相互独立的子目标，为每个子目标选择最合适的 target_agent
2. target_agent 必须来自上方可用 Agent 列表（name 字段，严格匹配，禁止创造新名称）
3. depends_on（硬依赖）：填写必须等待其完成才能启动的前置任务 task_id（无硬依赖则为空数组）
   - 适用场景：本任务的输入完全依赖前置任务结果，无法提前启动
4. soft_depends_on（软依赖）：填写与本任务并行运行但结果可能有帮助的前置任务 task_id（无软依赖则为空数组）
   - 适用场景：本任务可以先用已知信息（如 IP）独立运行；若返回空结果，再等待软依赖结果（如主机名/告警指标名）后重试
   - 典型示例1：用户提供 IP 查询告警，系统同时查询资产（获取主机名）；告警先以 IP 查询，无结果时用资产返回的主机名重试
   - 典型示例2：查询告警触发规则时，rule_admin 应同时软依赖 asset_admin（获取主机名）和 alarm_admin（获取告警指标名，用于精确匹配对应规则）；规则任务先尝试直接查询，无结果时用 asset/alarm 补充信息重试
5. query 应包含子任务所需的完整上下文，确保子 Agent 能独立执行
6. 有硬依赖的任务无需重复前置任务的 query，只需说明"基于 T1 结果"即可
7. 有软依赖的任务 query 填写首次尝试的查询内容（如以 IP 直接查询），无需提及软依赖任务
8. task_complexity（每个子任务单独评估，0.0~1.0）：
   - 0~0.3：简单查询（单一条件精确检索，无推理）
   - 0.3~0.6：中等（需多步推理、条件过滤或结果聚合）
   - 0.6~1.0：复杂（跨系统关联、异常分析、根因推断或复杂决策）
   注意：各子任务应独立评估，不得继承整体请求的复杂度"""


async def parallel_planner_node(state: GraphState) -> GraphState:
    """
    并行规划节点：
    1. LLM 结构化输出拆解用户意图为独立子任务
    2. 校验 target_agent 合法性，过滤非法 target（防 LLM 幻觉）
    3. 构建 a2a_requests（含 task_id + depends_on，供协调器波次调度）
    4. 设置 parallel_planned=True，触发后续 LLM 语义合成
    """
    user_input = state.get("user_input", "")
    trace_id = state.get("trace_id", "")

    with tracer.span(name="parallel_planner", trace_id=trace_id, input=user_input) as span:
        # 获取活跃 Agent 列表（编译时缓存，零磁盘 I/O）
        from src.graph.builder import get_active_configs
        all_agents = get_active_configs()
        if not all_agents:
            from src.agent_loader import load_all_agents
            all_agents = load_all_agents()

        agents_block = "\n".join(
            f"- {name}: {cfg.display_name} — {cfg.description or cfg.display_name}"
            for name, cfg in all_agents.items()
        )

        provider = llm_factory.get_for_node("parallel_planner")
        base_model = provider.get_chat_model(temperature=0.0, max_tokens=1024)
        # include_raw=False：明确告知 Pydantic v2 不保留原始响应，避免 parsed 字段序列化警告
        model = base_model.with_structured_output(_PlanOutput, include_raw=False)

        messages = [
            SystemMessage(
                content=_PLANNER_SYSTEM_PROMPT.format(agents_block=agents_block)
            ),
            HumanMessage(content=f"用户请求：{user_input}"),
        ]

        try:
            plan: _PlanOutput = await model.ainvoke(messages)
            llm_factory.record_success()

            tasks = plan.tasks
            reason = plan.reason

            logger.info(
                "parallel_planner.decomposed",
                task_count=len(tasks),
                reason=reason,
            )
            span.event("planner.decomposed", task_count=len(tasks), reason=reason)

            if not tasks:
                logger.warning("parallel_planner.empty_plan", user_input=user_input)
                return {
                    **state,
                    "current_agent": "parallel_planner",
                    "next_agent": "supervisor",
                    "plan": [],
                    "parallel_planned": False,
                }

            # ── task_id 唯一性校验（防 LLM 生成重复 ID 导致 DAG 结果覆盖）──
            seen_ids: set[str] = set()
            deduped_tasks: list[_TaskItem] = []
            for task in tasks:
                if task.task_id and task.task_id in seen_ids:
                    logger.warning(
                        "parallel_planner.duplicate_task_id",
                        task_id=task.task_id,
                        target=task.target_agent,
                    )
                    span.event("planner.duplicate_task_id", task_id=task.task_id)
                    continue
                if task.task_id:
                    seen_ids.add(task.task_id)
                deduped_tasks.append(task)
            tasks = deduped_tasks

            # ── target_agent 合法性校验（防 LLM 幻觉）───────────────────────
            valid_tasks: list[_TaskItem] = []
            for task in tasks:
                if task.target_agent in all_agents:
                    valid_tasks.append(task)
                else:
                    logger.warning(
                        "parallel_planner.invalid_target_filtered",
                        task_id=task.task_id,
                        target=task.target_agent,
                        available=list(all_agents.keys()),
                    )
                    span.event(
                        "planner.invalid_target",
                        task_id=task.task_id,
                        target=task.target_agent,
                    )

            if not valid_tasks:
                logger.warning(
                    "parallel_planner.all_targets_invalid", user_input=user_input
                )
                return {
                    **state,
                    "current_agent": "parallel_planner",
                    "next_agent": "supervisor",
                    "plan": [],
                    "parallel_planned": False,
                }

            # ── DAG 环路检测（Kahn 算法）─────────────────────────────────────
            if _has_cycle(valid_tasks):
                logger.error(
                    "parallel_planner.dag_cycle_detected",
                    tasks=[{"id": t.task_id, "deps": t.depends_on} for t in valid_tasks],
                )
                span.event("planner.dag_cycle", task_count=len(valid_tasks))
                return {
                    **state,
                    "current_agent": "parallel_planner",
                    "next_agent": "supervisor",
                    "plan": [],
                    "parallel_planned": False,
                    "error": "并行规划失败：任务依赖图存在循环依赖，已降级重新路由",
                }

            # ── 分流策略：有依赖（硬/软）→ a2a_coordinator；全独立 → Send API ──
            has_any_deps = any(t.depends_on or t.soft_depends_on for t in valid_tasks)

            plan_dicts = [t.model_dump() for t in valid_tasks]
            span.set_output({
                "task_count": len(valid_tasks),
                "has_deps": has_any_deps,
                "tasks": [
                    {"id": t.task_id, "target": t.target_agent, "query": t.query[:100]}
                    for t in valid_tasks
                ],
            })

            if has_any_deps:
                # 有拓扑依赖（硬/软）→ 需要波次执行，放入 a2a_requests 走协调器
                a2a_requests: list[dict] = [
                    {
                        "task_id": task.task_id,
                        "target_agent": task.target_agent,
                        "query": task.query,
                        "depends_on": task.depends_on,
                        "soft_depends_on": task.soft_depends_on,
                        "task_complexity": task.task_complexity,
                        "context": {},
                    }
                    for task in valid_tasks
                ]
                logger.info(
                    "parallel_planner.route_to_coordinator",
                    count=len(a2a_requests),
                    targets=[r["target_agent"] for r in a2a_requests],
                )
                return {
                    **state,
                    "current_agent": "parallel_planner",
                    "plan": plan_dicts,
                    "a2a_requests": a2a_requests,
                    "parallel_planned": True,
                }
            else:
                # 全部独立 → 走 LangGraph Send API 原生并行（条件边负责 Send 分发）
                # a2a_requests 置空，条件边读取 plan 生成 Send 对象
                logger.info(
                    "parallel_planner.route_to_send",
                    count=len(valid_tasks),
                    targets=[t.target_agent for t in valid_tasks],
                )
                return {
                    **state,
                    "current_agent": "parallel_planner",
                    "plan": plan_dicts,
                    "a2a_requests": [],       # 空：Send 路径不使用 a2a_requests
                    "parallel_planned": True,
                }

        except Exception as e:
            llm_factory.record_failure()
            logger.error("parallel_planner.error", error=str(e))
            return {
                **state,
                "current_agent": "parallel_planner",
                "next_agent": "supervisor",
                "plan": [],
                "parallel_planned": False,
                "error": f"并行规划失败: {e}",
            }
