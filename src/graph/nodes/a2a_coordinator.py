"""
A2A 协调器节点 — 实现标准 Agent2Agent 协议

两层权限校验（缺一不可）：
  层1 - 架构约束：target 必须在主 Agent 的 collaboration_partners 中显式声明
  层2 - 安全约束：user_role（来自 JWT）必须在目标 Agent 的 allowed_roles 中
        → 防止低权限用户通过 A2A 链路绕过权限（SEC-IDOR）

并发控制（按优先级）：
  1. CircuitBreakerError   — 熔断开路快速失败（不计入 record，不重试）
  2. BackpressureError     — 等待队列超 max_queue_depth（快速失败，返回 503）
  3. 指数退避重试          — 失败后 2^attempt × jitter 秒后重试，最多 _MAX_SUB_RETRIES 次
  4. 超时预算传播          — coordinator 入口设置截止时间，逐层传递剩余预算给子调用
  5. per-agent 舱壁信号量  — 每个目标 Agent 独立 AdaptiveSemaphore，故障不跨 Agent 扩散
  6. per-agent 超时        — config.timeout > 0 时覆盖全局 _SUB_TIMEOUT
  7. 子任务结果缓存        — LRU+TTL 对成功的读操作结果缓存，命中直接返回

高级调度：
  - _schedule_dag：依赖驱动即时调度（asyncio.Event），无波次屏障
  - _hedged_dispatch：投机执行，_HEDGE_DELAY 秒后对冲；仅 config.speculative=True 时启用
"""
from __future__ import annotations

import asyncio
import hashlib
import json as _json
import random
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Awaitable, Callable, NamedTuple, Optional

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from src.config import settings
from src.graph.state import GraphState
from src.graph.harness.adaptive_sem import (
    AdaptiveSemaphore,
    BackpressureError,
    CircuitBreakerError,
)
from src.llm.factory import llm_factory
from src.observability.langfuse_client import tracer

logger = structlog.get_logger(__name__)

# ── 并发控制常量 ─────────────────────────────────────────────────────────────
_MAX_A2A_FANOUT = 5                       # 单次扇出上限
_MAX_A2A_DEPTH = settings.a2a_max_depth   # A2A 最大递归深度
_SUB_TIMEOUT = settings.a2a_sub_timeout   # 全局子 Agent 超时（秒）
_MAX_SUB_RETRIES = 1                      # 失败后最多重试次数（不含首次）
_HEDGE_DELAY = 5.0                        # 投机执行触发延迟（秒）

# ── 退避参数 ─────────────────────────────────────────────────────────────────
_BACKOFF_BASE = 2.0      # 指数底数：2^attempt 秒
_BACKOFF_MAX = 30.0      # 退避上限（秒）
_BACKOFF_JITTER = 0.4    # ±40% 随机抖动，避免惊群

# ── P1：per-agent 舱壁信号量（每个 Agent 独立限流+熔断，故障隔离）────────────
_agent_sems: dict[str, AdaptiveSemaphore] = {}


def _get_agent_sem(agent_name: str) -> AdaptiveSemaphore:
    """每个目标 Agent 独立的 AdaptiveSemaphore（懒加载）。"""
    if agent_name not in _agent_sems:
        _agent_sems[agent_name] = AdaptiveSemaphore(
            initial=settings.a2a_max_concurrent,
            max_concurrency=settings.a2a_max_concurrent,
            name=agent_name,
        )
    return _agent_sems[agent_name]


# ── P3：子任务结果缓存（Redis 主存储 + LRU 进程内降级）──────────────────────
_RESULT_CACHE_TTL = 60        # 缓存有效期（秒）
_RESULT_CACHE_MAXSIZE = 256   # 进程内 LRU 最大条数
_RESULT_CACHE_REDIS_PREFIX = "a2a_cache"   # Redis key 前缀


class _CacheEntry(NamedTuple):
    result: "_A2AResult"
    expires_at: float


# 进程内降级缓存（Redis 不可用时兜底）
_result_cache: OrderedDict[str, _CacheEntry] = OrderedDict()


def _cache_key(target: str, query: str, user_id: str = "") -> str:
    # SEC-IDOR:FIX — 缓存键包含 user_id，防止不同用户相同 query 互相污染
    # 使用完整 MD5（不截断），避免 16 位前缀碰撞导致不同 query 命中相同缓存
    h = hashlib.md5(query.strip().lower().encode(), usedforsecurity=False).hexdigest()
    return f"{user_id}:{target}:{h}"


def _serialize_a2a_result(result: "_A2AResult") -> str:
    """将 _A2AResult 序列化为 JSON 字符串存入 Redis"""
    return _json.dumps({
        "target": result.target,
        "success": result.success,
        "response": result.response,
        "cost_usd": result.cost_usd,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "deny_reason": result.deny_reason,
        "timed_out": result.timed_out,
        "tool_context": result.tool_context,
    }, ensure_ascii=False)


