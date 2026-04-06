"""
Mem0 风格的结构化记忆管道 — Extract-Connect-Learn

基于 Mem0 架构思想，在现有 pgvector 基础设施上实现三阶段记忆管理：

  Extract（提取）：LLM 从对话中抽取原子级结构化记忆（事实/偏好/实体/行为模式）
  Connect（连接）：语义相似度检索 → 决策 UPDATE / INSERT / SKIP（防止记忆碎片化）
  Learn （学习）：将结构化记忆写入 pgvector，与常规 context 记忆并存

与常规 memory_agent 写入（raw Q&A context）的区别：
  - 常规写入：整段 Q&A 对，适合上下文召回
  - Mem0 写入：原子事实/偏好，适合 Agent 主动精准查询
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# ── LLM 提取提示词 ─────────────────────────────────────────────────
_EXTRACT_SYSTEM_PROMPT = """
你是一个记忆提取专家。分析对话内容，提取有价值的结构化记忆条目。

每条记忆需满足：
1. 原子性：一个事实/偏好/实体/行为模式，不拆分不合并
2. 可独立检索：脱离当前对话上下文也能被理解
3. 实用性：未来对话中能指导 Agent 的记忆

【重要】精确值保留规则：
- IP 地址、主机名、设备 ID、告警 ID、规则名称、时间戳等精确值必须原样保留
- 禁止用"2024年""某时间"等模糊描述替代具体时间戳（如 2024-01-15T08:30:00Z）
- 禁止截断或摘要具体的技术参数值

返回严格 JSON 数组（空数组表示无值得记忆的内容）：
[
  {
    "content": "事实描述（中文，简洁完整，精确值原样保留）",
    "type": "fact|preference|entity|pattern",
    "confidence": 0.0-1.0
  }
]

类型说明：
- fact:       客观事实（告警状态、阈值参数、规则配置、历史事件）
- preference: 用户偏好（输出格式、处理方式偏好）
- entity:     关键实体（IP 与主机名映射、设备配置、告警 ID 与规则 ID 的关联）
- pattern:    行为模式（用户习惯性操作序列、周期性问题）

只输出 JSON 数组，不要任何其他内容。
"""

# 最大单次提取记忆数（防止 LLM 过度提取）—— 可通过 MEM0_MAX_EXTRACTED 覆盖
from src.config import settings as _settings
_MAX_EXTRACTED = _settings.mem0_max_extracted
# 更新相似度阈值：语义相似度 ≥ 此值时更新已有记忆而非新增 —— 可通过 MEM0_UPDATE_SIMILARITY 覆盖
_UPDATE_SIMILARITY = _settings.mem0_update_similarity
# 跳过阈值：语义相似度 ≥ 此值时认为重复，直接跳过 —— 可通过 MEM0_SKIP_SIMILARITY 覆盖
_SKIP_SIMILARITY = _settings.mem0_skip_similarity
# 矛盾候选区间下限：相似度 ≥ 此值才纳入矛盾检测（过低则无关，无需检测）
_CONFLICT_MIN_SIMILARITY = 0.55
# 仅对具有互斥语义的类型做矛盾检测（entity/pattern 是累积性的）
_CONFLICT_CHECK_TYPES = frozenset(["fact", "preference"])

# ── 各类型记忆 TTL（易变运维数据需要过期，防止旧数据误导）──────────────
# None 表示永不过期
_MEMORY_TTL: dict[str, timedelta | None] = {
    "fact":       timedelta(hours=24),  # 告警状态/历史事件，24 小时内可能变化
    "entity":     timedelta(days=7),    # 资产数据（IP→主机名映射），7 天刷新一次
    "context":    timedelta(days=3),    # Q&A 对话上下文，3 天后过期
    "pattern":    None,                 # 用户行为模式，长期稳定
    "preference": None,                 # 用户偏好，长期稳定
    "lesson":     None,                 # 错误学习，长期保留
}

# ── 矛盾检测提示词 ──────────────────────────────────────────────────
_CONFLICT_CHECK_PROMPT = """你是记忆冲突检测专家。判断新记忆是否使某条旧记忆「不再成立」（语义矛盾/逻辑互斥）。

新记忆：{new_content}

旧记忆列表（JSON）：
{existing_json}

判断规则：
- DELETE：新记忆与该旧记忆逻辑互斥，旧记忆不再成立（如：用户偏好从 A 变为 B，旧 A 应删除）
- KEEP：两者可共存，或描述不同维度的独立事实

