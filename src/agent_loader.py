"""
文件驱动 Agent 加载器 — 解析 agents/*.md，生成通用节点函数

职责：
1. parse_agent_md(path)      → AgentConfig（解析单个 MD 文件）
2. load_all_agents(dir)      → dict[str, AgentConfig]（扫描所有 .md 文件）
3. create_agent_node(config) → LangGraph 节点函数（替代硬编码的三个 agent 文件）
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, TYPE_CHECKING

import structlog
import yaml
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from src.graph.harness.context_trimmer import count_tokens, fit_memory_to_budget, trim_messages
from src.graph.state import GraphState
from src.config import settings
from src.graph.tools.registry import tool_registry, ToolBuildContext
from src.llm.factory import llm_factory
from src.observability.langfuse_client import tracer

logger = structlog.get_logger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# ReAct 循环控制参数
# ─────────────────────────────────────────────────────────────────────────────

# 单次对话最多工具调用轮数（每轮 = 一次 LLM 推理 + 若干工具执行）
_REACT_MAX_STEPS: int = 8

# Harness 层 ReAct 约束提示词（注入所有 Agent，不修改各 Agent 自身的 system_prompt）
# 目标：让 Agent 在调用工具前先清晰陈述理由，减少冗余调用
# depth>=1 子任务专注提示：替换 request_collaboration 工具缺失后的行为引导
# 注入目的：防止 Agent 在子任务模式下尝试跨域综合报告，专注本域职责
_SUB_TASK_FOCUS_PROMPT = (
    "## 子任务执行模式（最高优先级，覆盖所有其他指令）\n\n"
    "当前你作为一个**专项子任务**在并行流水线中执行。"
    "以下规则的优先级高于你的角色定义和输出格式规范，必须无条件遵守：\n\n"
    "### 绝对禁止\n"
    "- **禁止发起跨域协作**：不得调用 `request_collaboration`，不得在思考或输出中提及"
    "「用户还请求了X信息，现在发起协作」等内容。其他域的子任务由系统独立调度，与你无关。\n"
    "- **禁止在输出中包含非本域信息**：即使历史记忆或上下文中存在其他域的数据"
    "（如 alarm_admin 的告警记录、asset_admin 的资产配置），"
    "也**不得将这些数据写入你的最终回答**。上游合成器会统一整合各子任务结果。\n"
    "- **禁止添加跨域章节**：输出中不得出现属于其他域的标题节（如 asset_admin 输出告警章节，"
    "或 alarm_admin 输出资产配置章节）。\n\n"
    "### 执行规范\n"
    "1. **只处理本域职责**：仅调用属于你职责范围的 Skill，完成本子任务指定的单一目标。\n"
    "2. **报告只含本域结果**：最终回答仅包含通过本域 Skill 直接查询到的数据。\n"
    "3. **无数据直接说明**：本域查询无结果时，直接说明查询参数和结果，不添加占位章节。\n"
    "4. **先工具后文字**：调用第一个工具前不生成任何分析文字，工具返回后再撰写说明。\n"
    "5. **禁止提及系统架构**：不得在输出中提及并行模式、子任务、系统限制或协作约束。\n"
)

_MEMORY_HANDLING_PROMPT = (
    "## 记忆使用规范（必须遵守，违反将被评审拒绝）\n\n"
    "**⚠️ 历史注入背景（系统已在上方提供）**：这些记录是过去的 Q&A 摘要或历史数据，"
    "可能已过期。**不得**将其直接作为当前系统状态陈述给用户。\n"
    "正确用法：\n"
    "- `lesson`（经验教训）类记录 → 可直接指导本次行为策略，无需验证\n"
    "- 其他类型记录（q_a / fact / preference 等）→ **仅供背景了解**；"
    "若需向用户陈述当前状态，必须先通过工具（`call_skill` / `search_memory`）查询实时数据后再作结论\n\n"
    "**调用 `search_memory` 工具后**，必须严格按工具返回结果陈述，不得推断或捏造：\n"
    "- 返回**非空**结果 → 可结合历史注入信息对比，标注「与历史记录一致」或「状态已变更」\n"
    "- 返回**空**结果 → 在回答开头注明「历史记忆中无相关查询记录，以下为实时查询结果」，"
    "禁止出现任何历史一致性声明\n\n"
    "**根本原则**：回答中引用的每一个当前事实，必须来自本次工具调用的实时返回，"
    "不得以历史注入背景作为当前数据依据。"
)

_REACT_HARNESS_PROMPT = (
    "## 工具调用规范（ReAct 推理约束，必须遵守）\n\n"
    "你采用 ReAct（推理-行动-观察）模式工作。**每次调用工具之前**，"
    "必须先在文字部分明确说明以下三点：\n"
    "1. **当前分析**：你对用户需求的理解以及当前存在的信息缺口\n"
    "2. **调用原因**：为什么必须使用此工具，而不能直接回答\n"
    "3. **预期收益**：调用后你期望获得什么信息，如何用于最终回答\n\n"
    "**减少冗余调用原则（每次行动前自查）：**\n"
    "- 若已有足够信息直接回答，**禁止**调用任何工具\n"
    "- 禁止对同一工具以相同参数重复调用\n"
    "- 每次调用前问自己：「不调用此工具，我能否回答？」若能，则不调用\n"
    "- 优先利用已知信息推断，工具调用是最后手段\n\n"
    "**上下文推断原则（避免不必要的澄清）：**\n"
    "- 用户使用代词（「他」「它」「该」「这个」）时，**优先从对话历史中推断指代对象**，不得直接追问\n"
    "- 用户回答选项（如「A」「B」「选第一个」）时，**结合上一轮你提出的选项列表推断含义**，直接执行对应操作\n"
    "- 只有在对话历史中完全找不到任何线索时，才可以追问；追问应简洁，不得列出冗长选项菜单\n\n"
    "**终止原则：**\n"
    "- 当你的回复不包含任何工具调用时，视为最终答案，流程自动终止\n"
    "- 获得足够信息后立即给出结论，不要继续调用工具"
)


def _build_task_report_prompt(display_name: str) -> str:
    """
    构建任务完成报告规范提示词（harness 层，面向用户的直接响应）。
    动态注入 display_name，统一交接口令格式。
    Agent MD 文件的 Section 4.2 只需声明域特有字段（如数据摘要、风险提示），
    通用结构（头部、固定字段、口令）由本函数提供。
    """
    return (
        "## 任务完成报告规范（每次必须遵守）\n\n"
        "每次回答结束时，**必须**在回答末尾追加任务完成报告。\n"
        "报告结构如下（通用字段 + 你的角色定义 Section 4.2 中指定的域特有字段）：\n\n"
        "```\n"
        "【任务完成报告】\n"
        "执行任务：<本次执行的具体操作类型>\n"
        "执行状态：<✅ 成功 / ❌ 失败 / ⚠️ 部分完成 / ⏳ 待用户确认后执行>\n"
        "（此处按 Section 4.2 的要求插入域特有字段，如数据摘要、风险提示、操作摘要等）\n"
        "后续建议：<推荐用户或 Supervisor 执行的下一步操作>\n"
        "协作需求：<无 / 需要协作的说明>\n"
        f"【我已完成{display_name}任务，请 Supervisor 根据以上报告决定后续步骤。】\n"
        "```\n\n"
        f"**最后一行 `【我已完成{display_name}任务，请 Supervisor 根据以上报告决定后续步骤。】`"
        " 是固定交接口令，每次输出必须原文附加，不得修改或省略。**"
    )


def _build_skill_constraint_prompt(allowed_skills: list[str]) -> str:
    """
    构建技能调用权限约束提示词（harness 层）。
    自动从 AgentConfig.allowed_skills 生成，替代各 Agent MD Section 五的通用头部声明。
    """
    if not allowed_skills:
        return ""
    skills_list = "、".join(f"`{s}`" for s in allowed_skills)
    return (
        "## 技能调用权限（必须遵守）\n\n"
        f"你被授权调用的 Skill：{skills_list}\n"
        "不得调用列表之外的任何 Skill，否则调用请求将被系统拒绝。"
    )


# agents/ 目录默认路径（相对于项目根目录）
_DEFAULT_AGENTS_DIR = Path(__file__).parent.parent / "agents"
# system_agents/ 目录（系统内置 Agent，is_system=True）
_SYSTEM_AGENTS_DIR = Path(__file__).parent.parent / "system_agents"


# ─────────────────────────────────────────────────────────────────────────────
# 自我意识 — 能力置信度估算（轻量关键词匹配，不增加 LLM 调用）
# ─────────────────────────────────────────────────────────────────────────────

def _estimate_confidence(user_input: str, config: "AgentConfig") -> float:
    """
    基于关键词匹配估算 Agent 处理该请求的置信度（0.0-1.0）。
    无关键词约束时默认 1.0（全能力范围）。
    """
    keywords = config.effective_keywords()
    if not keywords:
        return 1.0
    text = user_input.lower()
    matched = sum(1 for kw in keywords if kw.lower() in text)
    # 匹配到 30% 关键词即视为高置信度
    return min(1.0, matched / max(1, len(keywords) * 0.3))


# ─────────────────────────────────────────────────────────────────────────────
# AgentConfig — 从 MD 文件解析的声明式配置
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class AgentConfig:
    name: str
    display_name: str
    route_key: str
    system_prompt: str
    description: str = ""          # 一句话职责描述，用于 Supervisor 动态路由判断
    keywords: list[str] = field(default_factory=list)  # 快速匹配关键词（rule_router 使用）
    temperature: float = 0.1
    max_memory_context: int = 5
    allowed_roles: list[str] = field(default_factory=lambda: ["admin", "operator"])  # 默认允许 admin 和 operator
    allowed_skills: list[str] = field(default_factory=list)
    collaboration_partners: list[str] = field(default_factory=list)
    timeout: int = 0              # 子 Agent 调用超时（秒）；0 = 使用全局 a2a_sub_timeout
    speculative: bool = False     # True = 启用投机执行（慢任务对冲副本）
    cacheable: bool = True        # False = 禁止缓存结果（写操作类 Agent 应设为 False）
    capabilities: dict = field(default_factory=dict)  # 能力开关（memory_injection/experience_memory/structured_output/max_react_steps）
    is_system: bool = False        # True = 系统内置 Agent（system_agents/），不出现在 Supervisor 路由候选
    static_memory_path: "Path | None" = None  # Memory.md 路径（is_system=True 时自动检测）

    def effective_keywords(self) -> list[str]:
        """
        返回实际用于快速路由匹配的关键词列表：
        - 优先使用 YAML 中显式声明的 keywords
        - 若未声明，从 description 中解析"适用于 X/Y/Z 相关请求"模式作为兜底
        """
        if self.keywords:
            return self.keywords
        return _extract_keywords_from_description(self.description)


def _extract_keywords_from_description(description: str) -> list[str]:
    """
    从 description 字段自动提取关键词（兜底方案）。
    解析"适用于 A/B/C 相关请求"模式，按 / 分割。
    """
    if not description:
        return []
    match = re.search(r"适用于\s*([^\n，。！？]+?)(?:\s*相关请求)?$", description)
    if match:
        raw = match.group(1)
        kws = [kw.strip() for kw in re.split(r"[/／、，,\s]+", raw) if kw.strip()]
        return kws
    return []


# ─────────────────────────────────────────────────────────────────────────────
# parse_agent_md — 解析单个 Agent MD 文件
# ─────────────────────────────────────────────────────────────────────────────

def parse_agent_md(path: Path) -> AgentConfig:
    """
    解析 agents/*.md 文件，提取 YAML front matter 和 Markdown 正文。

    格式：
    ---
    name: alarm_admin
    display_name: 告警管理员
    route_key: alarm
    temperature: 0.1
    ...
    ---

    正文（即 system_prompt）
    """
    content = path.read_text(encoding="utf-8")

    # 提取 YAML front matter（--- ... ---）
    fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)", content, re.DOTALL)
    if not fm_match:
        raise ValueError(f"文件 {path} 缺少 YAML front matter（--- 块）")

    yaml_str = fm_match.group(1)
    body = fm_match.group(2).strip()

    try:
        meta = yaml.safe_load(yaml_str)
    except yaml.YAMLError as e:
        raise ValueError(f"文件 {path} YAML 解析失败: {e}") from e

    if not isinstance(meta, dict):
        raise ValueError(f"文件 {path} 的 front matter 必须是 YAML 映射（dict）")

    name = str(meta.get("name") or path.stem)
    display_name = str(meta.get("display_name") or name)
    route_key = str(meta.get("route_key") or name)

    # 安全解析数值字段：类型转换失败时使用默认值，并做范围夹值，防止非法 YAML 导致图编译崩溃
    try:
        temperature = max(0.0, min(2.0, float(meta.get("temperature", 0.1))))
    except (TypeError, ValueError):
        logger.warning("agent_loader.invalid_temperature", file=str(path), fallback=0.1)
        temperature = 0.1

    try:
        max_memory_context = max(1, int(meta.get("max_memory_context", 5)))
    except (TypeError, ValueError):
        logger.warning("agent_loader.invalid_max_memory_context", file=str(path), fallback=5)
        max_memory_context = 5

    try:
        timeout = max(0, int(meta.get("timeout", 0)))
    except (TypeError, ValueError):
        logger.warning("agent_loader.invalid_timeout", file=str(path), fallback=0)
        timeout = 0

    capabilities = dict(meta.get("capabilities") or {})
    is_system = bool(meta.get("is_system", False))

    # 检测同目录下是否存在 Memory.md（系统 Agent 专属静态记忆文件）
    static_memory_path: Path | None = None
    if is_system:
        candidate = path.parent / "Memory.md"
        if candidate.exists():
            static_memory_path = candidate

    return AgentConfig(
        name=name,
        display_name=display_name,
        route_key=route_key,
        system_prompt=body,
        description=str(meta.get("description") or ""),
        keywords=list(meta.get("keywords") or []),
        temperature=temperature,
        max_memory_context=max_memory_context,
        allowed_roles=list(meta.get("allowed_roles") or []),
        allowed_skills=list(meta.get("allowed_skills") or []),
        collaboration_partners=list(meta.get("collaboration_partners") or []),
        timeout=timeout,
        speculative=bool(meta.get("speculative", False)),
        cacheable=bool(meta.get("cacheable", True)),
        capabilities=capabilities,
        is_system=is_system,
        static_memory_path=static_memory_path,
    )


# ─────────────────────────────────────────────────────────────────────────────
# load_all_agents — 扫描目录，加载所有 .md 文件
# ─────────────────────────────────────────────────────────────────────────────

def load_all_agents(
    agents_dir: Path | None = None,
) -> dict[str, AgentConfig]:
    """
    扫描 agents_dir 中所有 .md 文件，解析为 AgentConfig。
    返回 dict：key 为 agent name，value 为 AgentConfig。
    文件存在即自动启用（文件驱动原则）。
    """
    if agents_dir is None:
        agents_dir = _DEFAULT_AGENTS_DIR

    if not agents_dir.exists():
        logger.warning("agent_loader.dir_not_found", path=str(agents_dir))
        return {}

    configs: dict[str, AgentConfig] = {}
    for md_file in sorted(agents_dir.glob("*.md")):
        try:
            config = parse_agent_md(md_file)
            if config.name in configs:
                logger.warning(
                    "agent_loader.duplicate_name",
                    name=config.name,
                    existing_file=configs[config.name].route_key,
                    new_file=md_file.name,
                    hint="同名 Agent 后加载的文件会覆盖先前的定义",
                )
            configs[config.name] = config
            logger.info(
                "agent_loader.loaded",
                name=config.name,
                route_key=config.route_key,
                file=md_file.name,
            )
        except Exception as e:
            logger.error("agent_loader.parse_error", file=md_file.name, error=str(e))

    # 同时扫描 system_agents/ 目录（is_system=True 的系统内置 Agent）
    sys_dir = _SYSTEM_AGENTS_DIR
    if sys_dir.exists():
        for md_file in sorted(sys_dir.glob("*.md")):
            # 跳过 Memory.md（记忆文件，非 Agent 配置）
            if md_file.stem.lower() == "memory":
                continue
            try:
                config = parse_agent_md(md_file)
                if config.name in configs:
                    logger.warning(
                        "agent_loader.system_agent_name_conflict",
                        name=config.name,
                        hint="system_agents 中的 Agent 名称与 agents/ 冲突，跳过",
                    )
                    continue
                configs[config.name] = config
                logger.info(
                    "agent_loader.system_agent_loaded",
                    name=config.name,
                    is_system=config.is_system,
                    file=md_file.name,
                )
            except Exception as e:
                logger.error(
                    "agent_loader.system_agent_parse_error",
                    file=md_file.name,
                    error=str(e),
                )

    logger.info("agent_loader.summary", count=len(configs), names=list(configs.keys()))
    return configs


# ─────────────────────────────────────────────────────────────────────────────
# create_agent_node() 内部阶段提取 — 模块级 helper 函数
# 每个函数对应 agent_node() 中的一个离散阶段，便于独立测试和能力门控
# ─────────────────────────────────────────────────────────────────────────────

async def _pre_soft_cancel(
    state: GraphState, node_name: str, thread_id: str
) -> "GraphState | None":
    """Phase -1: 软取消检查。返回 cancel state 或 None（继续执行）"""
    from src.graph.harness.cancel_manager import is_cancel_requested
    if thread_id and await is_cancel_requested(thread_id):
        logger.info(f"{node_name}.soft_cancelled", thread_id=thread_id)
        return {
            **state,
            "cancelled": True,
            "current_agent": node_name,
            "final_response": "执行已被用户取消，请重新发送消息继续对话。",
        }
    return None


def _pre_capability_check(
    state: GraphState, config: AgentConfig
) -> tuple[float, str]:
    """Phase 0: 能力置信度估算。返回 (confidence, hint)"""
    a2a_depth = state.get("a2a_depth", 0)
    retry_count = state.get("retry_count", 0)
    if a2a_depth != 0 or retry_count != 0:
        return 1.0, ""
    user_input = state.get("user_input", "")
    confidence = _estimate_confidence(user_input, config)
    hint = ""
    if confidence < 0.3 and config.collaboration_partners:
        hint = (
            f"注意：当前请求可能超出你的专业范围（置信度 {confidence:.0%}）。"
            f"若无法有效处理，请主动通过 request_collaboration 请求协作："
            f"{', '.join(config.collaboration_partners)}"
        )
        logger.info(
            "agent.low_confidence",
            agent=config.name,
            confidence=confidence,
            partners=config.collaboration_partners,
        )
    return confidence, hint


async def _pre_sub_memory(
    state: GraphState,
    config: AgentConfig,
    memory_context: list,
    user_id: str,
    user_input: str,
    memory_injection: bool,
) -> list:
    """Phase P3: 并行子执行时重新检索专项记忆。返回 memory_context（可能被替换）"""
    if not memory_injection:
        return []
    if not (state.get("parallel_task_id") and user_id and user_input):
        return memory_context
    try:
        from src.memory.pgvector_store import PGVectorMemoryStore
        from src.db.session import AsyncSessionLocal
        async with AsyncSessionLocal() as _db:
            _store = PGVectorMemoryStore()
            result = await _store.search(
                db=_db,
                user_id=user_id,
                query=user_input,
                top_k=config.max_memory_context,
            )
        logger.debug(f"{config.name}.sub_memory_retrieved", count=len(result))
        return result
    except Exception as _e:
        logger.warning(f"{config.name}.sub_memory_failed", error=str(_e))
        return memory_context


def _pre_context_trim(
    state_messages: list, context_window: int
) -> tuple[list, list]:
    """Phase 1: 裁剪历史消息。返回 (trimmed_history, non_sys_history)"""
    trimmed = trim_messages(state_messages, context_window)
    non_sys = [m for m in trimmed if not isinstance(m, SystemMessage)]
    return trimmed, non_sys


def _pre_build_tools(
    state: GraphState,
    config: AgentConfig,
    user_id: str,
    trace_id: str,
    thread_id: str,
    a2a_depth: int,
) -> list:
    """Phase 2: 从统一工具注册表按 AgentConfig.capabilities 构建工具列表。"""
    caps: dict = config.capabilities or {}
    tool_caps: dict = (caps.get("tools") or {}) if isinstance(caps, dict) else {}

    # MCP 服务器白名单：capabilities.tools.mcp_servers
    # None=全部允许; []=禁止MCP; ["name"]=白名单
    mcp_servers_cap = tool_caps.get("mcp_servers") if isinstance(tool_caps, dict) else None

    ctx = ToolBuildContext(
        user_id=user_id,
        trace_id=trace_id,
        thread_id=thread_id,
        agent_name=config.name,
        a2a_depth=a2a_depth,
        allowed_skills=config.allowed_skills if config.allowed_skills else None,
        allowed_mcp_servers=mcp_servers_cap,
        user_role=state.get("user_role", ""),
    )
    tools = tool_registry.get_for_agent(config, ctx)

    # 系统 Agent（is_system=True）额外注入专属的静态记忆写入工具
    if config.is_system:
        from src.graph.tools.master_memory_tool import create_master_memory_tool
        tools = list(tools) + [create_master_memory_tool()]

    return tools


def _pre_assemble_messages(
    config: AgentConfig,
    non_sys_history: list,
    memory_context: list,
    user_input: str,
    capability_hint: str,
    reviewer_feedback: str,
    reviewer_hints: list,
    retry_count: int,
    a2a_depth: int,
    context_window: int,
    structured_output: bool,
    memory_injection: bool,
    static_memory_text: str = "",        # system_agents/Memory.md 全文（is_system=True 时注入）
    archived_memory_snippets: list = (), # pgvector 归档记忆片段列表（is_system=True 时注入）
) -> list:
    """Phase 3+4: 计算记忆预算 + 组装最终消息列表"""
    # 记忆预算计算
    fitted_memory: list = []
    if memory_injection and memory_context:
        _base: list = [
            SystemMessage(content=config.system_prompt),
            SystemMessage(content=_REACT_HARNESS_PROMPT),
        ]
        if reviewer_feedback and retry_count > 0:
            _base.append(SystemMessage(
                content=f"上次回答质量不足，评审反馈：{reviewer_feedback}\n请改进你的回答。"
            ))
        _base.extend(non_sys_history)
        _base.append(HumanMessage(content=user_input))
        base_tokens = count_tokens(_base)
        memory_budget = max(0, int(context_window * 0.8) - base_tokens)
        fitted_memory = fit_memory_to_budget(memory_context, memory_budget, config.max_memory_context)

    # 组装消息列表
    messages: list = [SystemMessage(content=config.system_prompt)]
    if capability_hint:
        messages.append(SystemMessage(content=capability_hint))
    messages.append(SystemMessage(content=_REACT_HARNESS_PROMPT))
    messages.append(SystemMessage(content=_MEMORY_HANDLING_PROMPT))
    if a2a_depth == 0:
        messages.append(SystemMessage(content=_build_task_report_prompt(config.display_name)))
    skill_constraint = _build_skill_constraint_prompt(config.allowed_skills)
    if skill_constraint:
        messages.append(SystemMessage(content=skill_constraint))
    if a2a_depth >= 1:
        messages.append(SystemMessage(content=_SUB_TASK_FOCUS_PROMPT))

    # 系统 Agent 专属：注入 Memory.md 静态核心记忆（始终全量）
    if static_memory_text:
        messages.append(SystemMessage(
            content=f"【核心记忆（可直接信任，管理员手动维护或系统自动记录）】\n\n{static_memory_text}"
        ))

    # 系统 Agent 专属：注入 pgvector 归档记忆语义检索结果
    if archived_memory_snippets:
        snippets_text = "\n\n".join(
            f"--- 归档片段 {i + 1} ---\n{s.get('content', '')}"
            for i, s in enumerate(archived_memory_snippets)
        )
        messages.append(SystemMessage(
            content=f"【历史归档记忆（语义相关片段，供参考）】\n\n{snippets_text}"
        ))

    if fitted_memory:
        lessons = [m for m in fitted_memory if m.get("memory_type") == "lesson"]
        others = [m for m in fitted_memory if m.get("memory_type") != "lesson"]
        parts: list[str] = []
        if lessons:
            lessons_text = "\n".join(
                f"  - {m.get('content', '')}" for m in lessons
            )
            parts.append(f"【经验教训（可直接应用于本次行为策略）】\n{lessons_text}")
        if others:
            others_text = "\n".join(
                f"  - [{m.get('memory_type')}] {m.get('content', '')}" for m in others
            )
            parts.append(
                f"【历史背景参考（⚠️ 数据可能已过期）】\n"
                f"以下内容仅供背景了解，不代表当前系统实际状态。\n"
                f"在向用户陈述任何当前状态前，必须先通过工具查询实时数据加以验证；"
                f"未经工具验证的历史记录不得作为当前事实引用。\n"
                f"{others_text}"
            )
        messages.append(SystemMessage(content="\n\n".join(parts)))
    if retry_count > 0:
        if reviewer_hints:
            hints_text = "\n".join(f"• {h}" for h in reviewer_hints)
            messages.append(SystemMessage(
                content=f"上次回答未达标，请针对以下具体问题改进：\n{hints_text}"
            ))
        elif reviewer_feedback:
            messages.append(SystemMessage(
                content=f"上次回答质量不足，评审反馈：{reviewer_feedback}\n请改进你的回答。"
            ))
    if structured_output:
        messages.append(SystemMessage(content="请以 JSON 格式输出最终结果，确保格式合法可解析。"))
    messages.extend(non_sys_history)
    messages.append(HumanMessage(content=user_input))
    return messages


async def _handle_inline_a2a(
    tc_args: dict,
    state: GraphState,
    config: AgentConfig,
    a2a_depth: int,
    node_name: str,
) -> tuple[str, int, int]:
    """
    处理 request_collaboration 工具调用，内联执行子 Agent。
    返回 (observation_str, extra_input_tokens, extra_output_tokens)。
    """
    _target = str(tc_args.get("target_agent", ""))
    _collab_query = str(tc_args.get("query", ""))
    _collab_ctx = tc_args.get("context", {})

    if a2a_depth >= 1:
        return (
            "[协作不可用] 请直接基于已有信息完成本任务，"
            "如无相关数据则说明当前范围内没有匹配结果即可，"
            "请勿在最终答案中提及此系统限制。",
            0, 0,
        )
    if a2a_depth >= settings.a2a_max_depth:
        return (
            f"[协作被拒绝] A2A 调用深度已达上限"
            f"（{settings.a2a_max_depth}），无法发起更深层协作",
            0, 0,
        )

    from src.graph.builder import get_active_configs
    _all_agents = get_active_configs()
    _target_cfg = _all_agents.get(_target)

    if config.collaboration_partners and _target not in config.collaboration_partners:
        return (
            f"[协作被拒绝] {_target} 未在 {node_name} 的 collaboration_partners 中声明",
            0, 0,
        )
    if (
        _target_cfg
        and _target_cfg.allowed_roles
        and state.get("user_role", "") not in _target_cfg.allowed_roles
    ):
        return f"[协作被拒绝] 当前账户无权访问 {_target}", 0, 0
    if _target_cfg is None:
        return f"[协作被拒绝] 未知目标 Agent：{_target}", 0, 0

    _sub_state: GraphState = {
        **state,
        "user_input": (
            _collab_query if not _collab_ctx
            else f"{_collab_query}\n[附加上下文] {_collab_ctx}"
        ),
        "a2a_depth": a2a_depth + 1,
        "a2a_requests": [],
        "cost_usd": 0.0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "retry_count": 0,
        "reviewer_feedback": "",
        "reviewer_hints": [],
        "parallel_task_id": "",
        "memory_race_branch_id": "",
        "memory_race_enabled": False,
    }
    _sub_timeout = float(getattr(_target_cfg, "timeout", 0) or settings.a2a_sub_timeout)
    _sub_fn = create_agent_node(_target_cfg)
    try:
        _sub_result = await asyncio.wait_for(_sub_fn(_sub_state), timeout=_sub_timeout)
        _obs = _sub_result.get("final_response", "（子 Agent 无响应）")
        logger.info(
            f"{node_name}.inline_collab_done",
            target=_target,
            response_len=len(_obs),
            depth=a2a_depth + 1,
        )
        return (
            _obs,
            _sub_result.get("total_input_tokens", 0),
            _sub_result.get("total_output_tokens", 0),
        )
    except asyncio.TimeoutError:
        return f"[协作超时] {_target} 未在 {_sub_timeout:.0f}s 内响应", 0, 0
    except Exception as _ce:
        return f"[协作异常] {_target}: {_ce}", 0, 0


def _build_return_state(
    state: GraphState,
    node_name: str,
    agent_confidence: float,
    final_content: str,
    cost: float,
    input_tokens: int,
    output_tokens: int,
    review_tool_msgs: list,
    a2a_requests: list,
    experience_memory: bool = True,
    model_tier_used: str = "",
) -> GraphState:
    """三路返回逻辑：Memory Race 竞速分支 / Send 并行子执行 / 正常路径"""
    new_cost = state.get("cost_usd", 0.0) + cost
    task_id = state.get("parallel_task_id", "")
    race_branch_id = state.get("memory_race_branch_id", "")
    # experience_memory=False 时门控 Memory Race 路径（不写入竞速结果）
    race_enabled = state.get("memory_race_enabled", False) and experience_memory

    if race_enabled and race_branch_id:
        updated: GraphState = {
            **state,
            "current_agent": node_name,
            "agent_confidence": agent_confidence,
            "model_tier_used": model_tier_used,
            "cost_usd": new_cost,
            "total_input_tokens": state.get("total_input_tokens", 0) + input_tokens,
            "total_output_tokens": state.get("total_output_tokens", 0) + output_tokens,
            "memory_race_results": [{
                "branch_id": race_branch_id,
                "final_response": final_content,
                "q_score": 0.0,
                "status": "ok",
                "injected_memory_context": state.get("injected_memory_context", []),
                "cost_usd": cost,
                "agent": node_name,
            }],
        }
        updated.pop("messages", None)
    elif task_id:
        updated = {
            **state,
            "current_agent": node_name,
            "agent_confidence": agent_confidence,
            "model_tier_used": model_tier_used,
            "final_response": final_content,
            "cost_usd": new_cost,
            "total_input_tokens": state.get("total_input_tokens", 0) + input_tokens,
            "total_output_tokens": state.get("total_output_tokens", 0) + output_tokens,
            "parallel_results": [{
                "task_id": task_id,
                "target": node_name,
                "response": final_content,
                "success": True,
                "cost_usd": cost,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "confidence": agent_confidence,
            }],
        }
        updated.pop("messages", None)
    else:
        updated = {
            **state,
            "current_agent": node_name,
            "agent_confidence": agent_confidence,
            "model_tier_used": model_tier_used,
            "final_response": final_content,
            "messages": (
                state.get("messages", [])
                + [AIMessage(content=final_content or "[处理中，等待协作结果...]")]
            ),
            "reviewer_tool_context": [str(m.content) for m in review_tool_msgs],
            "cost_usd": new_cost,
            "total_input_tokens": state.get("total_input_tokens", 0) + input_tokens,
            "total_output_tokens": state.get("total_output_tokens", 0) + output_tokens,
        }
    if a2a_requests:
        updated["a2a_requests"] = a2a_requests
    return updated


def _build_error_state(
    state: GraphState,
    config: AgentConfig,
    node_name: str,
    e: Exception,
) -> GraphState:
    """三路错误状态：Memory Race 分支 / Send 并行子执行 / 正常路径"""
    task_id = state.get("parallel_task_id", "")
    race_branch_id = state.get("memory_race_branch_id", "")
    race_enabled = state.get("memory_race_enabled", False)
    error_state: GraphState = {
        **state,
        "current_agent": node_name,
        "error": str(e),
        "final_response": f"{config.display_name}处理失败，请稍后重试",
    }
    if race_enabled and race_branch_id:
        error_state["memory_race_results"] = [{
            "branch_id": race_branch_id,
            "final_response": "",
            "q_score": 0.0,
            "status": "failed",
            "injected_memory_context": [],
            "error": str(e)[:200],
            "agent": node_name,
        }]
        error_state.pop("messages", None)
    elif task_id:
        error_state["parallel_results"] = [{
            "task_id": task_id,
            "target": node_name,
            "response": f"{config.display_name}处理失败: {e}",
            "success": False,
            "error": str(e),
            "cost_usd": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "confidence": 0.0,
        }]
        error_state.pop("messages", None)
    return error_state


# ─────────────────────────────────────────────────────────────────────────────
# Agent 模型档位解析 — 根据 capabilities.model_tier + 运行时上下文选模型
# ─────────────────────────────────────────────────────────────────────────────

def _provider_tier_name(provider) -> str:
    """提取档位名称（用于健康管理 Redis key）。"""
    cfg = getattr(provider, "_cfg", None)
    if cfg and hasattr(cfg, "name"):
        return cfg.name
    return ""


def _extract_response_text(content) -> str:
    """
    安全提取 LLM 响应文本内容。

    Extended Thinking 启用时，Claude API 会在 content 中同时返回
    thinking 块和 text 块（list[dict]）。此函数仅提取 text 块内容，
    忽略 thinking 块（thinking 块不应作为最终回答输出给用户）。

    普通响应（content 为 str）直接返回，不影响现有行为。
    """
    if isinstance(content, list):
        parts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        return "".join(parts)
    return str(content) if content else ""


async def _resolve_agent_provider(
    tier_cfg,          # capabilities.model_tier 的值：str | int | "auto"
    user_input: str,
    a2a_depth: int,
    retry_count: int,
    complexity_override: float | None = None,  # Supervisor LLM 已打分时直接复用，跳过规则评分
) -> tuple:
    """
    解析 Agent 节点应使用哪个 LLM Provider，同时返回档位名称。

    规则（优先级从高到低）：
      1. a2a_depth > 0（子任务执行）→ 强制使用最强档（primary），跳过健康检查
      2. tier_cfg != "auto"         → 静态指定，直接按 name/index 取，跳过健康检查
      3. auto + retry_count > 0     → 在复杂度估算基础上升 retry_count 档 + 健康检查
      4. auto                       → 纯复杂度估算 + 健康检查

    健康检查（仅 auto 模式）：跳过已降级档位，向上找第一个健康档；
    全部降级时 fail-open 使用最高档。

    返回：(provider, tier_name_str, tier_idx, complexity_score)
      - tier_idx        : 当前档位索引，供逐步模型选择计算相对偏移
      - complexity_score: 初始复杂度分值（非 auto 模式返回 0.5 作为中性值）
    """
    from src.llm.factory import llm_factory
    from src.llm.complexity import estimate_complexity

    # 子任务：强制最强档，不受健康状态影响
    if a2a_depth > 0:
        p = llm_factory.get_primary()
        return p, _provider_tier_name(p), llm_factory.model_count - 1, 0.9

    # 静态指定：直接取，不受健康状态影响
    if tier_cfg != "auto":
        p = llm_factory.get(tier_cfg)
        _static_idx = next(
            (i for i, prov in enumerate(llm_factory._providers) if prov is p), 0
        )
        return p, _provider_tier_name(p), _static_idx, 0.5

    # auto 模式：复杂度估算 + 升档 + 健康检查
    # complexity_override >= 0 时说明 Supervisor LLM 已打过分，直接复用；否则规则打分兜底
    if complexity_override is not None and complexity_override >= 0.0:
        score = complexity_override
        logger.debug("llm.complexity_from_supervisor", score=round(score, 3))
    else:
        score = estimate_complexity(user_input)
    base_idx, _ = llm_factory.get_by_complexity(score)

    if retry_count > 0 and llm_factory._cfg.escalate_on_retry:
        target_idx = min(base_idx + retry_count, llm_factory.model_count - 1)
    else:
        target_idx = base_idx

    # 跳过降级档位，向上找第一个健康档
    from src.llm.tier_health import tier_health_manager
    healthy_idx = await tier_health_manager.find_healthy_idx(
        target_idx, llm_factory._providers
    )
    p = llm_factory.get(healthy_idx)
    return p, _provider_tier_name(p), healthy_idx, score


# ─────────────────────────────────────────────────────────────────────────────
# create_agent_node — 生成通用 LangGraph 节点函数
# ─────────────────────────────────────────────────────────────────────────────

def create_agent_node(config: AgentConfig) -> Callable:
    """
    根据 AgentConfig 创建 LangGraph 节点函数（async def）。
    agent_node() 是 ~100 行的编排器，各阶段逻辑已提取为模块级 helper 函数。
    差异仅通过 config 注入（system_prompt、temperature、capabilities 等）。
    """
    node_name = config.name

    async def agent_node(state: GraphState) -> GraphState:
        import time as _time
        _node_start_ts = _time.monotonic()

        # ── 提取 state 字段 ───────────────────────────────────────────────
        user_input = state.get("user_input", "")
        user_id = state.get("user_id", "")
        trace_id = state.get("trace_id", "")
        thread_id = state.get("thread_id", "")
        a2a_depth = state.get("a2a_depth", 0)
        # Memory Race 注入优先：memory_strategy_selector 预查好后通过 Send 注入
        if state.get("injected_memory_context") is not None:
            memory_context = state["injected_memory_context"]
        else:
            memory_context = state.get("memory_context", [])
        retry_count = state.get("retry_count", 0)
        reviewer_feedback = state.get("reviewer_feedback", "")
        reviewer_hints: list[str] = state.get("reviewer_hints", [])

        from src.graph.harness.agent_monitor import fire_report_start
        fire_report_start(thread_id, node_name)

        # ── PRE-HOOKS ────────────────────────────────────────────────────
        cancel_state = await _pre_soft_cancel(state, node_name, thread_id)
        if cancel_state:
            return cancel_state

        agent_confidence, capability_hint = _pre_capability_check(state, config)

        # capabilities 开关（全部有默认值，向后兼容）
        _cap = config.capabilities
        _memory_injection  = bool(_cap.get("memory_injection",  True))
        _experience_memory = bool(_cap.get("experience_memory", True))
        _structured_output = bool(_cap.get("structured_output", False))
        _max_react_steps   = max(1, int(_cap.get("max_react_steps", _REACT_MAX_STEPS)))
        _model_tier        = _cap.get("model_tier", "auto")  # "auto" | name | index

        with tracer.span(name=node_name, trace_id=trace_id, input=user_input) as span:
            # 动态解析模型档位：auto 模式按复杂度估算，静态模式直接取指定档位
            # task_complexity >= 0 时表示 Supervisor LLM 已打分，直接复用（避免重复规则评分）
            _sup_complexity = state.get("task_complexity", -1.0)
            provider, _model_tier_used, _tier_idx, _complexity_score = await _resolve_agent_provider(
                _model_tier, user_input, a2a_depth, retry_count,
                complexity_override=_sup_complexity if _model_tier == "auto" else None,
            )
            context_window = provider.context_window

            memory_context = await _pre_sub_memory(
                state, config, memory_context, user_id, user_input, _memory_injection
            )
            _, non_sys_history = _pre_context_trim(state.get("messages", []), context_window)
            tools = _pre_build_tools(state, config, user_id, trace_id, thread_id, a2a_depth)
            # Extended Thinking 预算：根据初始复杂度向 provider 查询
            _thinking_budget = provider.thinking_budget_for_score(_complexity_score)
            if _thinking_budget > 0:
                logger.debug(
                    f"{node_name}.extended_thinking_enabled",
                    thinking_budget=_thinking_budget,
                    complexity=round(_complexity_score, 3),
                )
            model_with_tools = llm_factory.get_observable_model(
                agent_name=node_name,
                provider=provider,
                temperature=config.temperature,
                thinking_budget=_thinking_budget,
            ).bind_tools(tools)

            # 系统 Agent：读取静态 Memory.md + 检索归档记忆
            _static_memory_text = ""
            _archived_snippets: list = []
            if config.is_system:
                if config.static_memory_path and config.static_memory_path.exists():
                    try:
                        _static_memory_text = config.static_memory_path.read_text(encoding="utf-8")
                    except OSError as _fe:
                        logger.warning(f"{node_name}.static_memory_read_failed", error=str(_fe))
                if user_input:
                    try:
                        from src.memory.master_memory_manager import search_archived
                        _archived_snippets = await search_archived(user_input, top_k=3)
                    except Exception as _ae:
                        logger.warning(f"{node_name}.archived_memory_failed", error=str(_ae))

            messages = _pre_assemble_messages(
                config=config,
                non_sys_history=non_sys_history,
                memory_context=memory_context,
                user_input=user_input,
                capability_hint=capability_hint,
                reviewer_feedback=reviewer_feedback,
                reviewer_hints=reviewer_hints,
                retry_count=retry_count,
                a2a_depth=a2a_depth,
                context_window=context_window,
                structured_output=_structured_output,
                memory_injection=_memory_injection,
                static_memory_text=_static_memory_text,
                archived_memory_snippets=_archived_snippets,
            )

            try:
                # ── ReAct 推理-行动-观察 循环 ─────────────────────────────
                tool_map = {t.name: t for t in tools}
                a2a_requests: list[dict] = []
                react_steps: list[dict] = []
                review_tool_msgs: list[ToolMessage] = []
                final_content = ""
                input_tokens = 0
                output_tokens = 0
                _llm_config = {"tags": [f"current_agent:{node_name}"]}

                for _step in range(_max_react_steps):
                    _resp = await model_with_tools.ainvoke(messages, config=_llm_config)
                    # Extended Thinking 启用时 content 可能是 [thinking_block, text_block] 列表
                    _thinking = _extract_response_text(_resp.content)
                    input_tokens += provider.count_tokens(messages)
                    output_tokens += provider.count_tokens([_resp])

                    if not getattr(_resp, "tool_calls", None):
                        final_content = _thinking
                        logger.info(f"{node_name}.react_done", steps=_step + 1, thread_id=thread_id)
                        break

                    messages.append(_resp)
                    _tool_msgs: list[ToolMessage] = []

                    # ── 并行工具执行策略 ────────────────────────────────────────
                    # 同一 LLM 步骤中的多个 request_collaboration 调用通常独立（不同域/Agent），
                    # 使用 asyncio.gather 并发执行，其他工具类型保持串行（可能有副作用或隐式依赖）。
                    _a2a_call_pairs: list[tuple[int, dict]] = [
                        (i, tc) for i, tc in enumerate(_resp.tool_calls)
                        if tc.get("name", "") == "request_collaboration"
                    ]
                    _use_parallel_a2a = len(_a2a_call_pairs) >= 2

                    # 日志先行：记录本轮所有工具调用意图（不阻塞执行）
                    for tc in _resp.tool_calls:
                        logger.info(
                            f"{node_name}.react_step",
                            step=_step + 1, tool=tc.get("name", ""),
                            args_preview=str(tc.get("args", {}))[:150],
                            thinking=_thinking[:300],
                            thread_id=thread_id,
                        )
                    if _use_parallel_a2a:
                        logger.info(
                            f"{node_name}.parallel_a2a",
                            count=len(_a2a_call_pairs),
                            targets=[tc.get("args", {}).get("target_agent", "")
                                     for _, tc in _a2a_call_pairs],
                        )

                    # 并发执行所有 request_collaboration（gather 保序，结果用 idx 索引）
                    _a2a_obs_map: dict[int, tuple[str, int, int]] = {}
                    if _a2a_call_pairs:
                        if _use_parallel_a2a:
                            async def _exec_one_a2a(_idx: int, _tc: dict):
                                _obs_r, _din_r, _dout_r = await _handle_inline_a2a(
                                    tc_args=_tc.get("args", {}), state=state, config=config,
                                    a2a_depth=a2a_depth, node_name=node_name,
                                )
                                return _idx, _obs_r, _din_r, _dout_r

                            _gathered = await asyncio.gather(
                                *[_exec_one_a2a(i, tc) for i, tc in _a2a_call_pairs],
                                return_exceptions=True,
                            )
                            for _gr in _gathered:
                                if isinstance(_gr, BaseException):
                                    logger.warning(
                                        f"{node_name}.parallel_a2a_error", error=str(_gr)
                                    )
                                else:
                                    _gr_idx, _obs_r, _din, _dout = _gr
                                    _a2a_obs_map[_gr_idx] = (_obs_r, _din, _dout)
                                    input_tokens += _din
                                    output_tokens += _dout
                        else:
                            # 单个 A2A：保持原有串行逻辑
                            _s_idx, _s_tc = _a2a_call_pairs[0]
                            _obs_r, _din, _dout = await _handle_inline_a2a(
                                tc_args=_s_tc.get("args", {}), state=state, config=config,
                                a2a_depth=a2a_depth, node_name=node_name,
                            )
                            _a2a_obs_map[_s_idx] = (_obs_r, _din, _dout)
                            input_tokens += _din
                            output_tokens += _dout

                    # 按原始顺序组装 ToolMessage（非 A2A 工具串行执行）
                    _a2a_idx_set = {i for i, _ in _a2a_call_pairs}
                    for _tc_idx, tc in enumerate(_resp.tool_calls):
                        tc_name = tc.get("name", "")
                        tc_args = tc.get("args", {})
                        # 使用 index 后缀保证 fallback id 全局唯一
                        tc_id = tc.get("id") or f"call_{_step}_{_tc_idx}_{tc_name}"

                        if _tc_idx in _a2a_idx_set:
                            # A2A 结果已预计算
                            if _tc_idx in _a2a_obs_map:
                                _obs, _, _ = _a2a_obs_map[_tc_idx]
                            else:
                                _obs = "[工具执行异常] request_collaboration: 并行执行失败，请重试"
                        else:
                            # 非 A2A 工具串行执行
                            _fn = tool_map.get(tc_name)
                            if _fn is None:
                                _obs = f"[错误] 工具 '{tc_name}' 不存在，请检查名称"
                            else:
                                try:
                                    _obs = str(await _fn.ainvoke(tc_args))
                                except Exception as _te:
                                    _obs = f"[工具执行异常] {tc_name}: {_te}"

                        _tool_msgs.append(ToolMessage(content=_obs, tool_call_id=tc_id))
                        react_steps.append({
                            "step": _step + 1, "tool": tc_name, "args": tc_args,
                            "thinking": _thinking[:400], "observation": _obs[:400],
                        })

                    messages.extend(_tool_msgs)
                    review_tool_msgs.extend(_tool_msgs)

                    # ── auto 模式逐步档位选择 ──────────────────────────────
                    # 根据本轮工具调用结果重新评估下一步推理复杂度；
                    # 档位可自由升降（fast→powerful→fast），非单调递增。
                    # 静态 tier 或子任务模式不做切换。
                    if _model_tier == "auto":
                        from src.llm.complexity import estimate_step_complexity
                        _step_tools = [tc.get("name", "") for tc in _resp.tool_calls]
                        _step_obs   = [tm.content for tm in _tool_msgs]
                        _new_score  = estimate_step_complexity(
                            _step_tools, _step_obs, base_score=_complexity_score
                        )
                        _new_idx, _new_provider = llm_factory.get_by_complexity(_new_score)
                        _new_thinking = _new_provider.thinking_budget_for_score(_new_score)
                        # 档位或思考预算有变化时重建 model_with_tools
                        if _new_idx != _tier_idx or _new_thinking != _thinking_budget:
                            _tier_idx       = _new_idx
                            provider        = _new_provider
                            _thinking_budget = _new_thinking
                            model_with_tools = llm_factory.get_observable_model(
                                agent_name=node_name,
                                provider=provider,
                                temperature=config.temperature,
                                thinking_budget=_thinking_budget,
                            ).bind_tools(tools)
                            logger.debug(
                                f"{node_name}.step_tier_switch",
                                step=_step + 1,
                                new_tier=_provider_tier_name(provider),
                                step_score=round(_new_score, 3),
                                thinking_budget=_thinking_budget,
                            )

                    if _step == _max_react_steps - 1:
                        messages.append(HumanMessage(content=(
                            f"你已完成 {_max_react_steps} 轮工具调用（已达上限）。"
                            "请立即基于以上全部信息给出最终完整回答，不要再调用任何工具。"
                        )))
                        _forced = await model_with_tools.ainvoke(messages, config=_llm_config)
                        final_content = _extract_response_text(_forced.content)
                        input_tokens += provider.count_tokens(messages)
                        output_tokens += provider.count_tokens([_forced])
                        logger.warning(
                            f"{node_name}.react_max_steps_reached",
                            max_steps=_max_react_steps, thread_id=thread_id,
                        )

                # ── 成本累计 + 可观测性 ───────────────────────────────────
                cost = provider.estimate_cost_usd(input_tokens, output_tokens)
                llm_factory.record_success()
                span.event(
                    f"{node_name}.completed",
                    tokens=input_tokens + output_tokens,
                    react_steps=len(react_steps),
                    a2a_count=len(a2a_requests),
                )
                span.set_output(final_content)
                span.set_usage(input_tokens, output_tokens, cost)
                _latency_ms = (_time.monotonic() - _node_start_ts) * 1000
                from src.graph.harness.agent_monitor import fire_report_done
                fire_report_done(thread_id, node_name, tokens=input_tokens + output_tokens, latency_ms=_latency_ms)

                return _build_return_state(
                    state=state, node_name=node_name, agent_confidence=agent_confidence,
                    final_content=final_content, cost=cost,
                    input_tokens=input_tokens, output_tokens=output_tokens,
                    review_tool_msgs=review_tool_msgs, a2a_requests=a2a_requests,
                    experience_memory=_experience_memory,
                    model_tier_used=_model_tier_used,
                )

            except Exception as e:
                llm_factory.record_failure()
                logger.error(f"{node_name}.error", error=str(e))
                _latency_ms = (_time.monotonic() - _node_start_ts) * 1000
                from src.graph.harness.agent_monitor import fire_report_done
                fire_report_done(thread_id, node_name, tokens=0, latency_ms=_latency_ms, error=str(e)[:200])
                return _build_error_state(state=state, config=config, node_name=node_name, e=e)

    agent_node.__name__ = f"{node_name}_node"
    agent_node.__qualname__ = f"create_agent_node.<locals>.{node_name}_node"
    return agent_node