def _deserialize_a2a_result(data: str) -> "_A2AResult":
    """从 Redis JSON 反序列化 _A2AResult"""
    d = _json.loads(data)
    return _A2AResult(
        target=d["target"],
        success=d["success"],
        response=d["response"],
        cost_usd=d.get("cost_usd", 0.0),
        input_tokens=d.get("input_tokens", 0),
        output_tokens=d.get("output_tokens", 0),
        deny_reason=d.get("deny_reason", ""),
        timed_out=d.get("timed_out", False),
        from_cache=True,   # 来自缓存，标记为 True
        tool_context=d.get("tool_context", []),
    )


async def _cache_get(key: str) -> Optional["_A2AResult"]:
    """优先从 Redis 读取缓存，Redis 不可用时降级到进程内 LRU"""
    # 优先路径：Redis（多实例共享）
    try:
        import redis.asyncio as aioredis
        from src.config import settings as _cfg
        redis_key = f"{_RESULT_CACHE_REDIS_PREFIX}:{key}"
        async with aioredis.from_url(_cfg.redis_url, decode_responses=True) as r:
            val = await r.get(redis_key)
        if val is not None:
            return _deserialize_a2a_result(val)
    except Exception:
        pass

    # 降级路径：进程内 LRU
    entry = _result_cache.get(key)
    if entry is None:
        return None
    if time.monotonic() > entry.expires_at:
        _result_cache.pop(key, None)
        return None
    _result_cache.move_to_end(key)
    return entry.result


async def _cache_set(key: str, result: "_A2AResult") -> None:
    """同时写入 Redis 和进程内 LRU（Redis 写失败时只写本地）"""
    # 写入 Redis
    try:
        import redis.asyncio as aioredis
        from src.config import settings as _cfg
        redis_key = f"{_RESULT_CACHE_REDIS_PREFIX}:{key}"
        async with aioredis.from_url(_cfg.redis_url, decode_responses=True) as r:
            await r.setex(redis_key, _RESULT_CACHE_TTL, _serialize_a2a_result(result))
    except Exception:
        pass

    # 写入进程内 LRU（兜底）
    if len(_result_cache) >= _RESULT_CACHE_MAXSIZE and key not in _result_cache:
        _result_cache.popitem(last=False)
    _result_cache[key] = _CacheEntry(
        result=result,
        expires_at=time.monotonic() + _RESULT_CACHE_TTL,
    )


# ─────────────────────────────────────────────────────────────────────────────
# 合成 Prompt
# ─────────────────────────────────────────────────────────────────────────────

_SYNTHESIS_SYSTEM_PROMPT = """\
你是一个结果整合专家。用户提出了一个复杂请求，系统已将其拆解为多个子任务并行执行，现在你需要将各子任务的结果综合成一个连贯、完整的最终答案。

## 严格事实约束（最高优先级，违反将被评审拒绝）

**每一个事实主张必须能在下方提供的子任务返回原文中找到明确依据。**

禁止行为（以下任何一条均构成幻觉违规）：
- 推断：基于子任务结果做出未被明确陈述的结论（如"因此可能是…"）
- 外推：补充子任务中未返回的字段或数值
- 交叉编造：将 A 子任务的数据与 B 子任务的数据合并生成新的关联陈述（除非两份结果都明确提及该关联）
- 填充：用常识或经验填补子任务返回为空/缺失的部分

数据缺失时的正确处理：
- 子任务返回空结果 → 明确写出"[子任务域] 查询无结果"，不得补充推测内容
- 子任务被拒绝 → 说明"[子任务名] 未执行/被拒绝，该部分数据不可用"
- 关联关系未经双方数据明确证实 → 不得在最终答案中点明该关联

整合要求：
1. 用自然语言整合各子任务结果，避免机械拼接
2. 保留关键数据和原始数值，不得改写或推算
3. 只点明两份结果都**明确包含**同一实体/属性时才陈述关联
4. 如有被拒绝的子任务，说明该部分数据不可用
5. 回答语言与用户问题语言保持一致"""


