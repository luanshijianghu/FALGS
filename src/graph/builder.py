"""
LangGraph 图编译器 — 支持蓝绿热更新 + 文件驱动 Agent 动态加载
"""
from __future__ import annotations

import asyncio
from typing import Optional, Union

import structlog
from langgraph.graph import END, StateGraph
from langgraph.types import Send

from src.config import settings
from src.graph.edges import (
    make_memory_selector_router,
    route_after_agent,
    route_after_hitl,
    route_after_reviewer,
    route_after_rule_router,
)
from src.graph.state import GraphState
from src.graph.nodes.rule_router import create_rule_router_node
from src.graph.nodes.supervisor import create_supervisor_node
from src.agent_loader import load_all_agents, create_agent_node, AgentConfig

logger = structlog.get_logger(__name__)

# 全局图实例（蓝绿切换时原子替换）
_graph_lock = asyncio.Lock()
_compiled_graph = None
_active_agent_configs: dict = {}   # 最近一次编译时激活的 Agent 配置（供 a2a_coordinator 使用）


def get_active_configs() -> dict:
    """返回最近一次图编译时激活的 Agent 配置字典（key = agent name）"""
    return _active_agent_configs


async def _get_deactivated_agent_names() -> set[str]:
    """
    查询 DB 中 is_active=False 的 Agent 名称集合。
    若 DB 不可用或查询超时（10s），返回空集合（保守策略：不停用任何 Agent）。
    """
    try:
        from src.db.session import AsyncSessionLocal
        from src.control_plane.registry.agent_registry import AgentRegistryService

        async def _query() -> set[str]:
            async with AsyncSessionLocal() as db:
                service = AgentRegistryService()
                names = await service.list_inactive_names(db)
                return set(names)

        return await asyncio.wait_for(_query(), timeout=10.0)
    except asyncio.TimeoutError:
        logger.warning("builder.db_timeout", hint="查询停用列表超时，保守策略：不停用任何 Agent")
        return set()
    except Exception as e:
        logger.warning("builder.db_unavailable", error=str(e))
        return set()


def _make_supervisor_router_to_selector(route_key_map: dict[str, str]):
    """
    Supervisor → memory_strategy_selector 路由工厂。

    特殊节点直接路由，业务 Agent 目标统一先经过 memory_strategy_selector。
    memory_strategy_selector 后再由 make_memory_selector_router 决定竞速或直通。
    """
    _SPECIAL_NODES = {
        "parallel_planner", "dynamic_orchestrator", "hitl",
        "supervisor", "direct_answer", "deny_direct_skill",
    }

    def _route(state) -> str:
        if state.get("hitl_required"):
            return "hitl"

        intent = state.get("next_agent") or state.get("intent", "")

        # unknown / supervisor 异常 → 直接回答，不经过 memory_strategy_selector
        if intent == "direct_answer":
            return "direct_answer"

        if intent == "parallel_planner":
            return "parallel_planner"

        # 权限拒绝节点 → 直接路由，不经过记忆选择器
        if intent == "deny_direct_skill":
            return "deny_direct_skill"

        # Layer 2：低置信度 + 未知意图 → 动态编排器
        from src.config import settings
        if (
            settings.dynamic_orchestrator_enabled
            and state.get("supervisor_confidence", 1.0)
                < settings.dynamic_orchestrator_confidence_threshold
            and intent not in route_key_map
            and intent not in _SPECIAL_NODES
            and not state.get("dynamic_routed")
        ):
            return "dynamic_orchestrator"

        # 业务 Agent 目标 → 先经过 memory_strategy_selector
        if intent in route_key_map or intent in route_key_map.values():
            return "memory_strategy_selector"

        # 已经过动态编排器（dynamic_routed=True），直接路由到目标
        if state.get("dynamic_routed") and intent:
            # 仍然经过 memory_strategy_selector
            return "memory_strategy_selector"

        return "supervisor"

    return _route


