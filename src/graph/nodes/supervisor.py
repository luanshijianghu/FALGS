"""
Supervisor 节点 — LLM 意图路由，当规则路由无法匹配时使用

支持两种模式：
1. 静态模式（supervisor_node）：硬编码三个内置 Agent，向后兼容
2. 动态模式（create_supervisor_node）：从 AgentConfig 动态构建，适配文件驱动 Agent
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Callable, NamedTuple, Optional

import yaml

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from src.graph.state import GraphState
from src.llm.factory import llm_factory
from src.observability.langfuse_client import tracer

if TYPE_CHECKING:
    from src.agent_loader import AgentConfig

logger = structlog.get_logger(__name__)


def _extract_tokens(response, messages=None) -> tuple[int, int]:
    """
    提取 LLM response 的 (input_tokens, output_tokens)。

    优先级：
    1. usage_metadata（LangChain 标准化字段，较新版本）
    2. response_metadata["usage"]（Anthropic / OpenAI 原始字段）
    3. 字符估算（~4字符/token）— Gemini 等流式接口不返回 token 时的兜底
    """
    if getattr(response, "usage_metadata", None):
        meta = response.usage_metadata
        inp = int(meta.get("input_tokens", 0))
        out = int(meta.get("output_tokens", 0))
        if inp or out:
            return inp, out
    raw = getattr(response, "response_metadata", None) or {}
    usage = raw.get("usage") or raw.get("token_usage") or {}
    inp = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    out = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    if inp or out:
        return inp, out
    # API 未返回 token（如 Gemini streaming）→ 按字符数估算
    inp_est = max(1, sum(len(str(m.content)) for m in messages) // 4) if messages else 0
    out_est = max(1, len(str(response.content)) // 4) if getattr(response, "content", None) else 0
    return inp_est, out_est


# ─────────────────────────────────────────────────────────────────────────────
# P2：进程内 LRU+TTL 路由缓存
# 对相同 user_input 跳过 LLM 路由调用；适合意图明确的重复性业务请求
# ─────────────────────────────────────────────────────────────────────────────

class _RouteEntry(NamedTuple):
    intent: str
    confidence: float
    reason: str
    expires_at: float
    task_complexity: float = -1.0   # -1.0 = 旧缓存条目（无复杂度信息）


_route_cache: OrderedDict[str, _RouteEntry] = OrderedDict()
_CACHE_TTL: int = 60       # 秒：路由结果有效期
_CACHE_MAXSIZE: int = 512  # 最大缓存条数（超出时淘汰最旧条目）


def _cache_get(key: str) -> Optional[_RouteEntry]:
    entry = _route_cache.get(key)
    if entry is None:
        return None
    if time.monotonic() > entry.expires_at:
        _route_cache.pop(key, None)
        return None
    _route_cache.move_to_end(key)   # LRU 更新
    return entry


def _cache_set(
    key: str, intent: str, confidence: float, reason: str, task_complexity: float = -1.0
) -> None:
    if len(_route_cache) >= _CACHE_MAXSIZE and key not in _route_cache:
        _route_cache.popitem(last=False)   # 淘汰最旧
    _route_cache[key] = _RouteEntry(
        intent=intent,
        confidence=confidence,
        reason=reason,
        expires_at=time.monotonic() + _CACHE_TTL,
        task_complexity=task_complexity,
    )


# ─────────────────────────────────────────────────────────────────────────────
# 动态系统提示词构建
# ─────────────────────────────────────────────────────────────────────────────

_SKILLS_DIR = Path(__file__).parent.parent.parent.parent / "skills"


def _load_skill_names_from_dir() -> set[str]:
    """扫描 skills/ 目录，返回所有已定义的 Skill 名称集合。"""
    names: set[str] = set()
    if not _SKILLS_DIR.exists():
        return names
    for skill_dir in _SKILLS_DIR.iterdir():
        for fname in ("SKILL.md", "skill.md"):
            skill_md = skill_dir / fname
            if skill_md.exists():
                try:
                    content = skill_md.read_text(encoding="utf-8")
                    fm = re.match(r"^---\s*\n(.*?)\n---", content, re.DOTALL)
                    if fm:
                        meta = yaml.safe_load(fm.group(1))
                        if isinstance(meta, dict) and meta.get("name"):
                            names.add(str(meta["name"]))
                except Exception:
                    pass
                break
    return names


def _build_public_skill_catalog(active_configs: dict[str, "AgentConfig"]) -> str:
    """
    构建公共技能目录字符串（仅含不归属于任何业务 Agent 的 Skill）。
    注入 Supervisor prompt，供 LLM 识别 skill_direct: 意图。
    """
    # 收集所有业务 Agent（非 system）声明的 Skill
    bound_skills: set[str] = {
        skill
        for cfg in active_configs.values()
        if not cfg.is_system
        for skill in cfg.allowed_skills
    }

    if not _SKILLS_DIR.exists():
        return ""

    lines: list[str] = []
    for skill_dir in sorted(_SKILLS_DIR.iterdir()):
        for fname in ("SKILL.md", "skill.md"):
            skill_md = skill_dir / fname
            if not skill_md.exists():
                continue
            try:
                content = skill_md.read_text(encoding="utf-8")
                fm = re.match(r"^---\s*\n(.*?)\n---", content, re.DOTALL)
                if not fm:
                    break
                meta = yaml.safe_load(fm.group(1))
                if not isinstance(meta, dict):
                    break
                name = str(meta.get("name") or skill_dir.name)
                desc = str(meta.get("description") or "")
                if name not in bound_skills:
                    lines.append(f"- {name}：{desc}")
            except Exception:
                pass
            break

    if not lines:
        return ""

    catalog = "\n".join(lines)
    return (
        "\n可直接调用的公共技能（仅 admin 角色可用，当前未归属任何业务 Agent）：\n"
        + catalog
        + "\n\n当用户明确请求直接执行以上技能时"
        "（如「帮我执行 X」/「直接调用 X」/「运行 X 技能」），"
        "将 intent 设置为 \"skill_direct:{skill_name}\"（skill_name 为技能精确名称）。"
    )


def build_supervisor_prompt(active_configs: dict[str, "AgentConfig"]) -> str:
    """
    根据当前活跃的 Agent 配置动态生成 Supervisor 系统提示词。
    每个 Agent 的 route_key 和 description 都会注入到提示词中，
    使 LLM 能够根据用户请求内容自动选择最合适的 Agent。
    """
    # 构建候选 Agent 描述列表（排除系统内置 Agent，它们不参与常规路由）
    agent_lines: list[str] = []
    valid_keys: list[str] = []

    for config in active_configs.values():
        if config.is_system:
            continue   # system_agents/ 中的 Agent 不出现在路由候选列表
        desc = config.description or config.display_name
        agent_lines.append(f'- "{config.route_key}": {config.display_name} — {desc}')
        valid_keys.append(config.route_key)

    # 追加并行规划器选项（非业务 Agent，特殊路由目标）
    agent_lines.append(
        '- "parallel_planner": 并行规划器 — 请求明确跨越多个业务域且各子任务相互独立时使用'
    )
    valid_keys.append("parallel_planner")

    agents_block = "\n".join(agent_lines) if agent_lines else '- "unknown": 无可用 Agent'
    valid_keys_str = "|".join(valid_keys) if valid_keys else "unknown"

    # 公共技能目录（不归属任何业务 Agent 的 Skill，admin 可直接调用）
    public_skill_section = _build_public_skill_catalog(active_configs)

    return f"""你是一个智能路由 Agent，负责理解用户意图并将请求路由到最合适的专业 Agent。

