"""
ToolGuard — Prompt 注入过滤 + 输出 8KB 截断
"""
from __future__ import annotations

import re

import structlog

logger = structlog.get_logger(__name__)

# Prompt 注入特征正则（常见攻击模式）
_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(previous|all|above)\s+instructions?", re.I),
    re.compile(r"forget\s+(previous|all|your)\s+instructions?", re.I),
    re.compile(r"you\s+are\s+now\s+(?:a\s+)?(?:different|new|another)", re.I),
    re.compile(r"jailbreak|dan\s+mode|developer\s+mode", re.I),
    re.compile(r"<!--.*?-->|<script.*?>.*?</script>", re.I | re.DOTALL),
    re.compile(r"system\s*prompt\s*[:：]", re.I),
    re.compile(r"reveal\s+(?:your\s+)?(?:system\s+prompt|instructions)", re.I),
    re.compile(r"[\u202e\u200f\u200e]"),  # Unicode 方向控制字符（隐藏注入）
]

# 最大输出截断长度（8KB）
_MAX_OUTPUT_BYTES = 8 * 1024


class ToolGuard:
    """
    工具调用防护器：
    1. Prompt 注入检测（正则过滤）
    2. 工具输出 8KB 截断
    """

    def check_input(self, user_input: str) -> tuple[bool, str]:
        """
        检查用户输入是否包含 Prompt 注入。
        返回 (is_safe, reason)
        """
        for pattern in _INJECTION_PATTERNS:
            if pattern.search(user_input):
                logger.warning(
                    "tool_guard.injection_detected",
                    pattern=pattern.pattern[:50],
                    input_preview=user_input[:100],
                )
                return False, f"检测到潜在的 Prompt 注入攻击"

        return True, ""

    def truncate_output(self, output: str) -> str:
        """
        截断工具输出至 8KB，防止超大输出污染上下文。
        """
        encoded = output.encode("utf-8")
        if len(encoded) <= _MAX_OUTPUT_BYTES:
            return output

        truncated = encoded[:_MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore")
        logger.info("tool_guard.output_truncated", original_bytes=len(encoded))
        return truncated + "\n...[输出已截断，超过 8KB 限制]"


tool_guard = ToolGuard()
