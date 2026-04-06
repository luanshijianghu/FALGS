"""
技能调用 Tool — 触发 SkillInterceptor → WAM Simulator → DockerSandboxExecutor

执行流程：
1. 输入安全检查（Prompt 注入防护）
2. 从 SkillInterceptor 缓存获取元数据（script + risk_level + simulation_hints）
3. 风险分级处理：
   - low / medium  → 直接执行，写入执行日志
   - high / critical → 先调用 Simulator 推演：
       APPROVE → 执行 + 写日志
       REJECT  → 不执行，返回拒绝消息 + 写日志
       REVIEW  → 不执行，触发 HITL 消息 + 写日志
4. 全量写入 SkillExecutionLog（训练数据收集）

重试幂等（Call Memoization）：
- 相同请求内（同 trace_id），(skill_name + 参数) 组合若已成功执行且返回实质数据，
  重试时直接复用缓存结果，不重复执行。
- 失败调用 / 空结果不缓存，重试时重新执行 → 天然实现"只重试有问题的步骤"。
"""
from __future__ import annotations

import asyncio
import hashlib
import json as _json
import time
from typing import Any

import structlog
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from src.sandbox.schemas import SkillInput

logger = structlog.get_logger(__name__)

# 需要 WAM Simulator 推演的风险等级
_HIGH_RISK_LEVELS = frozenset({"high", "critical"})

# fire-and-forget Task 强引用集合，防止 GC 在 Task 完成前回收
_bg_tasks: set[asyncio.Task] = set()


def _bg(coro) -> None:
    """创建后台 Task 并持有强引用，完成后自动清除。异常会被记录而非静默吞掉。"""
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)

    def _on_done(t: asyncio.Task) -> None:
        _bg_tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            logger.warning("skill_tool.bg_task_error", error=str(t.exception()))

    task.add_done_callback(_on_done)

# HITL 触发消息前缀（Agent 感知后应设置 hitl_required=True）
_HITL_TRIGGER_PREFIX = "__HITL_REQUIRED__:"

# ── Tool Call Memoization（重试幂等缓存）────────────────────────────────────
# 作用域：同一 thread_id（整个会话）内，(skill_name + 参数) 成功执行后缓存结果。
# 主存储：Redis（多实例共享）；降级存储：进程内 dict（Redis 不可用时）。
#
# TTL = 3600s：
#   - 覆盖 Reviewer 重试窗口（秒级）
#   - 覆盖 HITL 人工审核窗口（最长约 1 小时）
#   - HITL resume 时 trace_id 会变，但 thread_id 不变，因此必须以 thread_id 为 scope
#
# 空结果 / 失败不缓存 → 重试时重新执行，天然实现"只重试失败步骤"。
_IDEM_TTL = 3600                                 # 幂等缓存有效期（秒）
_IDEM_KEY_PREFIX = "skill_idem"                  # Redis key 前缀

# 进程内降级缓存（Redis 不可用时兜底，仅覆盖单进程内重试）
_fallback_memo: dict[str, tuple[str, float]] = {}


def _idem_key(thread_id: str, skill_name: str, parameters: dict) -> str:
    """生成幂等缓存键：{prefix}:{thread_id}:{skill_name}:{params_hash}。"""
    args_bytes = _json.dumps(parameters, sort_keys=True, ensure_ascii=False).encode()
    args_hash = hashlib.md5(args_bytes, usedforsecurity=False).hexdigest()[:16]
    return f"{_IDEM_KEY_PREFIX}:{thread_id}:{skill_name}:{args_hash}"


async def _idem_get(key: str) -> str | None:
    """
    查询幂等缓存。
    优先读 Redis；Redis 不可用时降级读进程内缓存。
    """
    try:
        import redis.asyncio as aioredis
        from src.config import settings as _cfg
        async with aioredis.from_url(_cfg.redis_url, decode_responses=True) as r:
            return await r.get(key)
    except Exception:
        pass
    # 降级：进程内缓存
    entry = _fallback_memo.get(key)
    if entry is None:
        return None
    result, expires_at = entry
    if time.monotonic() > expires_at:
        _fallback_memo.pop(key, None)
        return None
    return result


async def _idem_set(key: str, value: str) -> None:
    """
    写入幂等缓存。
    优先写 Redis（SETEX）；失败时降级写进程内缓存。
    """
    try:
        import redis.asyncio as aioredis
        from src.config import settings as _cfg
        async with aioredis.from_url(_cfg.redis_url, decode_responses=True) as r:
            await r.setex(key, _IDEM_TTL, value)
        return
    except Exception:
        pass
    # 降级：进程内缓存（FIFO 上限 512 条防泄漏）
    if len(_fallback_memo) >= 512:
        oldest = next(iter(_fallback_memo))
        _fallback_memo.pop(oldest, None)
    _fallback_memo[key] = (value, time.monotonic() + _IDEM_TTL)


