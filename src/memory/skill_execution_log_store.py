"""
技能执行日志存储服务 — WAM Simulator 训练数据读写

职责：
1. write()  — 写入一条执行日志（fire-and-forget 风格，失败不影响主流程）
2. search_similar() — 基于 pgvector 余弦相似度检索最近邻历史样本，
                      供 Simulator 做 RAG 增强推演
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import structlog

logger = structlog.get_logger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# 数据对象
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class SkillExecLogEntry:
    """单条执行日志的数据对象（传入 write() 前填充）"""
    skill_name: str
    risk_level: str                       # low / medium / high / critical
    skill_input: dict[str, Any]
    sim_decision: str                     # APPROVE / REJECT / REVIEW / SKIPPED
    # ── 推演字段（低风险跳过推演时留空）──────────────────────
    sim_predicted_outcome: str = ""
    sim_predicted_side_effects: str = ""
    sim_risk_score: float = 0.0
    sim_confidence: float = 0.0
    sim_rejection_reason: str = ""
    # ── 实际执行结果（REJECT 时留空）─────────────────────────
    actual_success: Optional[bool] = None
    actual_result: str = ""
    actual_error: str = ""
    actual_duration_ms: int = 0
    # ── 上下文元信息 ──────────────────────────────────────────
    user_id: str = ""
    thread_id: str = ""
    trace_id: str = ""
    context_snapshot: dict[str, Any] = field(default_factory=dict)


# ─────────────────────────────────────────────────────────────────────────────
# SkillExecutionLogStore
# ─────────────────────────────────────────────────────────────────────────────

class SkillExecutionLogStore:
    """
    技能执行日志存储服务。

    用法：
        store = SkillExecutionLogStore()
        await store.write(entry)
        similar = await store.search_similar("query_alarm_list", {"level": "critical"})
    """

    def _build_embed_text(self, entry: SkillExecLogEntry) -> str:
        """
        构造 embedding 输入文本：
        skill_name + 参数摘要 + 实际结果/推演结果
        目的：让相似输入+结果的样本在向量空间中聚集。
        """
        params_str = json.dumps(entry.skill_input, ensure_ascii=False, sort_keys=True)[:300]
        result_str = (entry.actual_result or entry.sim_predicted_outcome or "")[:300]
        return f"{entry.skill_name} {params_str} {result_str}"

    async def write(self, entry: SkillExecLogEntry) -> None:
        """
        异步写入一条执行日志。失败时只记录 warning，不抛出异常。
        调用方用 asyncio.create_task 包裹实现 fire-and-forget。
        """
        try:
            from src.db.session import AsyncSessionLocal
            from src.db.models.skill_execution_log import SkillExecutionLog
            from src.llm.factory import llm_factory

            # 生成 embedding
            embed_text = self._build_embed_text(entry)
            embedding: list[float] | None = None
            try:
                provider = llm_factory.get_primary()
                embed_model = provider.get_embedding_model()
                embedding = await embed_model.aembed_query(embed_text)
            except Exception as e:
                logger.warning("skill_log_store.embed_failed", error=str(e))

            async with AsyncSessionLocal() as db:
                log = SkillExecutionLog(
                    skill_name=entry.skill_name,
                    risk_level=entry.risk_level,
                    skill_input=entry.skill_input,
                    sim_decision=entry.sim_decision,
                    sim_predicted_outcome=entry.sim_predicted_outcome or None,
                    sim_predicted_side_effects=entry.sim_predicted_side_effects or None,
                    sim_risk_score=entry.sim_risk_score,
                    sim_confidence=entry.sim_confidence,
                    sim_rejection_reason=entry.sim_rejection_reason or None,
                    actual_success=entry.actual_success,
                    actual_result=entry.actual_result or None,
                    actual_error=entry.actual_error or None,
                    actual_duration_ms=entry.actual_duration_ms,
                    user_id=entry.user_id or None,
                    thread_id=entry.thread_id or None,
                    trace_id=entry.trace_id or None,
                    context_snapshot=entry.context_snapshot or None,
                    embedding=embedding,
                )
                db.add(log)
                await db.commit()

            logger.debug(
                "skill_log_store.written",
                skill=entry.skill_name,
                decision=entry.sim_decision,
                success=entry.actual_success,
            )
        except Exception as e:
            logger.warning("skill_log_store.write_failed", error=str(e))

    async def list_by_thread(
        self,
        thread_id: str,
        successful_only: bool = True,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """
        按 thread_id 查询本次会话内执行过的技能清单（补偿清单用）。

        返回按执行时间升序排列的列表，每项包含：
        {skill_name, skill_input, actual_success, actual_result, risk_level, executed_at}
        """
        try:
            from sqlalchemy import select
            from src.db.session import AsyncSessionLocal
            from src.db.models.skill_execution_log import SkillExecutionLog

            async with AsyncSessionLocal() as db:
                q = (
                    select(
                        SkillExecutionLog.skill_name,
                        SkillExecutionLog.skill_input,
                        SkillExecutionLog.actual_success,
                        SkillExecutionLog.actual_result,
                        SkillExecutionLog.risk_level,
                        SkillExecutionLog.created_at,
                    )
                    .where(SkillExecutionLog.thread_id == thread_id)
                    .order_by(SkillExecutionLog.created_at.asc())
                    .limit(limit)
                )
                if successful_only:
                    q = q.where(SkillExecutionLog.actual_success.is_(True))

                result = await db.execute(q)
                rows = result.mappings().all()
                return [
                    {
                        "skill_name": r["skill_name"],
                        "skill_input": r["skill_input"],
                        "actual_success": r["actual_success"],
                        "actual_result": (r["actual_result"] or "")[:200],
                        "risk_level": r["risk_level"],
                        "executed_at": r["created_at"].isoformat() if r["created_at"] else "",
                    }
                    for r in rows
                ]
        except Exception as e:
            logger.warning("skill_log_store.list_by_thread_failed", error=str(e))
            return []

    async def search_similar(
        self,
        skill_name: str,
        parameters: dict[str, Any],
        top_k: int = 5,
        min_similarity: float = 0.70,
    ) -> list[dict[str, Any]]:
        """
        基于 pgvector 余弦相似度检索最近邻历史执行样本。

        返回列表（按相似度降序），每项包含：
        {
            "skill_name", "risk_level", "skill_input",
            "sim_decision", "sim_predicted_outcome",
            "sim_predicted_side_effects", "sim_risk_score",
            "actual_success", "actual_result", "actual_error",
            "sim_was_correct", "similarity"
        }
        """
        try:
            from sqlalchemy import text
            from src.db.session import AsyncSessionLocal
            from src.llm.factory import llm_factory

            # 生成查询 embedding
            embed_text = (
                f"{skill_name} "
                f"{json.dumps(parameters, ensure_ascii=False, sort_keys=True)[:300]}"
            )
            provider = llm_factory.get_primary()
            embed_model = provider.get_embedding_model()
            query_vec = await embed_model.aembed_query(embed_text)
            vec_str = "[" + ",".join(str(v) for v in query_vec) + "]"

            async with AsyncSessionLocal() as db:
                sql = text("""
                    SELECT
                        skill_name, risk_level, skill_input,
                        sim_decision, sim_predicted_outcome,
                        sim_predicted_side_effects, sim_risk_score,
                        actual_success, actual_result, actual_error,
                        sim_was_correct,
                        1 - (embedding <=> :vec::vector) AS similarity
                    FROM skill_execution_logs
                    WHERE embedding IS NOT NULL
                      AND skill_name = :skill_name
                      AND 1 - (embedding <=> :vec::vector) >= :min_sim
                    ORDER BY embedding <=> :vec::vector
                    LIMIT :top_k
                """)
                result = await db.execute(
                    sql,
                    {
                        "vec": vec_str,
                        "skill_name": skill_name,
                        "min_sim": min_similarity,
                        "top_k": top_k,
                    },
                )
                rows = result.mappings().all()
                return [dict(r) for r in rows]

        except Exception as e:
            logger.warning("skill_log_store.search_failed", error=str(e))
            return []
