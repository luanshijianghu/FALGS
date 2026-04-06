"""004 - 新增 skill_execution_logs 表（WAM Simulator 训练数据收集）

Revision ID: 004
Revises: 003
Create Date: 2026-03-30
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

# revision identifiers
revision = "004"
down_revision = "003"
branch_labels = None
depends_on = None

# pgvector embedding 维度，与 LongTermMemory 保持一致
_EMBEDDING_DIM = 1536


def upgrade() -> None:
    # 确保 pgvector 扩展已安装（幂等）
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "skill_execution_logs",
        # ── BaseMixin 字段 ──────────────────────────────────────
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            onupdate=sa.text("now()"),
            nullable=False,
        ),

        # ── 元信息 ──────────────────────────────────────────────
        sa.Column("skill_name", sa.String(128), nullable=False),
        sa.Column("risk_level", sa.String(16), nullable=False, server_default="low"),
        sa.Column("user_id", sa.String(64), nullable=True),
        sa.Column("thread_id", sa.String(128), nullable=True),
        sa.Column("trace_id", sa.String(64), nullable=True),

        # ── 输入快照 ────────────────────────────────────────────
        sa.Column(
            "skill_input",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default="{}",
        ),
        sa.Column(
            "context_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),

        # ── 推演记录 ────────────────────────────────────────────
        sa.Column("sim_decision", sa.String(16), nullable=False, server_default="SKIPPED"),
        sa.Column("sim_predicted_outcome", sa.Text(), nullable=True),
        sa.Column("sim_predicted_side_effects", sa.Text(), nullable=True),
        sa.Column("sim_risk_score", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("sim_confidence", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("sim_rejection_reason", sa.Text(), nullable=True),

        # ── 实际执行结果 ─────────────────────────────────────────
        sa.Column("actual_success", sa.Boolean(), nullable=True),
        sa.Column("actual_result", sa.Text(), nullable=True),
        sa.Column("actual_error", sa.Text(), nullable=True),
        sa.Column("actual_duration_ms", sa.Integer(), nullable=False, server_default="0"),

        # ── 推演准确度 ───────────────────────────────────────────
        sa.Column("sim_was_correct", sa.Boolean(), nullable=True),

        # ── 向量检索（pgvector）──────────────────────────────────
        sa.Column(
            "embedding",
            Vector(_EMBEDDING_DIM),
            nullable=True,
        ),
    )

    # ── 索引 ─────────────────────────────────────────────────────
    op.create_index("ix_sel_skill_name", "skill_execution_logs", ["skill_name"])
    op.create_index("ix_sel_risk_level", "skill_execution_logs", ["risk_level"])
    op.create_index("ix_sel_user_id", "skill_execution_logs", ["user_id"])
    op.create_index("ix_sel_thread_id", "skill_execution_logs", ["thread_id"])
    op.create_index("ix_sel_sim_decision", "skill_execution_logs", ["sim_decision"])
    op.create_index("ix_sel_created_at", "skill_execution_logs", ["created_at"])

    # IVFFlat 余弦相似度索引（需要足够数据后手动重建以优化性能）
    # lists=100 适合 ~10 万条记录；数据量大时执行 REINDEX 调整
    op.execute(
        "CREATE INDEX ix_sel_embedding_ivfflat "
        "ON skill_execution_logs "
        "USING ivfflat (embedding vector_cosine_ops) "
        "WITH (lists = 100)"
    )


def downgrade() -> None:
    op.drop_table("skill_execution_logs")