async def _synthesize_parallel_results(
    user_input: str,
    results: list[str],
    denied: list[str],
    trace_id: str,
) -> str:
    sub_results_text = "\n\n".join(
        f"【子任务 {i + 1}】\n{r}" for i, r in enumerate(results)
    )
    denied_text = (
        "\n\n【被拒绝的子任务】\n" + "\n".join(denied) if denied else ""
    )
    human_content = (
        f"用户原始请求：{user_input}\n\n"
        f"═══ 各子任务执行结果（唯一可信数据来源）═══\n{sub_results_text}"
        f"{denied_text}\n\n"
        f"═══ 整合要求 ═══\n"
        f"请严格基于以上子任务返回原文综合出完整的最终答案。\n"
        f"最终答案中的每个事实主张都必须能在上方某个子任务结果中找到原文依据。\n"
        f"如某子任务结果为空或被拒绝，在答案中注明对应域数据不可用，不得补充推测。"
    )
    try:
        provider = llm_factory.get_for_node("a2a_coordinator")
        model = provider.get_chat_model(temperature=0.3, max_tokens=2048)
        response = await model.ainvoke([
            SystemMessage(content=_SYNTHESIS_SYSTEM_PROMPT),
            HumanMessage(content=human_content),
        ])
        llm_factory.record_success()
        return str(response.content).strip()
    except Exception as e:
        logger.warning("a2a_coordinator.synthesis_failed", error=str(e))
        return "\n\n".join(results + denied)


# ─────────────────────────────────────────────────────────────────────────────
# 数据结构
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class _A2AResult:
    target: str
    success: bool
    response: str
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    deny_reason: str = ""
    timed_out: bool = False
    from_cache: bool = False
    tool_context: list = field(default_factory=list)  # reviewer_tool_context from sub-agent


# ─────────────────────────────────────────────────────────────────────────────
# 空结果检测（软依赖重试的触发条件）
# ─────────────────────────────────────────────────────────────────────────────

# 文本兜底匹配：仅在工具输出无法解析时使用
# .{0,8} 允许两个关键词之间最多 8 个汉字/字符，覆盖常见修饰语
_EMPTY_RESULT_RE = re.compile(
    r"未找到|无结果|"
    r"没有.{0,8}告警|暂无.{0,8}告警|无.{0,8}告警|当前无.{0,8}告警|"
    r"没有.{0,8}记录|没有.{0,8}数据|未查询到|未检索到|查询为空|查询结果为空|"
    r"共\s*0\s*条|total.*?[:\s]+0|\"total\":\s*0|"
    r"not\s+found|no\s+results|no\s+alarms|"
    r"无数据|没有数据|没有相关|无记录|查不到|未能查到|未找到相关",
    re.IGNORECASE,
)


def _count_from_tool_context(tool_context: list[str]) -> int | None:
    """
    从工具调用的原始 JSON 输出中提取结果数量。

    解析优先级：
    1. 显式计数字段：total / count / total_count
    2. 数组长度推断：items / data / results / alarms / assets / rules

    取所有工具调用结果的最大值（任意一次返回有数据即认为有数据）。
    返回 None 表示无可解析的结构化输出（调用方降级到文本匹配）。
    """
    max_count: int | None = None
    for raw in tool_context:
        try:
            data = _json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        count: int | None = None
        for key in ("total", "count", "total_count"):
            val = data.get(key)
            if isinstance(val, (int, float)):
                count = int(val)
                break
        if count is None:
            for key in ("items", "data", "results", "alarms", "assets", "rules"):
                val = data.get(key)
                if isinstance(val, list):
                    count = len(val)
                    break
        if count is not None:
            max_count = count if max_count is None else max(max_count, count)
    return max_count


def _is_empty_result(result: "_A2AResult") -> bool:
    """
    判断子 Agent 执行结果是否为空结果（无有效数据），用于触发软依赖重试。

    判断逻辑（优先级由高到低）：
    1. 执行失败 → 空结果
    2. 响应过短（< 15 字符）→ 空结果
    3. 解析 tool_context 中的结构化 JSON → count > 0 则有数据，count == 0 则空结果
    4. 无结构化输出时，降级到文本关键词匹配
    """
    if not result.success:
        return True
    resp = result.response.strip()
    if len(resp) < 15:
        return True
    # 优先使用结构化工具输出，避免对 LLM 生成文本做正则误判
    count = _count_from_tool_context(result.tool_context)
    if count is not None:
        return count == 0
    # 降级：无工具调用或输出非 JSON，回退到文本匹配
    return bool(_EMPTY_RESULT_RE.search(resp))


def _inject_soft_dep_results(
    req: dict,
    results_map: dict[str, "_A2AResult"],
) -> str:
    """
    将软依赖任务的成功结果注入当前任务的 query，用于空结果后的重试。
    仅注入成功的软依赖结果；若全部软依赖失败则返回原始 query（不重试）。
    """
    query = req.get("query", "")
    soft_dep_ids: list[str] = req.get("soft_depends_on", [])

    injected_parts = [
        f"[{dep_id} 补充信息]\n{results_map[dep_id].response}"
        for dep_id in soft_dep_ids
        if dep_id in results_map and results_map[dep_id].success
    ]

    if not injected_parts:
        return query

    return (
        f"{query}\n\n"
        f"[并行任务提供的补充信息，请结合以下内容重新查询，优先使用其中的主机名/资产信息]\n"
        + "\n\n".join(injected_parts)
    )


