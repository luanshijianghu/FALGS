"""
记忆检索工具 — 从 pgvector 召回相关记忆

支持两种检索模式：
  context_search: 检索原始 Q&A 对（context/lesson/summary 类型）
  fact_search:    检索 Mem0 提取的结构化事实/偏好（fact/preference/entity/pattern 类型）

Agent 可主动调用 search_memory 按查询语义检索相关历史信息。
"""
from __future__ import annotations

from langchain_core.tools import tool
from pydantic import BaseModel, Field

import structlog

logger = structlog.get_logger(__name__)

# Mem0 结构化类型集合
_MEM0_TYPES = frozenset(["fact", "preference", "entity", "pattern"])
# 常规上下文类型集合
_CONTEXT_TYPES = frozenset(["context", "lesson", "summary"])


class MemorySearchInput(BaseModel):
    query: str = Field(description="搜索查询", max_length=500)
    top_k: int = Field(default=5, ge=1, le=20, description="返回数量")
    memory_type: str | None = Field(
        default=None,
        description=(
            "记忆类型筛选。"
            "上下文类: context/lesson/summary；"
            "结构化类(Mem0): fact/preference/entity/pattern；"
            "留空返回所有类型。"
        ),
    )
    structured_only: bool = Field(
        default=False,
        description="True = 仅检索 Mem0 结构化记忆（fact/preference/entity/pattern）",
    )


def create_memory_tool(user_id: str):
    """工厂函数：创建绑定用户 ID 的记忆检索工具"""

    @tool("search_memory", args_schema=MemorySearchInput)
    async def search_memory(
        query: str,
        top_k: int = 5,
        memory_type: str | None = None,
        structured_only: bool = False,
    ) -> str:
        """
        搜索用户的长期记忆，返回相关历史信息。

        支持检索两类记忆：
        1. 上下文记忆（context/lesson）：历史对话和解决方案
        2. 结构化记忆（fact/preference）：由 Mem0 管道提取的原子事实和用户偏好

        使用 structured_only=True 精确查询结构化事实，使用 memory_type 过滤特定类型。
        """
        try:
            from src.memory.pgvector_store import PGVectorMemoryStore
            from src.db.session import AsyncSessionLocal

            async with AsyncSessionLocal() as db:
                store = PGVectorMemoryStore()

                # structured_only 模式：仅查 Mem0 结构化记忆
                # 通过分批查询再合并（pgvector_store.search 单次只支持一种 memory_type）
                if structured_only and not memory_type:
                    all_results = []
                    for mtype in _MEM0_TYPES:
                        results = await store.search(
                            db=db,
                            user_id=user_id,
                            query=query,
                            top_k=max(2, top_k // len(_MEM0_TYPES) + 1),
                            memory_type=mtype,
                        )
                        all_results.extend(results)
                    # 按相似度排序，取 top_k
                    memories = sorted(
                        all_results, key=lambda x: x.get("similarity", 0), reverse=True
                    )[:top_k]
                else:
                    memories = await store.search(
                        db=db,
                        user_id=user_id,
                        query=query,
                        top_k=top_k,
                        memory_type=memory_type,
                    )

            if not memories:
                return "未找到相关记忆"

            result_lines = []
            for m in memories:
                mtype = m.get("memory_type", "context")
                is_structured = mtype in _MEM0_TYPES
                tag = "[结构化]" if is_structured else "[上下文]"
                result_lines.append(
                    f"{tag}[{mtype}] {m.get('content', '')} "
                    f"(相似度: {m.get('similarity', 0):.2f})"
                )
            return "\n".join(result_lines)

        except Exception as e:
            logger.error("memory_tool.search_error", error=str(e))
            return f"记忆检索失败: {e}"

    return search_memory