只输出 JSON 数组，不要任何其他内容：
[{{"id": "记忆ID", "action": "DELETE"|"KEEP"}}]"""


class Mem0Pipeline:
    """
    Mem0 风格的结构化记忆管道。

    使用方式：
        pipeline = Mem0Pipeline()
        count = await pipeline.process(
            user_id=user_id,
            user_input=user_input,
            response=final_response,
            db=db,
            store=pgvector_store_instance,
            source_thread_id=thread_id,
            source_agent=agent_name,
        )
    """

    async def process(
        self,
        user_id: str,
        user_input: str,
        response: str,
        db: Any,
        store: Any,  # PGVectorMemoryStore
        source_thread_id: str | None = None,
        source_agent: str | None = None,
    ) -> int:
        """
        运行 Extract-Connect-Learn 管道。
        返回写入记忆条数（0 = 无新记忆或管道失败）。
        """
        # ── Extract ────────────────────────────────────────────────
        extracted = await self._extract(user_input, response)
        if not extracted:
            return 0

        # ── Connect + Learn ────────────────────────────────────────
        written = 0
        for item in extracted[:_MAX_EXTRACTED]:
            content = item.get("content", "").strip()
            mem_type = item.get("type", "fact")
            confidence = float(item.get("confidence", 0.7))

            if not content or confidence < 0.5:
                continue

            try:
                result = await self._connect_and_learn(
                    user_id=user_id,
                    content=content,
                    mem_type=mem_type,
                    confidence=confidence,
                    db=db,
                    store=store,
                    source_thread_id=source_thread_id,
                    source_agent=source_agent,
                )
                if result != "skipped":
                    written += 1
            except Exception as e:
                logger.warning("mem0.connect_failed", content=content[:50], error=str(e))

        logger.info(
            "mem0.pipeline_done",
            user_id=user_id,
            extracted=len(extracted),
            written=written,
        )
        return written

    async def _extract(self, user_input: str, response: str) -> list[dict]:
        """LLM 提取结构化记忆"""
        try:
            from src.llm.factory import llm_factory
            from langchain_core.messages import HumanMessage, SystemMessage

            provider = llm_factory.get_primary()
            model = provider.get_chat_model(temperature=0.0, max_tokens=1024)

            messages = [
                SystemMessage(content=_EXTRACT_SYSTEM_PROMPT),
                HumanMessage(content=f"""
用户输入：{user_input[:400]}

AI 回答：{response[:2000]}