def _make_parallel_planner_router(
    agent_node_names: list[str],
) -> callable:
    """
    parallel_planner 后的条件边工厂。

    路由策略：
    - plan 为空           → supervisor（规划失败降级）
    - a2a_requests 非空   → a2a_coordinator（有依赖任务，走波次执行）
    - a2a_requests 为空   → Send 扇出（全部独立任务，走 LangGraph 原生并行）

    使用工厂而非全局函数，将 agent_node_names 通过闭包注入，
    避免在路由时重复扫描文件系统。
    """
    agent_node_set = set(agent_node_names)

    def _route(state) -> Union[str, list[Send]]:
        plan = state.get("plan", [])
        if not plan:
            return "supervisor"

        # 有依赖任务 → a2a_coordinator 波次执行（已在 parallel_planner 中填入 a2a_requests）
        if state.get("a2a_requests"):
            return "a2a_coordinator"

        # 全部独立 → LangGraph Send API 原生并行
        sends: list[Send] = []
        for task in plan:
            agent_name = task.get("target_agent", "")
            if agent_name not in agent_node_set:
                continue
            sends.append(Send(agent_name, {
                **state,
                "user_input": task.get("query", ""),
                "parallel_task_id": task.get("task_id", ""),
                # 子任务独立复杂度评分（覆盖父任务整体复杂度）
                "task_complexity": task.get("task_complexity", -1.0),
                # 清理子执行上下文，防止状态污染
                "a2a_requests": [],
                "parallel_results": [],
                "messages": [],
                "final_response": "",
                "retry_count": 0,
                "reviewer_feedback": "",
                "reviewer_hints": [],
                # P0: 重置成本计数为 0，各分支只记录自身增量
                # parallel_aggregator 会将所有分支增量累加回父 state
                # 若不重置，LangGraph"最后写入覆盖"语义会导致父 state 只保留一个分支的成本
                "cost_usd": 0.0,
                "total_input_tokens": 0,
                "total_output_tokens": 0,
            }))

        return sends if sends else "supervisor"

    return _route