def _is_meaningful_output(output: str) -> bool:
    """
    判断工具输出是否为实质性数据（决定是否缓存）。
    空结果（total=0 / items=[]）不缓存，重试时重新执行。
    """
    if not output or not output.strip():
        return False
    try:
        data = _json.loads(output)
        if not isinstance(data, dict):
            return bool(output.strip())
        # 显式计数字段
        for key in ("total", "count", "total_count"):
            val = data.get(key)
            if isinstance(val, (int, float)):
                return int(val) > 0
        # 数组字段长度推断
        for key in ("items", "data", "results", "alarms", "assets", "rules"):
            val = data.get(key)
            if isinstance(val, list):
                return len(val) > 0
    except (ValueError, TypeError):
        pass
    return bool(output.strip())


async def _record_skill_stat(skill_name: str, success: bool) -> None:
    """
    火并忘记（fire-and-forget）：将技能调用结果写入 Redis Hash。
    key: skill:stats:{skill_name}  field: success / failure
    """
    try:
        import redis.asyncio as aioredis
        from src.config import settings

        async with aioredis.from_url(settings.redis_url, decode_responses=True) as r:
            field = "success" if success else "failure"
            await r.hincrby(f"skill:stats:{skill_name}", field, 1)
    except Exception:
        pass


async def _write_exec_log(
    skill_name: str,
    risk_level: str,
    parameters: dict,
    sim_decision: str,
    *,
    sim_predicted_outcome: str = "",
    sim_predicted_side_effects: str = "",
    sim_risk_score: float = 0.0,
    sim_confidence: float = 0.0,
    sim_rejection_reason: str = "",
    actual_success: bool | None = None,
    actual_result: str = "",
    actual_error: str = "",
    actual_duration_ms: int = 0,
    user_id: str = "",
    thread_id: str = "",
    trace_id: str = "",
) -> None:
    """
    异步写入执行日志（fire-and-forget）。失败不影响主流程。
    """
    try:
        from src.memory.skill_execution_log_store import (
            SkillExecutionLogStore,
            SkillExecLogEntry,
        )
        entry = SkillExecLogEntry(
            skill_name=skill_name,
            risk_level=risk_level,
            skill_input=parameters,
            sim_decision=sim_decision,
            sim_predicted_outcome=sim_predicted_outcome,
            sim_predicted_side_effects=sim_predicted_side_effects,
            sim_risk_score=sim_risk_score,
            sim_confidence=sim_confidence,
            sim_rejection_reason=sim_rejection_reason,
            actual_success=actual_success,
            actual_result=actual_result,
            actual_error=actual_error,
            actual_duration_ms=actual_duration_ms,
            user_id=user_id,
            thread_id=thread_id,
            trace_id=trace_id,
        )
        await SkillExecutionLogStore().write(entry)
    except Exception as e:
        logger.warning("skill_tool.log_write_failed", error=str(e))


class SkillCallInput(BaseModel):
    skill_name: str = Field(description="技能名称（必须已在 SkillRegistry 中注册）")
    parameters: dict[str, Any] = Field(default_factory=dict, description="技能执行参数")


