"""remove skill code column

Revision ID: 003
Revises: 002
Create Date: 2026-03-29

"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "003"
down_revision = "002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("skills_registry", "code")


def downgrade() -> None:
    op.add_column(
        "skills_registry",
        sa.Column("code", sa.Text(), nullable=True),
    )
