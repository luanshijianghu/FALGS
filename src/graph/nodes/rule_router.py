"""
规则快速路由节点 — 基于 Agent description/keywords 动态构建，绕过 LLM 降低延迟

两种模式：
1. 动态模式（create_rule_router_node）：从 AgentConfig.keywords / description 构建，随热加载自动更新
2. 静态模式（rule_router_node）：保留向后兼容，使用硬编码规则
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Callable

import structlog

from src.graph.state import GraphState

if TYPE_CHECKING:
    from src.agent_loader import AgentConfig

logger = structlog.get_logger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# 上下文规范化（Context Normalizer）— Layer 1
# 目标：检测代词指代 → 提取历史实体 + 涉及域 → 写入 context_hint 供跨域门控使用
# ─────────────────────────────────────────────────────────────────────────────

# 代词检测：识别指向前文实体的中文代词
# 涵盖口语常见代词：它/他/她（指代实体）、这个/那个/这些/那些/此...
_PRONOUN_PATTERN = re.compile(
    r"(?:它|他(?:的)?|她(?:的)?|这个|该(?!公司|如何|情况)|其(?!他|实|余|次)|这台|那个|这些|那些|此设备|此主机|这台机器|这台服务器)",
    re.UNICODE,
)

# 实体提取（从历史消息中识别 IP 地址、告警 ID）
_IP_PATTERN = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
_ALARM_ID_PATTERN = re.compile(r"\b([Aa][Ll][Mm]-?\d{4,})\b|告警[Ii][Dd][：:]\s*(\S+)")


def _extract_context_hint(
    state: "GraphState",
    user_input: str,
    domain_patterns: "dict[str, re.Pattern]",
) -> str:
    """
    仅当用户输入含代词时触发：扫描最近历史消息，提取实体和涉及业务域。
    返回格式："实体: <x> | 涉及域: <d1,d2>"；无指代时返回空字符串。
    domain_patterns: {route_key: compiled_pattern} — 由 create_rule_router_node 注入
    """
    if not _PRONOUN_PATTERN.search(user_input):
        return ""

    messages = state.get("messages", [])
    if not messages:
        return ""

    # 取最近 10 条消息文本（不含当前输入本身）
    recent_texts = [
        str(getattr(m, "content", "") or "")
        for m in messages[-10:]
        if str(getattr(m, "content", "") or "").strip()
    ]
    if not recent_texts:
        return ""

    combined = "\n".join(recent_texts)

    # 提取 IP（去重，保留最近出现的最多 2 个）
    entity_parts: list[str] = []
    seen_ips: set[str] = set()
    for ip in reversed(_IP_PATTERN.findall(combined)):
        if ip not in seen_ips:
            seen_ips.add(ip)
            entity_parts.append(ip)
        if len(seen_ips) >= 2:
            break

    # 提取告警 ID
    for m_grp in _ALARM_ID_PATTERN.findall(combined)[:1]:
        aid = m_grp[0] if isinstance(m_grp, tuple) else m_grp
        if aid:
            entity_parts.append(aid)

    # 检测历史中涉及哪些业务域（使用路由规则的 pattern 复用，零额外维护成本）
    involved_domains = [
        domain for domain, pat in domain_patterns.items() if pat.search(combined)
    ]

    if not entity_parts and not involved_domains:
        return ""

    parts: list[str] = []
    if entity_parts:
        parts.append(f"实体: {', '.join(entity_parts)}")
    if involved_domains:
        parts.append(f"涉及域: {','.join(involved_domains)}")
    return " | ".join(parts)


def _is_cross_domain_context(matched_domain: str, context_hint: str) -> bool:
    """
    Layer 2A 跨域门控：判断单域关键词命中是否存在跨域上下文冲突。
    context_hint 的"涉及域"含有 matched_domain 以外的域时返回 True。
    """
    if not context_hint:
        return False
    m = re.search(r"涉及域[：:]\s*([^|]+)", context_hint)
    if not m:
        return False
    involved = [d.strip() for d in m.group(1).split(",") if d.strip()]
    return any(d != matched_domain for d in involved)


# ─────────────────────────────────────────────────────────────────────────────
# 内部工具函数
# ─────────────────────────────────────────────────────────────────────────────

def _build_routing_rules(
    active_configs: dict[str, "AgentConfig"],
) -> list[tuple[re.Pattern, str]]:
    """
    从 active_configs 构建路由规则列表。
    每个 Agent 的有效关键词（keywords 或从 description 解析）编译为一条正则。
    返回列表保持 configs 的迭代顺序（通常为 MD 文件名字母序）。
    """
    rules: list[tuple[re.Pattern, str]] = []
    for config in active_configs.values():
        kws = config.effective_keywords()
        if not kws:
            logger.warning(
                "rule_router.no_keywords",
                agent=config.name,
                hint="在 agents/*.md 的 keywords 或 description 字段中补充关键词",
            )
            continue
        # 按关键词长度降序排列（长词优先匹配，避免"规则"先于"告警规则"匹配）
        kws_sorted = sorted(kws, key=len, reverse=True)
        escaped = [re.escape(kw) for kw in kws_sorted]
        pattern = re.compile("|".join(escaped), re.I | re.UNICODE)
        rules.append((pattern, config.route_key))
        logger.debug(
            "rule_router.rule_built",
            agent=config.name,
            route_key=config.route_key,
            keywords=kws_sorted,
        )
    return rules


def _build_exact_commands(
    active_configs: dict[str, "AgentConfig"],
) -> dict[str, str]:
    """
    动态构建精确命令表：
    - /{route_key} → route_key（如 /alarm → alarm）
    - /help 固定保留 → supervisor
    """
    commands: dict[str, str] = {"/help": "supervisor"}
    for config in active_configs.values():
        commands[f"/{config.route_key}"] = config.route_key
        # 同时支持 /{name} 形式（如 /alarm_admin）
        commands[f"/{config.name}"] = config.route_key
    return commands


# ─────────────────────────────────────────────────────────────────────────────
# 动态工厂函数（推荐使用）
# ─────────────────────────────────────────────────────────────────────────────

def create_rule_router_node(active_configs: dict[str, "AgentConfig"]) -> Callable:
    """
    根据当前活跃 Agent 配置构建规则路由节点。
    每次热加载（compile_graph）时重新调用，路由规则自动与 MD 文件同步。

    路由优先级：
    1. 精确命令匹配（/{route_key} 或 /{name}）
    2. 关键词正则匹配（按 keywords/description 动态构建）
       - 单域命中 + 跨域上下文（context_hint）→ Layer 2A 门控，转交 Supervisor
    3. 无匹配 → 交给 LLM Supervisor 决策
    """
    routing_rules = _build_routing_rules(active_configs)
    exact_commands = _build_exact_commands(active_configs)

    # Layer 1 复用：domain_patterns = {route_key: pattern} 供 _extract_context_hint 扫描历史域
    _domain_patterns: dict[str, re.Pattern] = {
        route_key: pattern for pattern, route_key in routing_rules
    }

    logger.info(
        "rule_router.initialized",
        agents=list(active_configs.keys()),
        exact_commands=list(exact_commands.keys()),
        rule_count=len(routing_rules),
    )

    async def _dynamic_node(state: GraphState) -> GraphState:
        user_input = state.get("user_input", "").strip()

        # ── 0. Layer 1：上下文规范化（代词指代解析）──────────────────
        # 检测代词 → 扫描历史提取实体+涉及域 → 写入 context_hint
        context_hint = _extract_context_hint(state, user_input, _domain_patterns)
        if context_hint:
            logger.info(
                "rule_router.context_hint",
                hint=context_hint,
                user_input_preview=user_input[:50],
            )

        # ── 1. 精确命令匹配（/alarm, /asset, /rule, /help 等）──────
        if user_input.startswith("/"):
            cmd = user_input.split()[0].lower()
            if cmd in exact_commands:
                target = exact_commands[cmd]
                logger.info("rule_router.exact_match", cmd=cmd, target=target)
                return {**state, "next_agent": target, "current_agent": "rule_router",
                        "context_hint": context_hint}

        # ── 2. 关键词正则匹配 — 最长匹配优先策略 ───────────────────
        # 遍历所有规则，收集每个 Agent 的最长命中词。
        # 若命中了 2 个及以上不同业务域，视为跨域请求，交给 Supervisor → parallel_planner 处理。
        domain_best: dict[str, int] = {}   # route_key → 该域最长命中词长度

        for pattern, route_key in routing_rules:
            for m in pattern.finditer(user_input):
                matched_len = len(m.group(0))
                if matched_len > domain_best.get(route_key, 0):
                    domain_best[route_key] = matched_len

        if len(domain_best) >= 2:
            # 跨域请求：多个业务域关键词同时命中 → 转交 Supervisor/parallel_planner
            logger.info(
                "rule_router.multi_domain",
                domains=list(domain_best.keys()),
                hint="跨域请求，转交 Supervisor 路由",
            )
            return {**state, "next_agent": "", "current_agent": "rule_router",
                    "context_hint": context_hint}

        if domain_best:
            best_route_key = max(domain_best, key=lambda k: domain_best[k])
            best_match_len = domain_best[best_route_key]

            # ── Layer 2A：跨域上下文门控 ──────────────────────────
            # 单域关键词命中，但历史上下文涉及其他域（如"查询它的规则"匹配 rule，
            # 但历史中有 asset/alarm 讨论）→ 代词指代了其他域的实体，需 Supervisor 介入
            if _is_cross_domain_context(best_route_key, context_hint):
                logger.info(
                    "rule_router.cross_domain_gate",
                    matched=best_route_key,
                    context_hint=context_hint,
                    hint="上下文跨域，转交 Supervisor",
                )
                return {**state, "next_agent": "", "current_agent": "rule_router",
                        "context_hint": context_hint}

            logger.info(
                "rule_router.keyword_match",
                route_key=best_route_key,
                best_match_len=best_match_len,
            )
            return {**state, "next_agent": best_route_key, "current_agent": "rule_router",
                    "context_hint": context_hint}

        # ── 3. 无匹配 → 交给 LLM Supervisor ────────────────────────
        logger.info("rule_router.no_match", input_preview=user_input[:60])
        return {**state, "next_agent": "", "current_agent": "rule_router",
                "context_hint": context_hint}

    _dynamic_node.__name__ = "rule_router_node"
    return _dynamic_node


# ─────────────────────────────────────────────────────────────────────────────
# 静态版本（向后兼容）
# ─────────────────────────────────────────────────────────────────────────────

_STATIC_ROUTING_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"告警|报警|alarm|alert|监控|异常|故障|incident", re.I), "alarm"),
    (re.compile(r"资产|设备|主机|服务器|IP|资源|配置|cmdb|asset", re.I), "asset"),
    (re.compile(r"规则|策略|阈值|rule|policy|threshold|配置规则", re.I), "rule"),
]

_STATIC_EXACT_COMMANDS: dict[str, str] = {
    "/alarm": "alarm",
    "/asset": "asset",
    "/rule": "rule",
    "/help": "supervisor",
}


async def rule_router_node(state: GraphState) -> GraphState:
    """静态规则路由节点（向后兼容）。生产环境建议使用 create_rule_router_node。"""
    user_input = state.get("user_input", "").strip()

    if user_input.startswith("/"):
        cmd = user_input.split()[0].lower()
        if cmd in _STATIC_EXACT_COMMANDS:
            agent = _STATIC_EXACT_COMMANDS[cmd]
            logger.info("rule_router.exact_match", cmd=cmd, agent=agent)
            return {**state, "next_agent": agent, "current_agent": "rule_router"}

    for pattern, agent in _STATIC_ROUTING_RULES:
        if pattern.search(user_input):
            logger.info("rule_router.regex_match", pattern=pattern.pattern, agent=agent)
            return {**state, "next_agent": agent, "current_agent": "rule_router"}

    logger.info("rule_router.no_match", user_input=user_input[:50])
    return {**state, "next_agent": "", "current_agent": "rule_router"}