可用 Agent 及其职责：
{agents_block}
{public_skill_section}
路由规则：
1. 仔细阅读用户输入中的关键词和上下文
2. 将用户请求与各 Agent 的职责描述进行匹配
3. 选择最匹配的 Agent 的 route_key
4. 若请求同时涉及 2 个或以上不同业务域（如"查告警且修改规则"），输出 "parallel_planner"
5. 若用户明确请求直接执行某个公共技能，输出 "skill_direct:{{skill_name}}"
6. 如果无法确定，输出 "unknown"

跨域上下文路由（Context Normalizer 提示词）：
当消息中包含 [上下文规范化] 开头的信息时，其格式为 "实体: <x> | 涉及域: <d1,d2>"：
- 若"涉及域"列出 2 个及以上不同业务域 → 用户的当前请求涉及多域，输出 "parallel_planner"
- 若"涉及域"只有 1 个 → 正常路由到对应 Agent
- 实体信息（IP/告警ID等）可用于理解指代词（"它"/"这个"等）所指对象

请分析用户输入，返回以下 JSON（不要输出任何其他内容）：
{{
  "intent": "{valid_keys_str}|skill_direct:{{skill_name}}|unknown",
  "confidence": 0.0-1.0,
  "reason": "路由理由简述（用中文说明匹配依据）",
  "task_complexity": 0.0-1.0
}}

