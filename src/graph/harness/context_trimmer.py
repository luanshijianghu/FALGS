"""
上下文裁剪器 — 基于当前消息实际 Token 数的三级裁剪 + 记忆预算分配

改动说明（相比旧版）：
1. trim_messages 改用消息的实际字符估算 Token，而非累计会话 Token 总量
   — 旧版用 total_input_tokens（会话累计值）作为阈值判断，不反映当前 prompt 实际大小
2. trim_messages 接受 context_window 参数（来自 provider.context_window）
   — 不同模型上下文窗口不同：Claude 200k、GPT-4o 128k
3. 新增 fit_memory_to_budget：按 Token 预算分配记忆条数，替代固定条数截断
   — 旧版固定注入 max_memory_context 条，不感知实际大小
4. count_tokens 公开导出，供 agent_loader 估算基础消息大小
5. tiktoken 优先：若已安装则使用 cl100k_base 精确计数，未安装则退回字符估算
   — 中文约 1.5 字符/Token，英文约 4 字符/Token，混合文本用字符估算偏差较大
"""
from __future__ import annotations

import re

import structlog
from langchain_core.messages import BaseMessage, SystemMessage, ToolMessage

logger = structlog.get_logger(__name__)

# 兜底估算系数（tiktoken 不可用时使用）
_CHARS_PER_TOKEN = 4
_TRIM_THRESHOLD = 0.8

# 尝试加载 tiktoken（精确 Token 计数）
try:
    import tiktoken as _tiktoken
    _enc = _tiktoken.get_encoding("cl100k_base")  # GPT-4 / Claude 兼容编码

    def _count_text_tokens(text: str) -> int:
        return len(_enc.encode(text, disallowed_special=()))

    logger.debug("context_trimmer.tiktoken_loaded")
except Exception:
    _enc = None

    def _count_text_tokens(text: str) -> int:  # type: ignore[misc]
        return max(1, len(text) // _CHARS_PER_TOKEN)


def count_tokens(messages: list[BaseMessage]) -> int:
    """计算消息列表的 Token 数（优先使用 tiktoken，不可用时退回字符估算）"""
    return max(1, sum(_count_text_tokens(str(m.content)) for m in messages))


def trim_messages(
    messages: list[BaseMessage],
    context_window: int,
    trim_threshold: float = _TRIM_THRESHOLD,
) -> list[BaseMessage]:
    """
    三级上下文裁剪，基于消息的实际 Token 估算（而非累计会话 Token）。

    context_window: 来自 provider.context_window（每个模型不同）
    trim_threshold: 使用率超过该阈值时开始裁剪，默认 0.8

    裁剪级别：
    - 第一级（≥ 0.80）：保留最近 20 条非系统消息
    - 第二级（≥ 0.90）：移除所有 ToolMessage，保留最近 10 条 Human/AI
    - 第三级（≥ 0.95）：强制截断至最近 5 条消息

    保留规则：
    - SystemMessage 始终保留（system_prompt / reviewer_feedback）
    - 最新的用户消息尽量保留（包含在保留的最近 N 条内）
    """
    actual_tokens = count_tokens(messages)
    usage_rate = actual_tokens / context_window

    if usage_rate < trim_threshold:
        return messages  # 无需裁剪

    logger.warning(
        "context_trimmer.triggered",
        usage_rate=f"{usage_rate:.2%}",
        actual_tokens=actual_tokens,
        context_window=context_window,
    )

    system_messages = [m for m in messages if isinstance(m, SystemMessage)]
    non_system = [m for m in messages if not isinstance(m, SystemMessage)]

    if usage_rate >= 0.95:
        # 第三级：只保留最近 5 条
        trimmed = system_messages + non_system[-5:]
        logger.warning("context_trimmer.level3", kept=len(trimmed), removed=len(non_system) - 5)
        return trimmed

    if usage_rate >= 0.90:
        # 第二级：移除工具调用消息，保留最近 10 条
        filtered = [m for m in non_system if not isinstance(m, ToolMessage)]
        trimmed = system_messages + filtered[-10:]
        logger.warning("context_trimmer.level2", kept=len(trimmed))
        return trimmed

    # 第一级：保留最近 20 条
    trimmed = system_messages + non_system[-20:]
    logger.info("context_trimmer.level1", kept=len(trimmed), removed=max(0, len(non_system) - 20))
    return trimmed


def fit_memory_to_budget(
    memory_context: list[dict],
    budget_tokens: int,
    max_items: int,
) -> list[dict]:
    """
    在 Token 预算内尽可能多地放入记忆条目。

    memory_context: 已按相似度排序，越靠前越相关，优先保留。
    budget_tokens:  允许用于记忆注入的最大 Token 数。
    max_items:      条数上限（来自 config.max_memory_context）。

    与旧版 memory_context[:max_memory_context] 的区别：
    - 旧版：固定取前 N 条，不管每条有多长，可能把上下文撑爆
    - 新版：在 Token 预算内尽量多放，超出预算的条目直接跳过
    """
    if budget_tokens <= 0:
        return []

    result: list[dict] = []
    used_tokens = 0

    for item in memory_context[:max_items]:
        content = item.get("content", "")
        item_tokens = _count_text_tokens(content)
        if used_tokens + item_tokens > budget_tokens:
            # 预算不足，跳过后续（后续条目相关性更低）
            break
        result.append(item)
        used_tokens += item_tokens

    skipped = len(memory_context[:max_items]) - len(result)
    if skipped > 0:
        logger.info(
            "context_trimmer.memory_budget_limited",
            fitted=len(result),
            skipped=skipped,
            budget_tokens=budget_tokens,
            used_tokens=used_tokens,
        )

    return result