请提取值得长期记忆的结构化信息：
"""),
            ]
            resp = await model.ainvoke(messages)
            content = str(resp.content).strip()

            # 清理 markdown 代码块
            if "```" in content:
                m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", content)
                content = m.group(1) if m else content.split("```")[1].lstrip("json").strip()

            extracted = json.loads(content.strip())
            if isinstance(extracted, list):
                return extracted
        except Exception as e:
            logger.warning("mem0.extract_failed", error=str(e))
        return []

    async def _connect_and_learn(
        self,
        user_id: str,
        content: str,
        mem_type: str,
        confidence: float,
        db: Any,
        store: Any,
        source_thread_id: str | None,
        source_agent: str | None,
    ) -> str:
        """
        Connect 阶段：查找相似记忆，决定 UPDATE/INSERT/SKIP。
        返回 "updated" / "inserted" / "skipped"。
        """
        from src.db.models.memory import LongTermMemory
        from sqlalchemy import select, update
        import uuid

        # 计算本条记忆的过期时间
        ttl = _MEMORY_TTL.get(mem_type)
        expires_at = datetime.now(timezone.utc) + ttl if ttl else None

        # 检索最相似的现有记忆（top_k=3，覆盖更新 + 矛盾候选两种用途）
        similar = await store.search(
            db=db,
            user_id=user_id,
            query=content,
            top_k=3,
            memory_type=mem_type,
        )

        if similar:
            best_sim = similar[0].get("similarity", 0.0)
            best_id = similar[0].get("id")

            if best_sim >= _SKIP_SIMILARITY:
                # 几乎相同 → 跳过（防止重复）
                logger.debug(
                    "mem0.skip_duplicate",
                    similarity=best_sim,
                    existing=similar[0].get("content", "")[:50],
                )
                return "skipped"

            if best_sim >= _UPDATE_SIMILARITY:
                # 相关但有更新 → 覆盖旧记忆（Connect 语义），同时刷新 TTL
                new_embedding = await store._embed(content)
                if new_embedding and best_id:
                    await db.execute(
                        update(LongTermMemory)
                        .where(LongTermMemory.id == uuid.UUID(best_id))
                        .values(
                            content=content,
                            embedding=new_embedding,
                            importance_score=min(1.0, confidence),
                            source_thread_id=source_thread_id,
                            source_agent=source_agent,
                            expires_at=expires_at,
                        )
                    )
                    logger.debug(
                        "mem0.updated",
                        similarity=best_sim,
                        memory_id=best_id,
                    )
                    return "updated"

            # 低相似度区间：检测语义矛盾（仅 fact/preference 类型）
            # 相似度在 [_CONFLICT_MIN_SIMILARITY, _UPDATE_SIMILARITY) 的记忆
            # 可能与新记忆描述同一实体的不同状态，需 LLM 裁决是否删除
            if mem_type in _CONFLICT_CHECK_TYPES:
                conflict_candidates = [
                    m for m in similar
                    if _CONFLICT_MIN_SIMILARITY <= m.get("similarity", 0.0) < _UPDATE_SIMILARITY
                    and m.get("id")
                ]
                if conflict_candidates:
                    deleted_ids = await self._check_and_delete_conflicts(
                        new_content=content,
                        candidates=conflict_candidates,
                        db=db,
                    )
                    if deleted_ids:
                        logger.info(
                            "mem0.conflict_deleted",
                            count=len(deleted_ids),
                            new_content=content[:60],
                        )

        # 低相似度（或无现有记忆）→ 插入新记忆（含 TTL）
        await store.write(
            db=db,
            user_id=user_id,
            content=content,
            memory_type=mem_type,
            importance_score=min(1.0, confidence),
            source_thread_id=source_thread_id,
            source_agent=source_agent,
            expires_at=expires_at,
        )
        return "inserted"

    async def _check_and_delete_conflicts(
        self,
        new_content: str,
        candidates: list[dict],
        db: Any,
    ) -> list[str]:
        """
        LLM 矛盾检测：判断新记忆是否使候选旧记忆不再成立。

        单次 LLM 调用批量处理所有候选，返回已删除的记忆 ID 列表。
        LLM 调用失败时静默返回空列表（不影响 INSERT 主流程）。
        """
        from src.llm.factory import llm_factory
        from langchain_core.messages import HumanMessage, SystemMessage
        from src.db.models.memory import LongTermMemory
        from sqlalchemy import delete as sa_delete
        import json

        existing_json = json.dumps(
            [{"id": m["id"], "content": m.get("content", "")} for m in candidates],
            ensure_ascii=False,
            indent=2,
        )
        try:
            provider = llm_factory.get_primary()
            model = provider.get_chat_model(temperature=0.0, max_tokens=256)
            resp = await model.ainvoke([
                SystemMessage(content=_CONFLICT_CHECK_PROMPT.format(
                    new_content=new_content,
                    existing_json=existing_json,
                )),
                HumanMessage(content="请判断并输出结果："),
            ])
            raw = str(resp.content).strip()
            if "```" in raw:
                m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", raw)
                raw = m.group(1) if m else raw.split("```")[1].lstrip("json").strip()

            decisions = json.loads(raw.strip())
            to_delete = [
                d["id"] for d in decisions
                if isinstance(d, dict) and d.get("action") == "DELETE" and d.get("id")
            ]
            for mid in to_delete:
                await db.execute(
                    sa_delete(LongTermMemory).where(
                        LongTermMemory.id == uuid.UUID(mid)
                    )
                )
            return to_delete
        except Exception as e:
            logger.warning("mem0.conflict_check_failed", error=str(e))
            return []


    async def write_lesson(
        self,
        user_id: str,
        content: str,
        db: Any,
        store: Any,
        source_thread_id: str | None = None,
        source_agent: str | None = None,
        importance: float = 0.80,
    ) -> str:
        """
        写入 lesson 类型记忆，经过 Connect 去重（0.96跳过/0.88更新/新增）。
        返回 'inserted' / 'updated' / 'skipped'。
        """
        return await self._connect_and_learn(
            user_id=user_id,
            content=content,
            mem_type="lesson",
            confidence=importance,
            db=db,
            store=store,
            source_thread_id=source_thread_id,
            source_agent=source_agent,
        )


# 模块级单例（懒加载）
_pipeline: Mem0Pipeline | None = None


def get_mem0_pipeline() -> Mem0Pipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = Mem0Pipeline()
    return _pipeline


async def write_failure_lesson_async(
    user_id: str,
    content: str,
    source_thread_id: str = "",
    source_agent: str = "",
    importance: float = 0.75,
) -> None:
    """
    独立 DB 会话写入失败教训，供 reviewer 等节点 fire-and-forget 调用。
    异常时静默失败，不影响主流程。
    """
    try:
        from src.memory.pgvector_store import PGVectorMemoryStore
        from src.db.session import AsyncSessionLocal

        pipeline = get_mem0_pipeline()
        async with AsyncSessionLocal() as db:
            store = PGVectorMemoryStore()
            result = await pipeline.write_lesson(
                user_id=user_id,
                content=content,
                db=db,
                store=store,
                source_thread_id=source_thread_id or None,
                source_agent=source_agent or None,
                importance=importance,
            )
            await db.commit()
            logger.info(
                "mem0.failure_lesson_written",
                user_id=user_id,
                result=result,
                content_preview=content[:60],
            )
    except Exception as e:
        logger.warning("mem0.write_failure_lesson_failed", error=str(e))