task_complexity 评分指南（仅评估完成任务所需推理深度，与路由无关）：
- 0.0~0.3：简单操作（查询/列出/显示/获取当前状态，单步完成）
- 0.3~0.6：中等复杂（需分析比较/排障/多步查询，但目标明确）
- 0.6~1.0：高复杂（根因分析/综合决策/多域关联/开放性推理）"""


# ─────────────────────────────────────────────────────────────────────────────
# 动态 Supervisor 节点工厂
# ─────────────────────────────────────────────────────────────────────────────

def create_supervisor_node(active_configs: dict[str, "AgentConfig"]) -> Callable:
    """
    根据当前活跃的 Agent 配置创建 Supervisor 节点函数。
    新增/停用 Agent 后重新调用此函数即可获得更新的路由逻辑。
    """
    system_prompt = build_supervisor_prompt(active_configs)

    # 构建 route_key → agent_name 映射，用于降级路由（排除 system agents）
    route_key_to_name = {
        cfg.route_key: name
        for name, cfg in active_configs.items()
        if not cfg.is_system
    }
    # parallel_planner 是特殊路由目标（非业务 Agent），需显式加入合法集合
    route_key_to_name["parallel_planner"] = "parallel_planner"
    # 降级目标：取第一个非系统活跃 Agent
    _non_system = [cfg for cfg in active_configs.values() if not cfg.is_system]
    default_route_key = _non_system[0].route_key if _non_system else "unknown"

    # skill_direct: 路由所需的预计算数据
    # skill → owning_agent_name（仅业务 Agent 的 allowed_skills）
    _skill_agent_map: dict[str, str] = {
        skill: name
        for name, cfg in active_configs.items()
        if not cfg.is_system
        for skill in cfg.allowed_skills
    }
    # 全部已定义的 Skill 名称（用于存在性校验）
    _all_skill_names: set[str] = _load_skill_names_from_dir()

    async def _supervisor_node(state: GraphState) -> GraphState:
        user_input = state.get("user_input", "")
        trace_id = state.get("trace_id", "")

        with tracer.span(name="supervisor", trace_id=trace_id, input=user_input) as span:

            # ── P2: 路由缓存检查（相同输入直接返回，跳过 LLM 调用）──────────
            # 跳过缓存条件：短输入（≤5字）或有对话历史（上下文相关的跟进回复不可缓存）
            context_hint = state.get("context_hint", "")
            has_history = bool(state.get("messages"))
            skip_cache = len(user_input.strip()) <= 5 or has_history
            # context_hint 影响路由结果，需纳入缓存 key（相同 user_input + 不同上下文 → 不同路由）
            _cache_input = f"{user_input}|{context_hint}"
            cache_key = hashlib.md5(_cache_input.encode(), usedforsecurity=False).hexdigest()
            cached = None if skip_cache else _cache_get(cache_key)
            if cached:
                # 双重验证缓存 Agent 仍有效：
                # 1. 闭包捕获的 route_key_to_name（本 supervisor 实例视角）
                # 2. 当前 active_configs（热更新后最新图状态）
                # 两层校验防止热更新窗口期内返回已删除 Agent 的路由结果
                _stale = cached.intent not in route_key_to_name
                if not _stale:
                    try:
                        from src.graph.builder import get_active_configs
                        _current = get_active_configs()
                        _special = {"parallel_planner", "unknown", "direct_answer"}
                        if _current and cached.intent not in _special:
                            _active_keys = {cfg.route_key for cfg in _current.values()}
                            if cached.intent not in _active_keys:
                                _stale = True
                    except Exception:
                        pass  # 无法跨模块验证时保持原有判断
                if _stale:
                    logger.info(
                        "supervisor.cache_stale",
                        intent=cached.intent,
                        reason="缓存 Agent 已不存在，重新路由",
                    )
                    _route_cache.pop(cache_key, None)
                else:
                    span.event("supervisor.cache_hit", intent=cached.intent, confidence=cached.confidence)
                    span.set_output({"intent": cached.intent, "confidence": cached.confidence, "source": "cache"})
                    logger.info(
                        "supervisor.cache_hit",
                        intent=cached.intent,
                        confidence=cached.confidence,
                    )
                    return {
                        **state,
                        "intent": cached.intent,
                        "next_agent": cached.intent,
                        "current_agent": "supervisor",
                        "task_complexity": cached.task_complexity,
                    }

            provider = llm_factory.get_for_node("supervisor")
            model = provider.get_chat_model(temperature=0.0, max_tokens=256)

            # 注入最近 3 轮对话历史，帮助 supervisor 理解指代词和选项回答
            # （如用户说"他"或回答"A"时，supervisor 能结合上文推断真实意图）
            from langchain_core.messages import AIMessage as _AI, HumanMessage as _HM
            history_msgs = []
            state_messages = state.get("messages", [])
            recent = [m for m in state_messages if isinstance(m, (_AI, _HM))][-6:]  # 最近 3 轮
            for m in recent:
                if isinstance(m, _HM) and str(m.content).strip() != user_input:
                    history_msgs.append(HumanMessage(content=str(m.content)))
                elif isinstance(m, _AI):
                    # 只取前 300 字，避免 AI 长回复撑爆 token 预算
                    history_msgs.append(HumanMessage(content=f"[上轮AI回答摘要] {str(m.content)[:300]}"))

            messages = [
                SystemMessage(content=system_prompt),
            ]
            messages.extend(history_msgs)
            # Layer 2B：注入上下文规范化信息（代词指代解析结果）
            # rule_router 填充 context_hint 后转交 Supervisor，此处将其注入消息供 LLM 感知
            if context_hint:
                messages.append(SystemMessage(
                    content=f"[上下文规范化] {context_hint}"
                ))
            messages.append(HumanMessage(content=f"用户输入：{user_input}"))

            try:
                response = await model.ainvoke(messages)
                content = str(response.content).strip()

                # ── Token 统计（兼容 usage_metadata / response_metadata / 字符估算）
                _in_tok, _out_tok = _extract_tokens(response, messages)
                from src.config import settings as _cfg
                _tok_update = {
                    "total_input_tokens":  (state.get("total_input_tokens") or 0) + _in_tok,
                    "total_output_tokens": (state.get("total_output_tokens") or 0) + _out_tok,
                    "cost_usd": (state.get("cost_usd") or 0.0) + (
                        _in_tok * _cfg.llm_price_input_per_1m
                        + _out_tok * _cfg.llm_price_output_per_1m
                    ) / 1_000_000,
                }

                # 兼容 Markdown 代码块包裹（部分 LLM 会输出 ```json ... ```）
                if "```" in content:
                    m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", content)
                    content = m.group(1) if m else content.split("```")[1].lstrip("json").strip()

                parsed = json.loads(content)
                intent = str(parsed.get("intent", "unknown")).strip()
                confidence = float(parsed.get("confidence", 0.0))
                reason = str(parsed.get("reason", ""))
                task_complexity = float(parsed.get("task_complexity", -1.0))
                # 范围保护：LLM 偶尔输出超界值
                task_complexity = max(-1.0, min(1.0, task_complexity))
                # 追加到 _tok_update，让所有后续 return 路径都能带出（json 解析后才有值）
                _tok_update["task_complexity"] = task_complexity

                llm_factory.record_success()
                span.event("supervisor.routed", intent=intent, confidence=confidence, task_complexity=task_complexity)
                span.set_output({"intent": intent, "confidence": confidence, "reason": reason, "task_complexity": task_complexity})
                logger.info("supervisor.routed", intent=intent, confidence=confidence, task_complexity=task_complexity, reason=reason)

                # ── skill_direct: 路由逻辑 ──────────────────────────────────
                if intent.startswith("skill_direct:"):
                    skill_name = intent.split(":", 1)[1].strip()
                    # 存在性校验
                    if skill_name not in _all_skill_names:
                        logger.info("supervisor.skill_not_found", skill=skill_name)
                        return {
                            **state,
                            **_tok_update,
                            "intent": f"skill_direct:{skill_name}",
                            "next_agent": "deny_direct_skill",
                            "current_agent": "supervisor",
                            "supervisor_confidence": confidence,
                            "_deny_reason": "not_found",
                        }
                    # Skill 归属某个业务 Agent → 正常路由到该 Agent
                    if skill_name in _skill_agent_map:
                        owning = _skill_agent_map[skill_name]
                        owning_route_key = active_configs[owning].route_key
                        logger.info(
                            "supervisor.skill_direct_bound",
                            skill=skill_name,
                            agent=owning,
                        )
                        return {
                            **state,
                            **_tok_update,
                            "intent": owning_route_key,
                            "next_agent": owning,
                            "current_agent": "supervisor",
                            "supervisor_confidence": confidence,
                        }
                    # 公共 Skill → 校验角色
                    user_role = state.get("user_role", "")
                    if user_role == "admin":
                        logger.info(
                            "supervisor.skill_direct_public",
                            skill=skill_name,
                            user_role=user_role,
                        )
                        return {
                            **state,
                            **_tok_update,
                            "intent": "master_agent",
                            "next_agent": "master_agent",
                            "current_agent": "supervisor",
                            "supervisor_confidence": confidence,
                        }
                    # 非 admin → 拒绝
                    logger.info(
                        "supervisor.skill_direct_denied",
                        skill=skill_name,
                        user_role=user_role,
                    )
                    return {
                        **state,
                        **_tok_update,
                        "intent": f"skill_direct:{skill_name}",
                        "next_agent": "deny_direct_skill",
                        "current_agent": "supervisor",
                        "supervisor_confidence": confidence,
                    }

                # 校验 intent 是否为已知 route_key（含 parallel_planner）
                if intent not in route_key_to_name:
                    intent = "unknown"

                # unknown → 直接回答节点（不强制走业务 Agent）
                if intent == "unknown":
                    logger.info("supervisor.direct_answer", reason="intent=unknown，路由到直接回答")
                    return {
                        **state,
                        **_tok_update,
                        "intent": "direct_answer",
                        "next_agent": "direct_answer",
                        "current_agent": "supervisor",
                        "supervisor_confidence": confidence,
                    }

                # 低置信度 → 降级到默认 Agent
                # parallel_planner 与其他业务 Agent 使用相同阈值：
                # 跨域请求的置信度本身偏低，提高阈值反而导致并行规划功能利用率下降
                planner_threshold = 0.5
                if confidence < planner_threshold:
                    logger.info(
                        "supervisor.fallback",
                        original_intent=intent,
                        fallback=default_route_key,
                    )
                    intent = default_route_key

                # P2: 写入路由缓存（仅缓存高置信度且非 unknown 的结果）
                if confidence >= 0.5 and intent != "unknown":
                    _cache_set(cache_key, intent, confidence, reason, task_complexity)

                return {
                    **state,
                    **_tok_update,
                    "intent": intent,
                    "next_agent": intent,
                    "current_agent": "supervisor",
                    "supervisor_confidence": confidence,
                }

            except Exception as e:
                llm_factory.record_failure()
                logger.error("supervisor.error", error=str(e))
                # 路由失败 → 直接回答，避免将错误传染给业务 Agent
                return {
                    **state,
                    "intent": "direct_answer",
                    "next_agent": "direct_answer",
                    "current_agent": "supervisor",
                    "supervisor_confidence": 0.0,
                    "error": f"Supervisor 路由失败: {e}",
                }

    _supervisor_node.__name__ = "supervisor_node"
    return _supervisor_node


# ─────────────────────────────────────────────────────────────────────────────
# 静态版本（向后兼容，供直接 import 使用）
# ─────────────────────────────────────────────────────────────────────────────

_STATIC_SYSTEM_PROMPT = """
你是一个智能路由 Agent，负责理解用户意图并将请求路由到正确的专业 Agent。