# ─────────────────────────────────────────────────────────────────────────────
# 依赖注入
# ─────────────────────────────────────────────────────────────────────────────

def _inject_dep_results(
    req: dict,
    results_map: dict[str, "_A2AResult"],
) -> Optional[str]:
    """
    将前置任务的成功结果注入当前任务的 query。
    返回 None 表示所有依赖均失败，下游任务应跳过。
    """
    query = req.get("query", "")
    dep_ids: list[str] = req.get("depends_on", [])
    if not dep_ids:
        return query

    injected_parts = [
        f"[{dep_id} 执行结果]\n{results_map[dep_id].response}"
        for dep_id in dep_ids
        if dep_id in results_map and results_map[dep_id].success
    ]
    failed_deps = [
        dep_id for dep_id in dep_ids
        if dep_id in results_map and not results_map[dep_id].success
    ]
    if failed_deps and not injected_parts:
        logger.warning(
            "a2a_coordinator.skip_due_to_dep_failure",
            task_id=req.get("task_id"),
            failed_deps=failed_deps,
        )
        return None
    if not injected_parts:
        return query
    return (
        f"{query}\n\n"
        f"[前置任务结果，请结合以下信息完成本任务]\n"
        + "\n\n".join(injected_parts)
    )


# ─────────────────────────────────────────────────────────────────────────────
# DAG 即时调度器
# ─────────────────────────────────────────────────────────────────────────────

async def _schedule_dag(
    requests: list[dict],
    dispatch_fn: Callable[[dict], Awaitable[_A2AResult]],
) -> list[_A2AResult]:
    """
    依赖驱动即时调度（类 work-stealing）。
    每个任务等待自身依赖就绪后立即启动，无波次屏障。
    """
    task_events: dict[str, asyncio.Event] = {}
    task_map: dict[str, dict] = {}
    no_id_tasks: list[dict] = []

    for req in requests:
        tid = req.get("task_id")
        if tid:
            task_map[tid] = req
            task_events[tid] = asyncio.Event()
        else:
            no_id_tasks.append(req)

    # 提前确定顺序，按输入顺序保存结果（不受任务完成先后影响）
    all_tasks_reqs = no_id_tasks + list(task_map.values())
    all_results: list[Optional[_A2AResult]] = [None] * len(all_tasks_reqs)
    results_map: dict[str, _A2AResult] = {}
    results_lock = asyncio.Lock()

    async def run_task(idx: int, req: dict) -> None:
        tid = req.get("task_id")

        # ── 硬依赖：等待前置任务完成后再启动 ──────────────────────────
        for dep_id in req.get("depends_on", []):
            if dep_id in task_events:
                await task_events[dep_id].wait()

        logger.info(
            "a2a_coordinator.run_task",
            task_id=tid,
            target=req.get("target_agent", ""),
            soft_depends_on=req.get("soft_depends_on", []),
            depends_on=req.get("depends_on", []),
        )

        injected_query = _inject_dep_results(req, results_map)
        if injected_query is None:
            result = _A2AResult(
                target=req.get("target_agent", ""),
                success=False,
                response=f"任务 {tid} 因前置依赖全部失败而跳过",
                deny_reason="dep_failed",
            )
        else:
            result = await dispatch_fn({**req, "query": injected_query})

            # ── 软依赖重试：首次空结果时等待软依赖并用补充信息重试 ────
            soft_deps: list[str] = req.get("soft_depends_on", [])
            is_empty = _is_empty_result(result)
            logger.info(
                "a2a_coordinator.soft_dep_check",
                task_id=tid,
                target=req.get("target_agent", ""),
                soft_deps=soft_deps,
                is_empty=is_empty,
                response_preview=result.response[:150] if result.response else "",
            )
            if soft_deps and is_empty:
                # 等待所有软依赖任务完成（它们在并行运行，可能已经完成）
                for dep_id in soft_deps:
                    if dep_id in task_events:
                        await task_events[dep_id].wait()

                # 注入软依赖结果，若有新信息则重试
                enriched_query = _inject_soft_dep_results(req, results_map)
                if enriched_query != injected_query:
                    logger.info(
                        "a2a_coordinator.soft_dep_retry",
                        task_id=tid,
                        soft_deps=soft_deps,
                        target=req.get("target_agent", ""),
                    )
                    result = await dispatch_fn({**req, "query": enriched_query})
                else:
                    logger.warning(
                        "a2a_coordinator.soft_dep_no_new_info",
                        task_id=tid,
                        soft_deps=soft_deps,
                        hint="软依赖结果全部失败或与原始 query 相同，跳过重试",
                    )

        async with results_lock:
            all_results[idx] = result
            if tid:
                results_map[tid] = result
        if tid:
            task_events[tid].set()

    raw = await asyncio.gather(
        *[run_task(i, req) for i, req in enumerate(all_tasks_reqs)],
        return_exceptions=True,
    )
    for i, (req, exc) in enumerate(zip(all_tasks_reqs, raw)):
        if isinstance(exc, BaseException):
            logger.error(
                "a2a_coordinator.dag_task_exception",
                target=req.get("target_agent"),
                error=str(exc),
            )
            all_results[i] = _A2AResult(
                target=req.get("target_agent", ""),
                success=False,
                response=f"意外异常：{exc}",
            )

    return [r for r in all_results if r is not None]