def _build_graph(active_configs: dict[str, AgentConfig]):
    """
    构建 LangGraph 状态机。
    active_configs: 经过停用过滤后的 Agent 配置字典（key = agent name）
    """
    from src.graph.nodes.memory_agent import memory_agent_node
    from src.graph.nodes.direct_answer import direct_answer_node
    from src.graph.nodes.reviewer import reviewer_node
    from src.graph.nodes.a2a_coordinator import a2a_coordinator_node
    from src.graph.nodes.parallel_planner import parallel_planner_node
    from src.graph.nodes.parallel_aggregator import parallel_aggregator_node
    from src.graph.nodes.dynamic_orchestrator import dynamic_orchestrator_node
    from src.graph.nodes.memory_strategy_selector import memory_strategy_selector_node
    from src.graph.nodes.memory_race_aggregator import memory_race_aggregator_node
    from src.graph.harness.hitl import hitl_node

    workflow = StateGraph(GraphState)

    # ── 固定节点注册（三个核心节点均从 active_configs 动态构建）──────
    # rule_router：从 keywords/description 构建关键词正则，热加载自动同步
    workflow.add_node("rule_router", create_rule_router_node(active_configs))
    # supervisor：从 description 动态生成路由系统提示词
    workflow.add_node("supervisor", create_supervisor_node(active_configs))
    workflow.add_node("a2a_coordinator", a2a_coordinator_node)
    workflow.add_node("parallel_planner", parallel_planner_node)
    workflow.add_node("parallel_aggregator", parallel_aggregator_node)
    workflow.add_node("dynamic_orchestrator", dynamic_orchestrator_node)
    workflow.add_node("memory_strategy_selector", memory_strategy_selector_node)
    workflow.add_node("memory_race_aggregator", memory_race_aggregator_node)
    from src.graph.nodes.deny_direct_skill import deny_direct_skill_node

    workflow.add_node("memory_agent", memory_agent_node)
    workflow.add_node("direct_answer", direct_answer_node)
    workflow.add_node("reviewer", reviewer_node)
    workflow.add_node("hitl", hitl_node)
    workflow.add_node("deny_direct_skill", deny_direct_skill_node)

    # ── 动态填充 master_agent 的公共 Skill 列表 ────────────────────
    # 公共 Skill = 全部已定义 Skill − 所有非系统 Agent 已声明的 Skill
    if "master_agent" in active_configs:
        from src.graph.nodes.supervisor import _load_skill_names_from_dir
        _bound = {
            skill
            for name, cfg in active_configs.items()
            if not cfg.is_system
            for skill in cfg.allowed_skills
        }
        _public = list(_load_skill_names_from_dir() - _bound)
        active_configs["master_agent"].allowed_skills = _public
        logger.info("builder.master_agent_public_skills", skills=_public)

    # ── 动态注册业务 Agent 节点（含 system agents）────────────────
    agent_node_names: list[str] = []
    for agent_name, config in active_configs.items():
        node_fn = create_agent_node(config)
        workflow.add_node(agent_name, node_fn)
        agent_node_names.append(agent_name)
        logger.info(
            "builder.agent_registered",
            name=agent_name,
            route_key=config.route_key,
            is_system=config.is_system,
        )

    # ── 入口 ───────────────────────────────────────────────────────
    workflow.set_entry_point("rule_router")

    # ── 构建动态路由表 ─────────────────────────────────────────────
    # route_key_map: {"alarm": "alarm_admin", "asset": "asset_admin", ...}
    route_key_map: dict[str, str] = {
        config.route_key: name
        for name, config in active_configs.items()
    }
    memory_selector_router = make_memory_selector_router(route_key_map)

    # ── 条件边：rule_router ────────────────────────────────────────
    rule_router_targets: dict[str, str] = {"supervisor": "supervisor"}
    # 支持规则路由直接命中 Agent（next_agent 字段已是 agent name）
    for name in agent_node_names:
        rule_router_targets[name] = name
    # 兼容旧 route_key（如 "alarm" 直接命中）
    for key, name in route_key_map.items():
        rule_router_targets[key] = name
    # 安全兜底：checkpointer 中遗留的特殊节点名称 → 重新交由 supervisor 决策
    # （rule_router 无法直接路由到这些节点，避免 KeyError）
    for _special in ("parallel_planner", "direct_answer", "deny_direct_skill",
                     "dynamic_orchestrator", "memory_strategy_selector"):
        if _special not in rule_router_targets:
            rule_router_targets[_special] = "supervisor"

    workflow.add_conditional_edges(
        "rule_router",
        route_after_rule_router,
        rule_router_targets,
    )

    # ── 条件边：supervisor → memory_strategy_selector（Agent 目标经过记忆策略选择）──
    # 特殊节点（parallel_planner / dynamic_orchestrator / hitl）直接路由，不经过记忆选择器
    # 业务 Agent 目标统一经过 memory_strategy_selector（门控后决定是否竞速）
    supervisor_targets: dict[str, str] = {
        "supervisor": "supervisor",
        "hitl": "hitl",
        "parallel_planner": "parallel_planner",
        "dynamic_orchestrator": "dynamic_orchestrator",
        "memory_strategy_selector": "memory_strategy_selector",
        "direct_answer": "direct_answer",
        "deny_direct_skill": "deny_direct_skill",
    }
    supervisor_router_to_selector = _make_supervisor_router_to_selector(route_key_map)

    workflow.add_conditional_edges(
        "supervisor",
        supervisor_router_to_selector,
        supervisor_targets,
    )

    # ── 动态编排器 → memory_strategy_selector（同样经过记忆策略选择）──
    workflow.add_conditional_edges(
        "dynamic_orchestrator",
        supervisor_router_to_selector,
        supervisor_targets,
    )

    # ── memory_strategy_selector → 业务 Agent（竞速扇出或直接路由）──
    memory_selector_targets: dict[str, str] = {"supervisor": "supervisor"}
    for name in agent_node_names:
        memory_selector_targets[name] = name

    workflow.add_conditional_edges(
        "memory_strategy_selector",
        memory_selector_router,
        memory_selector_targets,
    )

    # ── 并行规划器 → 路由：独立任务走 Send API，有依赖走协调器 ────
    parallel_planner_router = _make_parallel_planner_router(agent_node_names)
    parallel_planner_targets: dict[str, str] = {
        "supervisor": "supervisor",
        "a2a_coordinator": "a2a_coordinator",
    }
    for name in agent_node_names:
        parallel_planner_targets[name] = name
    workflow.add_conditional_edges(
        "parallel_planner",
        parallel_planner_router,
        parallel_planner_targets,
    )

    # ── parallel_aggregator → Reviewer 评审 ───────────────────
    workflow.add_edge("parallel_aggregator", "reviewer")

    # ── 各业务 Agent → Reviewer / A2A / parallel_aggregator / memory_race_aggregator / END ──
    for agent_name in agent_node_names:
        workflow.add_conditional_edges(
            agent_name,
            route_after_agent,
            {
                "reviewer": "reviewer",
                "skill_executor": "reviewer",           # skill 结果在 agent 内完成
                "a2a_coordinator": "a2a_coordinator",
                "parallel_aggregator": "parallel_aggregator",       # P3: Send fan-in
                "memory_race_aggregator": "memory_race_aggregator", # Memory Race fan-in
                "cancelled": END,                       # 用户主动取消 → 直接结束
            },
        )

    # ── memory_race_aggregator → Reviewer（聚合完成后正常评审）────
    workflow.add_edge("memory_race_aggregator", "reviewer")

    # ── A2A 协调器执行完毕 → Reviewer 评审 ────────────────────────
    workflow.add_edge("a2a_coordinator", "reviewer")

    # ── Reviewer 评分后路由（动态）────────────────────────────────
    reviewer_targets: dict[str, str] = {
        "memory_agent": "memory_agent",
        "supervisor": "supervisor",
        "hitl": "hitl",
    }
    for name in agent_node_names:
        reviewer_targets[name] = name

    workflow.add_conditional_edges(
        "reviewer",
        route_after_reviewer,
        reviewer_targets,
    )

    # direct_answer / deny_direct_skill 跳过 Reviewer，直接写记忆后结束
    workflow.add_edge("direct_answer", "memory_agent")
    workflow.add_edge("deny_direct_skill", "memory_agent")
    workflow.add_edge("memory_agent", END)
    # HITL 后路由：确认/实质回复 → memory_agent；高风险审核通过 → 原 Agent；等待 → END
    hitl_targets: dict[str, str] = {
        "END": END,
        "wait": END,
        "memory_agent": "memory_agent",
    }
    for name in agent_node_names:
        hitl_targets[name] = name
    workflow.add_conditional_edges(
        "hitl",
        route_after_hitl,
        hitl_targets,
    )

    # 若 checkpointer 未注入（lifespan 初始化失败），回退到 MemorySaver 保证状态持久化
    effective_checkpointer = _checkpointer
    if effective_checkpointer is None:
        from langgraph.checkpoint.memory import MemorySaver
        effective_checkpointer = MemorySaver()
        logger.warning(
            "builder.checkpointer_fallback",
            hint="checkpointer 未注入，使用 MemorySaver 兜底（重启后状态会丢失）",
        )

    return workflow.compile(
        checkpointer=effective_checkpointer,
        interrupt_before=["hitl"],
    )


