"""
Agent Capability Registry — 基于 pgvector 的语义能力检索

用途：
    动态编排器通过语义相似度而非硬编码路由键，在未知请求场景下匹配最合适的 Agent。
    与现有的规则路由（route_key 精确匹配）+ Supervisor 意图路由（LLM 判断）形成三层路由：

        规则路由 → Supervisor(高置信度) → 动态编排器(低置信度+语义搜索)

数据存储策略：
    复用 `long_term_memory` pgvector 表，以特殊系统用户身份写入 Agent 能力描述：
    - memory_type = "capability"
    - user_id    = CAPABILITY_SENTINEL_USER（00000000-0000-0000-0000-000000000001）
    - content    = "{agent_name}: {description}（技能: {skills}）"
    - importance_score = 1.0
    无需新建表，仅需在 `users` 表中插入哨兵用户行（外键约束满足）。

    所需迁移（一次性手动执行或 alembic script）：
        INSERT INTO users (id, username, email, hashed_password, role, is_active)
        VALUES ('00000000-0000-0000-0000-000000000001', '__system__', 'system@internal',
                '', 'admin', false)
        ON CONFLICT DO NOTHING;

降级策略：
    pgvector / DB 不可用时，自动回退到关键词匹配（基于 agent_description），
    确保动态编排器在任何环境下都能返回结果。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

import structlog

logger = structlog.get_logger(__name__)

# 哨兵用户 ID（系统 Agent 能力记录使用，与真实用户隔离）
CAPABILITY_SENTINEL_USER = "00000000-0000-0000-0000-000000000001"
_CAPABILITY_MEMORY_TYPE = "capability"
_MIN_SIMILARITY = 0.60      # 语义匹配最低相似度阈值
_TOP_K = 5                  # 语义搜索返回候选数


@dataclass
class CapabilityMatch:
    """单条能力匹配结果。"""
    agent_name: str
    similarity: float               # 0.0-1.0，越高越相关
    description: str = ""
    match_source: str = "semantic"  # "semantic" | "keyword" | "fallback"


class CapabilityRegistry:
    """
    Agent 能力注册表 — 语义搜索 + 关键词降级双路径。

    外部调用：
        registry = CapabilityRegistry()
        await registry.sync_agents(active_configs)      # 图编译时同步 Agent 能力到 pgvector
        matches = await registry.search(query, top_k)   # 动态编排器查询
    """

    async def sync_agents(
        self,
        active_configs: dict,   # dict[str, AgentConfig]
    ) -> None:
        """
        将当前活跃 Agent 的能力描述同步写入 pgvector（真正的 upsert 语义）。

        策略：
        - 内容未变化 → 跳过，不写 DB，不重新生成 embedding
        - 内容已变化 → 原地 UPDATE content + embedding（不插入新行）
        - 首次写入   → INSERT 新行

        这样无论启动多少次，表中每个 Agent 始终只有 1 条活跃记录，不会积累垃圾数据。
        DB 不可用时静默跳过，不影响图编译。
        """
        try:
            from src.db.session import AsyncSessionLocal
            from src.memory.pgvector_store import PGVectorMemoryStore
            from src.db.models.memory import LongTermMemory
            from sqlalchemy import select, update
            import uuid

            store = PGVectorMemoryStore()
            sentinel_uuid = uuid.UUID(CAPABILITY_SENTINEL_USER)
            inserted = updated = skipped = 0

            async with AsyncSessionLocal() as db:
                for agent_name, config in active_configs.items():
                    desc = getattr(config, "description", "") or ""
                    skills = getattr(config, "allowed_skills", []) or []
                    keywords = getattr(config, "keywords", []) or []

                    content = (
                        f"{agent_name}: {desc}"
                        + (f"（技能: {', '.join(skills)}）" if skills else "")
                        + (f"（关键词: {', '.join(keywords)}）" if keywords else "")
                    )

                    # 查找已有活跃记录
                    result = await db.execute(
                        select(LongTermMemory)
                        .where(
                            LongTermMemory.user_id == sentinel_uuid,
                            LongTermMemory.memory_type == _CAPABILITY_MEMORY_TYPE,
                            LongTermMemory.source_thread_id == agent_name,
                            LongTermMemory.is_archived == False,  # noqa: E712
                        )
                        .limit(1)
                    )
                    existing = result.scalar_one_or_none()

                    if existing is not None:
                        if existing.content == content:
                            # 内容一致，无需任何操作
                            skipped += 1
                            continue

                        # 内容变化：重新生成 embedding 并原地更新
                        new_embedding = await store._embed(content)
                        await db.execute(
                            update(LongTermMemory)
                            .where(LongTermMemory.id == existing.id)
                            .values(content=content, embedding=new_embedding)
                        )
                        updated += 1
                    else:
                        # 首次写入：INSERT 新行
                        await store.write(
                            db=db,
                            user_id=CAPABILITY_SENTINEL_USER,
                            content=content,
                            memory_type=_CAPABILITY_MEMORY_TYPE,
                            importance_score=1.0,
                            source_thread_id=agent_name,
                        )
                        inserted += 1

                await db.commit()
                logger.info(
                    "capability_registry.synced",
                    agent_count=len(active_configs),
                    inserted=inserted,
                    updated=updated,
                    skipped=skipped,
                )
        except Exception as e:
            logger.warning(
                "capability_registry.sync_failed",
                error=str(e),
                hint="如为外键约束错误，需先插入哨兵用户 00000000-0000-0000-0000-000000000001",
            )

    async def search(
        self,
        query: str,
        top_k: int = _TOP_K,
        active_configs: Optional[dict] = None,
    ) -> list[CapabilityMatch]:
        """
        根据查询语义搜索最相关的 Agent 能力。

        流程：
        1. 尝试 pgvector 语义搜索（余弦相似度）
        2. 失败时降级到关键词匹配（基于 active_configs 的 description + keywords）
        3. 最终兜底：返回所有活跃 Agent（平均相似度 0.3）

        active_configs：用于关键词降级，可传 None（降级路径则跳过）。
        """
        # ── 路径1：pgvector 语义搜索 ─────────────────────────────────
        try:
            from src.db.session import AsyncSessionLocal
            from src.memory.pgvector_store import PGVectorMemoryStore

            store = PGVectorMemoryStore()
            async with AsyncSessionLocal() as db:
                raw = await store.search(
                    db=db,
                    user_id=CAPABILITY_SENTINEL_USER,
                    query=query,
                    top_k=top_k,
                    memory_type=_CAPABILITY_MEMORY_TYPE,
                    min_similarity=_MIN_SIMILARITY,
                )

            if raw:
                results = []
                for item in raw:
                    # source_thread_id 存储了 agent_name
                    # 旧 PGVectorMemoryStore.search() 结果不含 source_thread_id，
                    # 需从 content 中解析
                    content = item.get("content", "")
                    agent_name = _parse_agent_name_from_content(content)
                    if agent_name:
                        results.append(CapabilityMatch(
                            agent_name=agent_name,
                            similarity=float(item.get("similarity", 0.0)),
                            description=content,
                            match_source="semantic",
                        ))
                if results:
                    logger.debug(
                        "capability_registry.semantic_hits",
                        query=query[:80],
                        count=len(results),
                    )
                    return results
        except Exception as e:
            logger.debug("capability_registry.semantic_failed", error=str(e))

        # ── 路径2：关键词降级 ─────────────────────────────────────────
        if active_configs:
            kw_results = _keyword_match(query, active_configs, top_k)
            if kw_results:
                logger.debug(
                    "capability_registry.keyword_fallback",
                    query=query[:80],
                    count=len(kw_results),
                )
                return kw_results

        # ── 路径3：最终兜底（返回所有 Agent）──────────────────────────
        if active_configs:
            return [
                CapabilityMatch(
                    agent_name=name,
                    similarity=0.3,
                    description=getattr(cfg, "description", ""),
                    match_source="fallback",
                )
                for name, cfg in list(active_configs.items())[:top_k]
            ]

        return []


def _parse_agent_name_from_content(content: str) -> str:
    """从 'agent_name: description...' 格式的 content 中提取 agent_name。"""
    if not content:
        return ""
    m = re.match(r"^([^:]+):", content.strip())
    return m.group(1).strip() if m else ""


def _keyword_match(
    query: str,
    active_configs: dict,
    top_k: int,
) -> list[CapabilityMatch]:
    """
    基于关键词的能力匹配（pgvector 降级路径）。

    算法：对每个 Agent 的 description + keywords 计算查询词命中率，
    按命中比例排序，返回 top_k 个结果，相似度归一化到 [0.3, 0.8]。
    """
    query_words = set(re.findall(r"\w+", query.lower()))
    if not query_words:
        return []

    scored: list[tuple[float, str, str]] = []
    for agent_name, config in active_configs.items():
        desc = getattr(config, "description", "") or ""
        keywords = getattr(config, "keywords", []) or []
        kw_text = " ".join(keywords)
        text = f"{desc} {kw_text}".lower()
        text_words = set(re.findall(r"\w+", text))

        if not text_words:
            continue

        intersection = query_words & text_words
        hit_rate = len(intersection) / len(query_words) if query_words else 0.0
        coverage = len(intersection) / len(text_words) if text_words else 0.0
        score = hit_rate * 0.7 + coverage * 0.3

        if score > 0:
            # 归一化到 [0.3, 0.8]
            normalized = 0.3 + score * 0.5
            scored.append((normalized, agent_name, desc))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [
        CapabilityMatch(
            agent_name=name,
            similarity=sim,
            description=desc,
            match_source="keyword",
        )
        for sim, name, desc in scored[:top_k]
    ]


# 模块级单例
_registry = CapabilityRegistry()


def get_capability_registry() -> CapabilityRegistry:
    """获取全局 CapabilityRegistry 单例。"""
    return _registry