def create_skill_tool(
    user_id: str,
    trace_id: str,
    thread_id: str = "",
    allowed_skills: list[str] | None = None,
    user_role: str = "",
):
    """
    工厂函数：创建绑定用户上下文的技能调用工具。

    Args:
        allowed_skills: Agent 白名单列表。None=全部允许；[]=禁止所有；[名]=仅允许列表内技能。
                        调用时在执行层强制拦截，不依赖 LLM 遵从 system_prompt 提示。
        user_role:      来自 JWT 的用户角色，用于校验 SKILL.md 声明的 allowed_roles。
    """

    @tool("call_skill", args_schema=SkillCallInput)
    async def call_skill(skill_name: str, parameters: dict = {}) -> str:
        """调用已注册的技能，在 Docker 沙箱中安全执行。高风险技能调用前自动进行 WAM 推演。"""
        from src.sandbox.interceptor import SkillInterceptor, SIMULATOR_RISK_LEVELS
        from src.sandbox.tool_guard import tool_guard

        # ── 0. 技能白名单强制检查（执行层，非 prompt hint）───────────
        if allowed_skills is not None and skill_name not in allowed_skills:
            logger.warning(
                "skill_tool.unauthorized",
                skill=skill_name,
                user_id=user_id,
                allowed=allowed_skills,
            )
            allowed_str = "、".join(allowed_skills) if allowed_skills else "（无）"
            return (
                f"[权限拒绝] 技能 '{skill_name}' 不在当前 Agent 的授权范围内。"
                f"可用技能：{allowed_str}"
            )

        # ── 0.5 SKILL.md 角色白名单校验（allowed_roles 声明的技能）──
        # 从拦截器缓存读取元数据（启动时预热，零磁盘 I/O）
        _pre_meta = SkillInterceptor._cache.get(skill_name)
        if _pre_meta and _pre_meta.allowed_roles:
            if user_role not in _pre_meta.allowed_roles:
                logger.warning(
                    "skill_tool.role_denied",
                    skill=skill_name,
                    user_role=user_role,
                    required_roles=_pre_meta.allowed_roles,
                    user_id=user_id,
                )
                return (
                    f"[权限拒绝] 技能 '{skill_name}' 仅限 "
                    f"{'/'.join(_pre_meta.allowed_roles)} 角色使用，"
                    f"当前角色：{user_role or '未知'}。"
                )

        # ── 1. 输入安全检查 ─────────────────────────────────────
        param_str = str(parameters)
        is_safe, reason = tool_guard.check_input(param_str)
        if not is_safe:
            return f"安全检查失败: {reason}"

        # ── 1.5 重试幂等检查（Call Memoization）────────────────
        # 以 thread_id 为 scope：在 Reviewer 重试和 HITL resume 两种场景中均保持稳定。
        # （trace_id 在 HITL resume 时会重新生成，不能用作跨次调用的幂等 scope）
        _mk = _idem_key(thread_id, skill_name, parameters) if thread_id else ""
        if _mk:
            _cached = await _idem_get(_mk)
            if _cached is not None:
                logger.info(
                    "skill_tool.idem_hit",
                    skill=skill_name,
                    thread_id=thread_id,
                )
                return _cached

        skill_input = SkillInput(
            skill_name=skill_name,
            parameters=parameters,
            user_id=user_id,
            trace_id=trace_id,
        )

        # ── 2. 获取缓存元数据 ────────────────────────────────────
        interceptor = SkillInterceptor()
        result_tuple = await interceptor.intercept(skill_input)

        if not result_tuple:
            return f"技能 '{skill_name}' 不存在、未激活或未通过安全验证"

        code, allowed_modules, timeout, mem_mb, script_ext = result_tuple

        # 从缓存取 risk_level / simulation_hints
        meta = interceptor._cache.get(skill_name)
        risk_level = meta.risk_level if meta else "low"
        simulation_hints = meta.simulation_hints if meta else ""

        # ── 3. 高风险：WAM Simulator 推演 ───────────────────────
        if risk_level in SIMULATOR_RISK_LEVELS:
            from src.graph.nodes.simulator import simulate
            from src.memory.skill_execution_log_store import SkillExecutionLogStore

            # RAG 检索相似历史样本
            similar_logs = await SkillExecutionLogStore().search_similar(
                skill_name=skill_name,
                parameters=parameters,
                top_k=5,
            )

            sim_result = await simulate(
                skill_name=skill_name,
                parameters=parameters,
                simulation_hints=simulation_hints,
                similar_logs=similar_logs,
                risk_level=risk_level,
            )

            logger.info(
                "skill_tool.simulator_result",
                skill=skill_name,
                decision=sim_result.decision,
                risk_score=sim_result.risk_score,
                confidence=sim_result.confidence,
            )

            if sim_result.decision == "REJECT":
                # 推演拒绝 — 不执行，写日志，返回拒绝消息供 Agent 重规划
                _bg(_write_exec_log(
                    skill_name=skill_name,
                    risk_level=risk_level,
                    parameters=parameters,
                    sim_decision="REJECT",
                    sim_predicted_outcome=sim_result.predicted_outcome,
                    sim_predicted_side_effects=sim_result.predicted_side_effects,
                    sim_risk_score=sim_result.risk_score,
                    sim_confidence=sim_result.confidence,
                    sim_rejection_reason=sim_result.rejection_reason,
                    actual_success=None,
                    user_id=user_id,
                    thread_id=thread_id,
                    trace_id=trace_id,
                ))
                return (
                    f"[Simulator 推演拒绝] 技能 '{skill_name}' 不满足安全条件，已阻止执行。\n"
                    f"原因：{sim_result.rejection_reason}\n"
                    f"风险评分：{sim_result.risk_score:.2f}，置信度：{sim_result.confidence:.2f}\n"
                    f"请根据上述原因重新规划任务，或修改调用参数后再试。"
                )

            if sim_result.decision == "REVIEW":
                # 推演建议人工审核 — 不执行，返回 HITL 触发消息
                _bg(_write_exec_log(
                    skill_name=skill_name,
                    risk_level=risk_level,
                    parameters=parameters,
                    sim_decision="REVIEW",
                    sim_predicted_outcome=sim_result.predicted_outcome,
                    sim_predicted_side_effects=sim_result.predicted_side_effects,
                    sim_risk_score=sim_result.risk_score,
                    sim_confidence=sim_result.confidence,
                    sim_rejection_reason=sim_result.review_reason,
                    actual_success=None,
                    user_id=user_id,
                    thread_id=thread_id,
                    trace_id=trace_id,
                ))
                # 特殊前缀让 Agent 检测并设置 hitl_required=True
                return (
                    f"{_HITL_TRIGGER_PREFIX} 技能 '{skill_name}' 需要人工审核后才能执行。\n"
                    f"推演器不确定性较高（置信度={sim_result.confidence:.2f}）。\n"
                    f"审核原因：{sim_result.review_reason}\n"
                    f"预测结果：{sim_result.predicted_outcome}\n"
                    f"预测副作用：{sim_result.predicted_side_effects}\n"
                    f"请通知运维人员确认后，通过 HITL 接口恢复执行。"
                )

            # APPROVE — 继续执行（附带推演上下文备用）
            _sim_for_log = sim_result

        else:
            # 低/中风险 — 跳过推演
            _sim_for_log = None

        # ── 4. 选择执行器并运行技能 ──────────────────────────────
        # 判断逻辑：
        # - skill 有本地脚本文件（meta.script_path 不为 None）→ 本地执行器（版本控制的可信代码）
        # - skill 无本地脚本（仅存于 DB）且 sandbox_enabled=True  → Docker 沙箱
        # - skill 无本地脚本且 sandbox_enabled=False              → 本地执行器
        from src.config import settings as _settings
        from src.sandbox.local_executor import LocalExecutor

        has_local_script = meta is not None and meta.script_path is not None

        if has_local_script:
            # 本地脚本：直接在当前主机执行，无需 Docker 开销
            executor = LocalExecutor()
            exec_mode = "local"
        elif _settings.sandbox_enabled:
            from src.sandbox.executor import get_executor
            executor = get_executor()
            exec_mode = "docker"
        else:
            executor = LocalExecutor()
            exec_mode = "local_fallback"

        logger.debug(
            "skill_tool.executor_selected",
            skill=skill_name,
            mode=exec_mode,
            has_local_script=has_local_script,
        )

        t_start = time.monotonic()
        sandbox_result = await executor.execute(
            code=code,
            parameters=parameters,
            timeout_seconds=timeout,
            mem_limit_mb=mem_mb,
            script_ext=script_ext,
        )
        duration_ms = int((time.monotonic() - t_start) * 1000)

        success = sandbox_result.success
        output = str(sandbox_result.result) if success else ""
        error = str(sandbox_result.error) if not success else ""

        if not success:
            logger.warning(
                "skill_tool.execution_failed",
                skill_name=skill_name,
                error=error,
            )

        _bg(_record_skill_stat(skill_name, success=success))

        # ── 5. 写执行日志（训练数据收集）──────────────────────────
        _bg(_write_exec_log(
            skill_name=skill_name,
            risk_level=risk_level,
            parameters=parameters,
            sim_decision=(_sim_for_log.decision if _sim_for_log else "SKIPPED"),
            sim_predicted_outcome=(_sim_for_log.predicted_outcome if _sim_for_log else ""),
            sim_predicted_side_effects=(
                _sim_for_log.predicted_side_effects if _sim_for_log else ""
            ),
            sim_risk_score=(_sim_for_log.risk_score if _sim_for_log else 0.0),
            sim_confidence=(_sim_for_log.confidence if _sim_for_log else 0.0),
            actual_success=success,
            actual_result=output[:2000],      # 截断避免存储过大
            actual_error=error[:500],
            actual_duration_ms=duration_ms,
            user_id=user_id,
            thread_id=thread_id,
            trace_id=trace_id,
        ))

        if not success:
            return f"技能执行失败: {error}"

        final_output = tool_guard.truncate_output(output)

        # ── 6. 写入幂等缓存（仅缓存有实质数据的成功结果）──────────
        # 空结果（total=0/items=[]）不缓存，确保重试时重新查询。
        # 写操作返回的确认消息（如 {"success": true, "updated": {...}}）属于
        # 实质性输出，会被缓存，从而在重试时跳过重复执行。
        if _mk and _is_meaningful_output(output):
            await _idem_set(_mk, final_output)

        return final_output

    return call_skill
