"""
统一工具注册表 — Agent 工具的单一可信来源

设计目标：
  - 取代 agent_loader._pre_build_tools() 中的硬编码逻辑
  - 支持按 AgentConfig.capabilities.tools 对工具类别做声明式开关
  - 支持 allowed_skills 在执行层强制拦截（非 prompt hint）
  - 支持 MCP 工具按 mcp_servers 白名单过滤
  - MCP 工具在 gateway 初始化后通过 register_mcp() 一次性注册，不再每次请求懒加载

工具分类（category）：
  memory   — 主动记忆检索工具（create_memory_tool）
  skill    — 技能调用工具（create_skill_tool），allowed_skills 在执行层拦截
  a2a      — Agent 间协作工具（create_a2a_tool），仅在 a2a_depth==0 时可用
  command  — Shell 命令执行工具（create_command_tool），受 settings 全局门控
  mcp      — MCP 外部工具，按 ctx.allowed_mcp_servers 白名单过滤

AgentConfig.capabilities.tools 配置示例（agent.md front matter）：
  capabilities:
    tools:
      memory: true       # 默认 true
      skill: true        # 默认 true
      a2a: true          # 默认 true（仍受 a2a_depth==0 约束）
      command: false     # 默认 false（仍受 settings 全局门控）
      mcp_servers:       # null=全部允许; []=禁用MCP; ["server1"]=白名单
        - filesystem-mcp
  allowed_skills:        # null=全部允许; []=禁用skill; ["name"]=白名单
    - query_alarm_list
    - acknowledge_alarm

使用方式：
  # 应用启动时（gateway 初始化后）
  from src.graph.tools.registry import tool_registry
  tool_registry.register_mcp(gateway)

  # agent_node 构建工具列表时
  ctx = ToolBuildContext(user_id=..., trace_id=..., ...)
  tools = tool_registry.get_for_agent(config, ctx)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import structlog

logger = structlog.get_logger(__name__)


# ── 数据结构 ──────────────────────────────────────────────────────────────────

@dataclass
class ToolBuildContext:
    """
    agent_node 构建工具列表时的运行时上下文。
    由 _pre_build_tools 收集后传入 tool_registry.get_for_agent()。
    """
    user_id: str
    trace_id: str
    thread_id: str
    agent_name: str
    a2a_depth: int
    allowed_skills: list[str] | None        # None=全部允许; []=禁止所有; [名]=白名单
    allowed_mcp_servers: list[str] | None   # None=全部允许; []=禁止MCP; [名]=白名单
    user_role: str = ""                     # 来自 JWT，供 skill 角色校验使用


@dataclass
class _ToolSpec:
    key: str            # 注册表唯一键（重复注册时覆盖旧值）
    category: str       # "memory" | "skill" | "a2a" | "command" | "mcp"
    factory: Callable   # factory(ctx: ToolBuildContext) -> Tool | list[Tool] | None
    multi: bool = False # True 时 factory 返回 list[Tool]，False 时返回单个 Tool 或 None


# ── 注册表核心 ─────────────────────────────────────────────────────────────────

class ToolRegistry:
    """
    全局工具注册表。

    静态工具（memory/skill/a2a/command）在模块导入时完成注册；
    MCP 工具在 gateway 初始化后通过 register_mcp() 动态注册，替换旧有 MCP 条目。
    """

    def __init__(self) -> None:
        self._specs: list[_ToolSpec] = []

    # ── 注册 API ──────────────────────────────────────────────────────────────

    def register(
        self,
        key: str,
        category: str,
        factory: Callable,
        *,
        multi: bool = False,
    ) -> None:
        """注册工具规格。相同 key 会覆盖旧注册（幂等）。"""
        self._specs = [s for s in self._specs if s.key != key]
        self._specs.append(_ToolSpec(key=key, category=category, factory=factory, multi=multi))
        logger.debug("tool_registry.registered", key=key, category=category)

    def register_mcp(self, gateway: Any) -> None:
        """
        从 MCPGateway 注册所有 MCP 工具（单条 multi=True 条目）。

        应用启动时调用一次；再次调用会替换旧的 MCP 注册（支持网关热重载）。
        gateway 为 None 或无活跃连接时静默跳过（非致命）。
        """
        # 清除旧 MCP 注册
        self._specs = [s for s in self._specs if s.category != "mcp"]

        if not gateway or not gateway.is_active():
            logger.info("tool_registry.mcp_skipped", reason="gateway inactive or None")
            return

        # 捕获 gateway 引用供 factory 闭包使用
        _gateway = gateway

        def _mcp_factory(ctx: ToolBuildContext) -> list:
            from src.mcp.tool_adapter import create_mcp_tools
            return create_mcp_tools(_gateway, allowed_servers=ctx.allowed_mcp_servers)

        self._specs.append(
            _ToolSpec(key="__mcp__", category="mcp", factory=_mcp_factory, multi=True)
        )
        total = len(gateway.list_tools())
        logger.info("tool_registry.mcp_registered", tool_count=total)

    # ── 查询 API ──────────────────────────────────────────────────────────────

    def get_for_agent(self, config: Any, ctx: ToolBuildContext) -> list:
        """
        按 AgentConfig.capabilities.tools 过滤并构建工具列表。

        过滤优先级：
          1. capabilities.tools.<category> = false  → 排除该类别所有工具
          2. a2a 类别：a2a_depth != 0              → 排除
          3. command 类别：settings 全局门控关       → 排除
          4. mcp 类别：ctx.allowed_mcp_servers 白名单（在 tool_adapter 内部过滤）
          5. 默认：全部包含（向后兼容，无 capabilities 时行为不变）
        """
        caps: dict = getattr(config, "capabilities", None) or {}
        tool_caps: dict = (caps.get("tools") or {}) if isinstance(caps, dict) else {}

        tools: list = []

        for spec in self._specs:
            # ── 1. Category 开关（bool gate）────────────────────────────────
            if isinstance(tool_caps, dict) and spec.category in tool_caps:
                cap_val = tool_caps[spec.category]
                if isinstance(cap_val, bool) and not cap_val:
                    logger.debug(
                        "tool_registry.skipped_by_cap",
                        key=spec.key,
                        category=spec.category,
                        agent=ctx.agent_name,
                    )
                    continue

            # ── 2. A2A：仅顶层 Agent（depth==0）可用 ───────────────────────
            if spec.category == "a2a" and ctx.a2a_depth != 0:
                continue

            # ── 3. Command：门控逻辑 ─────────────────────────────────────────
            # sandbox_enabled=False（本机模式）：无沙箱隔离，天然允许执行命令
            # sandbox_enabled=True（Docker 模式）：需 sandbox_allow_shell_command=True 才开放
            if spec.category == "command":
                from src.config import settings
                if settings.sandbox_enabled and not settings.sandbox_allow_shell_command:
                    continue

            # ── 4. 工厂调用 ──────────────────────────────────────────────────
            try:
                result = spec.factory(ctx)
            except Exception as e:
                logger.warning(
                    "tool_registry.factory_error",
                    key=spec.key,
                    category=spec.category,
                    error=str(e),
                )
                continue

            if result is None:
                continue

            if spec.multi:
                if isinstance(result, list):
                    tools.extend(result)
            else:
                tools.append(result)

        logger.debug(
            "tool_registry.built",
            agent=ctx.agent_name,
            count=len(tools),
            names=[getattr(t, "name", str(t)) for t in tools],
        )
        return tools


# ── 全局单例 ──────────────────────────────────────────────────────────────────

tool_registry = ToolRegistry()


# ── 静态工具注册（模块导入时执行）──────────────────────────────────────────────

def _memory_factory(ctx: ToolBuildContext):
    from src.graph.tools.memory_tool import create_memory_tool
    return create_memory_tool(ctx.user_id)


def _skill_factory(ctx: ToolBuildContext):
    from src.graph.tools.skill_tool import create_skill_tool
    return create_skill_tool(
        ctx.user_id,
        ctx.trace_id,
        ctx.thread_id,
        allowed_skills=ctx.allowed_skills,
        user_role=ctx.user_role,
    )


def _a2a_factory(ctx: ToolBuildContext):
    from src.graph.tools.a2a_tool import create_a2a_tool
    return create_a2a_tool(ctx.agent_name, ctx.a2a_depth)


def _command_factory(ctx: ToolBuildContext):
    from src.graph.tools.command_tool import create_command_tool
    return create_command_tool(ctx.user_id, ctx.trace_id)


tool_registry.register("memory",  "memory",  _memory_factory)
tool_registry.register("skill",   "skill",   _skill_factory)
tool_registry.register("a2a",     "a2a",     _a2a_factory)
tool_registry.register("command", "command", _command_factory)