# 全局 checkpointer 实例（启动时由 main.py 通过 set_checkpointer 注入）
_checkpointer = None


def set_checkpointer(cp) -> None:
    """由 main.py lifespan 注入 checkpointer 实例。必须在 compile_graph() 之前调用。"""
    global _checkpointer
    # _graph_lock 是 asyncio.Lock，此处为同步调用（启动阶段），
    # asyncio 单线程模型保证与 compile_graph() 不并发，直接赋值即可。
    # 若将来支持运行时热替换 checkpointer，需改为 async 并使用 _graph_lock。
    if _compiled_graph is not None:
        logger.warning(
            "builder.checkpointer_set_after_compile",
            hint="图已编译后更换 checkpointer，需重新调用 compile_graph() 生效",
        )
    _checkpointer = cp
    logger.info("builder.checkpointer_set", type=type(cp).__name__)


def get_checkpointer():
    return _checkpointer


async def compile_graph():
    """编译图并存入全局变量"""
    global _compiled_graph

    # 1. 从文件系统加载所有 Agent 定义
    all_configs = load_all_agents()

    # 2. 查询 DB：哪些 Agent 被显式停用（is_active=False）
    deactivated = await _get_deactivated_agent_names()

    # 3. 排除已停用的（文件存在但 DB 标记为停用）
    active_configs = {
        k: v for k, v in all_configs.items() if k not in deactivated
    }

    if not active_configs:
        logger.warning("builder.no_active_agents", deactivated=list(deactivated))

    async with _graph_lock:
        _compiled_graph = _build_graph(active_configs)
        global _active_agent_configs
        _active_agent_configs = active_configs
        logger.info(
            "graph.compiled",
            active_agents=list(active_configs.keys()),
            deactivated=list(deactivated),
            checkpointer=type(_checkpointer).__name__ if _checkpointer else "None",
        )

    # 异步同步 Agent 能力到 Capability Registry（fire-and-forget，不阻塞图编译）
    # DB 不可用时此步骤静默失败，动态编排器降级到关键词匹配
    asyncio.create_task(
        _sync_capability_registry(active_configs),
        name="capability_registry.sync",
    )

    return _compiled_graph


async def _sync_capability_registry(active_configs: dict) -> None:
    """后台任务：将 active_configs 同步写入 pgvector Capability Registry。"""
    try:
        from src.graph.harness.capability_registry import get_capability_registry
        registry = get_capability_registry()
        # 系统内置 Agent（is_system=True）不参与动态编排器的语义发现
        business_configs = {k: v for k, v in active_configs.items() if not getattr(v, "is_system", False)}
        await registry.sync_agents(business_configs)
    except Exception as e:
        logger.warning("capability_registry.sync_task_failed", error=str(e))


async def rebuild_graph():
    """热更新触发的图重编译（蓝绿切换）"""
    logger.info("graph.rebuilding")
    await compile_graph()
    logger.info("graph.rebuilt")


def get_graph():
    """获取当前编译好的图（非阻塞）"""
    return _compiled_graph
