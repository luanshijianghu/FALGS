"""002 长期记忆向量表与 IVFFlat 索引

Revision ID: 002
Revises: 001
Create Date: 2026-03-28

"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "002"
down_revision = "001"
branch_labels = None
depends_on = None

EMBEDDING_DIM = 1536


def upgrade() -> None:
    # 确保 pgvector 扩展已启用
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")

    # ── long_term_memory ─────────────────────────────────────
    op.create_table(
        "long_term_memory",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("uuid_generate_v4()")),
        sa.Column("user_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding", sa.Text(), nullable=True),   # 用 TEXT 存储 pgvector，Alembic 不直接支持 vector 类型
        sa.Column("memory_type", sa.String(32), nullable=False, server_default="fact"),
        sa.Column("importance_score", sa.Numeric(4, 3), nullable=False, server_default="0.500"),
        sa.Column("is_archived", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("source_thread_id", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )

    # 将 embedding 列改为 vector 类型（Alembic 不原生支持，使用 execute）
    op.execute(f"ALTER TABLE long_term_memory ALTER COLUMN embedding TYPE vector({EMBEDDING_DIM}) USING NULL;")

    op.create_index("ix_long_term_memory_user_id", "long_term_memory", ["user_id"])
    op.create_index("ix_long_term_memory_source_thread", "long_term_memory", ["source_thread_id"])
    op.create_index("ix_long_term_memory_memory_type", "long_term_memory", ["memory_type"])

    # IVFFlat 余弦相似度索引（聚类数 = 100）
    op.execute(f"""
        CREATE INDEX ix_long_term_memory_embedding
        ON long_term_memory
        USING ivfflat (embedding vector_cosine_ops)
        WITH (lists = 100);
    """)

    # updated_at 触发器
    op.execute("""
        CREATE TRIGGER update_long_term_memory_updated_at
            BEFORE UPDATE ON long_term_memory
            FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS update_long_term_memory_updated_at ON long_term_memory;")
    op.drop_table("long_term_memory")
