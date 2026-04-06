"""
主执行代理专属工具：write_to_master_memory

仅注入 is_system=True 的 Agent（master_agent），普通业务 Agent 不可用。
"""
from __future__ import annotations

from langchain_core.tools import tool


def create_master_memory_tool():
    """创建绑定到 system_agents/Memory.md 的写入工具。"""

    @tool
    async def write_to_master_memory(content: str, trigger: str = "系统判断") -> str:
        """将重要信息写入主执行代理的核心记忆（Memory.md）。

        在以下情况调用此工具：
        1. 用户明确要求记住某些内容（"帮我记住这个"/"存储到记忆中"/"记录下来"）
        2. 执行了系统配置变更，结论对后续操作有指导意义
        3. 发现了重要的操作规律或注意事项，值得复用

        不要为一次性查询结果调用此工具。

        Args:
            content: 要记录的内容，请写成结构化摘要（操作摘要 + 关键结论）
            trigger: 触发方式，填写 "用户请求" 或 "系统判断"
        """
        from src.memory.master_memory_manager import append_entry

        archived = await append_entry(content, trigger)
        if archived:
            return (
                "✅ 已写入核心记忆。条目数已达归档阈值，"
                "旧记忆已归档至 memory/ 目录并索引至知识库，Memory.md 已重置。"
            )
        return "✅ 已写入核心记忆。"

    return write_to_master_memory