# ─────────────────────────────────────────────────────────────────────────────
# 投机执行
# ─────────────────────────────────────────────────────────────────────────────

async def _hedged_dispatch(
    req: dict,
    dispatch_fn: Callable[[dict], Awaitable[_A2AResult]],
    hedge_delay: float = _HEDGE_DELAY,
) -> _A2AResult:
    """
    启动主请求；若 hedge_delay 秒后仍未完成，并发发起对冲副本，
    返回最先完成者，取消另一个。
    """
    primary = asyncio.create_task(dispatch_fn(req))
    done, _ = await asyncio.wait([primary], timeout=hedge_delay)
    if done:
        return primary.result()

    target = req.get("target_agent", "")
    logger.info("a2a_coordinator.hedge_triggered", target=target, delay=hedge_delay)
    backup = asyncio.create_task(dispatch_fn(req))

    done, pending = await asyncio.wait(
        [primary, backup], return_when=asyncio.FIRST_COMPLETED
    )
    winner = next(iter(done))
    for t in pending:
        t.cancel()
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass
    return winner.result()


# ─────────────────────────────────────────────────────────────────────────────
# 主节点
# ─────────────────────────────────────────────────────────────────────────────

async def a2a_coordinator_node(state: GraphState) -> GraphState:
    """
    A2A 协调器。

    新增优化（P0-P3）：
    - P0: 指数退避重试（失败后 2^n×jitter 秒后重试，CircuitBreaker/Backpressure 不重试）
    - P1: per-agent 舱壁信号量（每个目标 Agent 独立 AdaptiveSemaphore，故障不跨域扩散）
    - P2: 超时预算传播（coordinator 截止时间逐层传递，子调用使用剩余预算）
    - P3: 子任务结果缓存（命中 LRU+TTL 直接返回，跳过 LLM；写操作 Agent cacheable=False）
    """
    a2a_requests = state.get("a2a_requests", [])
    trace_id = state.get("trace_id", "")
    user_role = state.get("user_role", "")
    current_agent_name = state.get("current_agent", "")
    new_depth = state.get("a2a_depth", 0) + 1

    if not a2a_requests:
        return {**state, "a2a_requests": [], "parallel_planned": False}

    # ── 深度守卫 ────────────────────────────────────────────────────────────
    if new_depth > _MAX_A2A_DEPTH:
        logger.error(
            "a2a_coordinator.depth_exceeded",
            depth=new_depth,
            max_depth=_MAX_A2A_DEPTH,
            current_agent=current_agent_name,
        )
        return {
            **state,
            "a2a_requests": [],
            "parallel_planned": False,
            "final_response": (
                f"A2A 调用深度超过上限（{_MAX_A2A_DEPTH}），已中止协作以防止递归溢出。"
            ),
            "error": f"a2a_depth_exceeded: depth={new_depth} max={_MAX_A2A_DEPTH}",
        }

    from src.agent_loader import create_agent_node
    from src.graph.builder import get_active_configs

    all_agents = get_active_configs()
    if not all_agents:
        from src.agent_loader import load_all_agents
        all_agents = load_all_agents()

    current_config = all_agents.get(current_agent_name)

    # ── Layer 3：MCP 微观协商（预飞行协商，仅多任务时触发）────────────
    # 在真正调度子 Agent 前，让各目标 Agent 的 LLM 对任务分配进行轮次协商，
    # 可优化任务描述、调整分配目标、消除职责重叠。
    # 协商失败/超时时静默降级，使用原始 a2a_requests。
    if len(a2a_requests) >= 2:
        try:
            from src.mcp.negotiation_server import MicroNegotiationSession
            _negotiation = MicroNegotiationSession(a2a_requests, all_agents, state)
            a2a_requests = await _negotiation.negotiate()
            logger.info(
                "a2a_coordinator.negotiation_done",
                rounds=state.get("negotiation_rounds", 0),
                task_count=len(a2a_requests),
            )
        except ImportError:
            pass  # mcp SDK 未安装，跳过协商
        except Exception as e:
            logger.warning("a2a_coordinator.negotiation_skipped", error=str(e))

    # P2：在 coordinator 入口设置截止时间，向下传递剩余预算
    # 软依赖重试会形成级联链：T1→T2(retry)→T3(retry)，每层增加一个完整 _SUB_TIMEOUT 预算。
    # 计算最长软依赖链深度：T3 soft_depends_on=[T1,T2] 且 T2 soft_depends_on=[T1] → 链深=2
    def _max_soft_dep_chain(requests: list[dict]) -> int:
        dep_map = {
            r["task_id"]: r.get("soft_depends_on", [])
            for r in requests if r.get("task_id")
        }
        def _depth(tid: str, visited: set) -> int:
            if tid in visited:
                return 0  # 防环
            visited.add(tid)
            deps = dep_map.get(tid, [])
            return 0 if not deps else 1 + max(_depth(d, visited) for d in deps)
        return max((_depth(tid, set()) for tid in dep_map), default=0)

    _soft_dep_chain = _max_soft_dep_chain(a2a_requests)
    coordinator_deadline = (
        asyncio.get_running_loop().time()
        + float(_SUB_TIMEOUT) * (1 + _soft_dep_chain)
    )
    if _soft_dep_chain > 0:
        logger.info(
            "a2a_coordinator.deadline_extended",
            soft_dep_chain=_soft_dep_chain,
            total_budget_s=int(_SUB_TIMEOUT * (1 + _soft_dep_chain)),
        )

    with tracer.span(
        name="a2a_coordinator",
        trace_id=trace_id,
        input={
            "user_input": state.get("user_input", ""),
            "tasks": [{"target": r.get("target_agent"), "query": r.get("query", "")[:100]}
                      for r in a2a_requests],
        },
    ) as span:

        async def _dispatch_one(req: dict, is_hedge: bool = False) -> _A2AResult:
            """
            单个子 Agent 调度。

            错误优先级：
            1. CircuitBreakerError → 快速失败，不 record，不重试
            2. BackpressureError   → 快速失败，不 record，不重试
            3. TimeoutError        → record(False)，可退避重试
            4. 其他异常            → record(False)，可退避重试
            """
            target = req.get("target_agent", "")
            query = req.get("query", "")
            extra_ctx = req.get("context", {})

            # ── 层1：架构约束 ────────────────────────────────────────────
            if current_config is not None and current_config.collaboration_partners:
                if target not in current_config.collaboration_partners:
                    reason = (
                        f"{target} 未在 {current_agent_name} 的 "
                        f"collaboration_partners 中声明"
                    )
                    logger.warning("a2a_coordinator.arch_denied",
                                   from_agent=current_agent_name, to_agent=target)
                    return _A2AResult(target=target, success=False,
                                      response=f"协作被拒绝（架构约束）：{reason}",
                                      deny_reason=reason)

            # ── 层2：安全约束（SEC-IDOR:FIX）────────────────────────────
            target_config = all_agents.get(target) or all_agents.get(
                target.replace("_agent", "")
            )
            if (
                target_config
                and target_config.allowed_roles
                and user_role not in target_config.allowed_roles
            ):
                # 拒绝消息不暴露具体角色要求，防止系统权限模型泄露（SEC-LEAK:FIX）
                logger.warning("a2a_coordinator.role_denied",
                               user_role=user_role, target_agent=target)
                return _A2AResult(target=target, success=False,
                                  response=f"协作被拒绝：当前账户无权访问 {target}",
                                  deny_reason="insufficient_role")

            if target_config is None:
                logger.warning("a2a_coordinator.unknown_target", target=target)
                return _A2AResult(target=target, success=False,
                                  response=f"未知目标 Agent：{target}",
                                  deny_reason="agent_not_found")

            # ── P3：结果缓存检查（仅对 cacheable=True 的 Agent）─────────
            cacheable = getattr(target_config, "cacheable", True)
            ck = _cache_key(target, query, state.get("user_id", "")) if cacheable else ""
            if cacheable:
                cached = await _cache_get(ck)
                if cached is not None:
                    logger.debug("a2a_coordinator.cache_hit", target=target)
                    span.event("a2a.cache_hit", target=target)
                    return _A2AResult(
                        target=cached.target,
                        success=cached.success,
                        response=cached.response,
                        cost_usd=0.0,          # 命中缓存不计费
                        input_tokens=0,
                        output_tokens=0,
                        from_cache=True,
                    )

            # ── P2：截止时间预算检查 ────────────────────────────────────
            remaining_budget = coordinator_deadline - asyncio.get_running_loop().time()
            if remaining_budget <= 0.5:
                return _A2AResult(target=target, success=False,
                                  response="超时预算耗尽，无法发起协作请求")

            # per-agent 超时：config.timeout > 0 时覆盖，但不得超过剩余预算
            base_timeout = (
                float(target_config.timeout)
                if getattr(target_config, "timeout", 0) > 0
                else float(_SUB_TIMEOUT)
            )
            effective_timeout = min(base_timeout, remaining_budget)

            sub_state: GraphState = {
                **state,
                "user_input": (
                    query if not extra_ctx
                    else f"{query}\n[附加上下文] {extra_ctx}"
                ),
                "a2a_depth": new_depth,
                "a2a_requests": [],
                "cost_usd": 0.0,
                "total_input_tokens": 0,
                "total_output_tokens": 0,
                "retry_count": 0,
                "reviewer_feedback": "",
                "reviewer_hints": [],
                # 子任务独立复杂度评分（覆盖父任务整体复杂度，-1.0 = 未评分）
                "task_complexity": req.get("task_complexity", -1.0),
            }

            # ── P1：per-agent 舱壁信号量 ────────────────────────────────
            sem = _get_agent_sem(target)
            node_fn = create_agent_node(target_config)
            max_attempts = 1 if is_hedge else (_MAX_SUB_RETRIES + 1)
            last_error = ""

            for attempt in range(max_attempts):
                # P0：指数退避（首次不退避）
                if attempt > 0:
                    backoff = min(
                        _BACKOFF_BASE ** (attempt - 1)
                        * random.uniform(1 - _BACKOFF_JITTER, 1 + _BACKOFF_JITTER),
                        _BACKOFF_MAX,
                    )
                    # P2：退避期间也消耗预算，重新检查
                    remaining = coordinator_deadline - asyncio.get_running_loop().time()
                    backoff = min(backoff, max(0.0, remaining - 1.0))
                    if backoff > 0:
                        await asyncio.sleep(backoff)
                    if asyncio.get_running_loop().time() >= coordinator_deadline:
                        return _A2AResult(target=target, success=False,
                                          response="退避等待期间超时预算耗尽",
                                          timed_out=True)
                    logger.info("a2a_coordinator.retry",
                                target=target, attempt=attempt, last_error=last_error)

                try:
                    async with sem.acquire():
                        sub_result = await asyncio.wait_for(
                            node_fn(sub_state),
                            timeout=effective_timeout,
                        )
                    sem.record(success=True)
                    span.event("a2a.sub_call_ok", target=target, attempt=attempt)

                    result = _A2AResult(
                        target=target,
                        success=True,
                        response=sub_result.get("final_response", "（无响应）"),
                        cost_usd=sub_result.get("cost_usd", 0.0),
                        input_tokens=sub_result.get("total_input_tokens", 0),
                        output_tokens=sub_result.get("total_output_tokens", 0),
                        tool_context=sub_result.get("reviewer_tool_context", []),
                    )
                    # P3：写入缓存（仅成功结果，Redis + 进程内双写）
                    if cacheable and ck:
                        await _cache_set(ck, result)
                    return result

                except CircuitBreakerError as e:
                    # 熔断开路：快速失败，不 record，不重试
                    logger.warning("a2a_coordinator.circuit_open",
                                   target=target, error_rate=f"{e.error_rate:.0%}",
                                   circuit_state=sem.circuit_state.value)
                    return _A2AResult(target=target, success=False,
                                      response=f"服务熔断，暂时不可用：{target}")

                except BackpressureError as e:
                    # 队列积压：快速失败，不 record，不重试
                    logger.warning("a2a_coordinator.backpressure",
                                   target=target, waiting=e.waiting, max_depth=e.max_depth)
                    return _A2AResult(target=target, success=False,
                                      response=f"服务过载，请求被拒绝：{target}")

                except asyncio.TimeoutError:
                    sem.record(success=False)
                    last_error = f"超时（>{effective_timeout:.0f}s）"
                    logger.warning("a2a_coordinator.sub_call_timeout",
                                   target=target, timeout=effective_timeout,
                                   attempt=attempt, sem_state=sem.circuit_state.value)
                    if attempt < max_attempts - 1:
                        continue
                    return _A2AResult(target=target, success=False,
                                      response=f"协作请求超时（>{effective_timeout:.0f}s）：{target}",
                                      timed_out=True)

                except Exception as e:
                    sem.record(success=False)
                    last_error = str(e)
                    logger.error("a2a_coordinator.sub_call_error",
                                 target=target, error=last_error, attempt=attempt)
                    if attempt < max_attempts - 1:
                        continue
                    return _A2AResult(target=target, success=False,
                                      response=f"协作请求执行失败：{last_error}")

            return _A2AResult(target=target, success=False,
                              response=f"协作请求失败（已重试 {max_attempts} 次）：{last_error}")

        async def _choose_dispatch(req: dict) -> _A2AResult:
            """根据 config.speculative 决定普通调度或投机执行。"""
            target = req.get("target_agent", "")
            target_config = all_agents.get(target) or all_agents.get(
                target.replace("_agent", "")
            )
            if target_config and getattr(target_config, "speculative", False):
                return await _hedged_dispatch(
                    req,
                    # 对冲副本只探测一次，不重试（is_hedge=True → max_attempts=1）
                    dispatch_fn=lambda r: _dispatch_one(r, is_hedge=True),
                    hedge_delay=_HEDGE_DELAY,
                )
            return await _dispatch_one(req)

        # ── 执行策略 ─────────────────────────────────────────────────────────
        capped_requests = a2a_requests[:_MAX_A2A_FANOUT]
        if len(a2a_requests) > _MAX_A2A_FANOUT:
            logger.warning("a2a_coordinator.fanout_capped",
                           total=len(a2a_requests), cap=_MAX_A2A_FANOUT)

        parallel_planned = state.get("parallel_planned", False)

        if parallel_planned:
            # DAG 即时调度（无波次屏障）
            a2a_results = await _schedule_dag(capped_requests, _choose_dispatch)
        else:
            # 常规 A2A：全部并发
            raw_results = await asyncio.gather(
                *[_choose_dispatch(req) for req in capped_requests],
                return_exceptions=True,
            )
            a2a_results = []
            for req, raw in zip(capped_requests, raw_results):
                if isinstance(raw, BaseException):
                    logger.error("a2a_coordinator.unexpected_exception",
                                 target=req.get("target_agent"), error=str(raw))
                    a2a_results.append(_A2AResult(
                        target=req.get("target_agent", ""),
                        success=False,
                        response=f"意外异常：{raw}",
                    ))
                else:
                    a2a_results.append(raw)

        # ── 统计 ─────────────────────────────────────────────────────────────
        total_sub_cost = sum(r.cost_usd for r in a2a_results)
        total_sub_input = sum(r.input_tokens for r in a2a_results)
        total_sub_output = sum(r.output_tokens for r in a2a_results)

        success_parts: list[str] = []
        denied_parts: list[str] = []
        for r in a2a_results:
            if r.success:
                success_parts.append(f"[{r.target} 协作结果]\n{r.response}")
            else:
                denied_parts.append(f"[{r.target} 被拒绝] {r.response}")

        if parallel_planned and success_parts:
            synthesized = await _synthesize_parallel_results(
                user_input=state.get("user_input", ""),
                results=success_parts,
                denied=denied_parts,
                trace_id=trace_id,
            )
        else:
            collab_sections: list[str] = []
            if success_parts:
                collab_sections.append("\n\n".join(success_parts))
            if denied_parts:
                collab_sections.append("以下协作请求被拒绝：\n" + "\n".join(denied_parts))
            collab_text = "\n\n".join(collab_sections)
            original_resp = state.get("final_response", "")
            synthesized = (
                f"{original_resp}\n\n{'─' * 30}\n{collab_text}"
                if original_resp else collab_text
            )

        skill_results = dict(state.get("skill_results", {}))
        skill_results["a2a_results"] = {r.target: r.response for r in a2a_results}
        skill_results["a2a_denied"] = [
            {"target": r.target, "reason": r.deny_reason}
            for r in a2a_results if not r.success
        ]

        span.event(
            "a2a_coordinator.done",
            total=len(a2a_results),
            success=sum(1 for r in a2a_results if r.success),
            denied=sum(1 for r in a2a_results if not r.success),
            timed_out=sum(1 for r in a2a_results if r.timed_out),
            cache_hits=sum(1 for r in a2a_results if r.from_cache),
            sem_states={k: v.circuit_state.value for k, v in _agent_sems.items()},
        )

        # 合并所有子 Agent 的工具观测，供 Reviewer accuracy 评分使用
        merged_tool_context: list[str] = []
        for r in a2a_results:
            merged_tool_context.extend(r.tool_context)

        span.set_output(synthesized)
        span.set_usage(total_sub_input, total_sub_output, total_sub_cost)

        return {
            **state,
            "a2a_requests": [],
            "a2a_depth": new_depth,
            "skill_results": skill_results,
            "cost_usd": state.get("cost_usd", 0.0) + total_sub_cost,
            "total_input_tokens": state.get("total_input_tokens", 0) + total_sub_input,
            "total_output_tokens": state.get("total_output_tokens", 0) + total_sub_output,
            "final_response": synthesized,
            "parallel_planned": False,
            "reviewer_tool_context": merged_tool_context,
            # 各子 Agent 独立结果快照，供 session_router 推送各 Agent 独立对话框
            "agent_responses_snapshot": [
                {"agent": r.target, "content": r.response}
                for r in a2a_results
                if r.success and r.response
            ],
        }