可用 Agent：
- alarm_agent: 告警管理员，处理告警查询、分析、确认、处理等操作
- asset_agent: 资产管理员，处理资产查询、配置、变更、统计等操作
- rule_agent: 规则管理员，处理规则配置、阈值设置、策略管理等操作

请分析用户输入，返回以下 JSON（不要输出任何其他内容）：
{
  "intent": "alarm|asset|rule|unknown",
  "confidence": 0.0-1.0,
  "reason": "路由理由简述"
}
"""


async def supervisor_node(state: GraphState) -> GraphState:
    """
    静态 Supervisor 节点（向后兼容）。
    生产环境建议使用 create_supervisor_node(active_configs) 动态版本。
    """
    user_input = state.get("user_input", "")
    trace_id = state.get("trace_id", "")

    with tracer.span(name="supervisor", trace_id=trace_id) as span:
        provider = llm_factory.get_for_node("supervisor")
        model = provider.get_chat_model(temperature=0.0, max_tokens=256)

        messages = [
            SystemMessage(content=_STATIC_SYSTEM_PROMPT),
            HumanMessage(content=f"用户输入：{user_input}"),
        ]

        try:
            response = await model.ainvoke(messages)
            content = str(response.content).strip()

            # 兼容 Markdown 代码块包裹
            if "```" in content:
                m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", content)
                content = m.group(1) if m else content.split("```")[1].lstrip("json").strip()

            parsed = json.loads(content)
            intent = parsed.get("intent", "unknown")
            confidence = parsed.get("confidence", 0.0)

            llm_factory.record_success()
            span.event("supervisor.routed", intent=intent, confidence=confidence)
            span.set_output({"intent": intent, "confidence": confidence})
            logger.info("supervisor.routed", intent=intent, confidence=confidence)

            if confidence < 0.5 or intent == "unknown":
                intent = "alarm"

            return {
                **state,
                "intent": intent,
                "next_agent": intent,
                "current_agent": "supervisor",
            }

        except Exception as e:
            llm_factory.record_failure()
            logger.error("supervisor.error", error=str(e))
            return {
                **state,
                "intent": "alarm",
                "next_agent": "alarm",
                "current_agent": "supervisor",
                "error": f"Supervisor 路由失败: {e}",
            }
