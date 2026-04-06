"""
技能执行日志 — WAM Simulator 训练数据收集表

设计目标：
1. 收集每次 Skill 调用的完整上下文（输入、推演结果、实际结果）
2. 存储 pgvector embedding，支持 RAG 相似样本检索，提升推演准确率
3. 积累足够数据后，作为独立 World Model 的离线训练数据集

字段分组：
- 元信息      : skill_name, risk_level, user_id, thread_id, trace_id
- 输入快照    : skill_input, context_snapshot（去敏后的 GraphState 关键字段）
- 推演记录    : sim_* 字段（决策依据、预测结果、置信度）
- 实际执行    : actual_* 字段（真实结果、耗时、错误）
- 准确度评估  : sim_was_correct（推演是否准确预测了实际结果）
- 向量检索    : embedding（内容 = skill_name + parameters + result 拼接文本）
"""
from __future__ import annotations

import uuid

from pgvector.sqlalchemy import Vector
from sqlalchemy import Boolean, Float, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config import settings
from src.db.models.base import Base, BaseMixin


class SkillExecutionLog(BaseMixin, Base):
    """
    技能执行日志表（skill_execution_logs）。

    每次 call_skill 工具执行（无论风险等级）均写入一条记录。
    sim_decision="SKIPPED" 表示跳过推演（低/中风险直接执行）。
    """
    __tablename__ = "skill_execution_logs"

    # ── 元信息 ──────────────────────────────────────────────────
    skill_name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    risk_level: Mapped[str] = mapped_column(
        String(16), nullable=False, default="low", index=True
    )  # low / medium / high / critical
    user_id: Mapped[str] = mapped_column(String(64), nullable=True, index=True)
    thread_id: Mapped[str] = mapped_column(String(128), nullable=True, index=True)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=True)

    # ── 输入快照 ────────────────────────────────────────────────
    skill_input: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict
    )
    context_snapshot: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True
    )  # 去敏后的 GraphState 关键字段（user_role, intent, current_agent 等）

    # ── 推演记录 ────────────────────────────────────────────────
    sim_decision: Mapped[str] = mapped_column(
        String(16), nullable=False, default="SKIPPED"
    )  # APPROVE / REJECT / REVIEW / SKIPPED
    sim_predicted_outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    sim_predicted_side_effects: Mapped[str | None] = mapped_column(Text, nullable=True)
    sim_risk_score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sim_confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    sim_rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ── 实际执行结果 ─────────────────────────────────────────────
    actual_success: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    actual_result: Mapped[str | None] = mapped_column(Text, nullable=True)
    actual_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    actual_duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # ── 推演准确度（离线评估填写）────────────────────────────────
    sim_was_correct: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True
    )  # None=未评估, True=推演准确, False=推演偏差

    # ── 向量检索（RAG）──────────────────────────────────────────
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(settings.memory_embedding_dim), nullable=True
    )
    # embedding 内容 = f"{skill_name} {json(skill_input)} {actual_result or sim_predicted_outcome}"

    def __repr__(self) -> str:
        return (
            f"<SkillExecutionLog id={self.id} skill={self.skill_name} "
            f"risk={self.risk_level} sim={self.sim_decision} "
            f"actual_success={self.actual_success}>"
        )
