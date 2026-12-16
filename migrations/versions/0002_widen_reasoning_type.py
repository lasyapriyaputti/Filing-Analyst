"""Widen eval_questions.reasoning_type for full FinanceBench question_reasoning labels.

Revision ID: 0002_widen_reasoning_type
Revises: 0001_core
Create Date: 2026-12-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_widen_reasoning_type"
down_revision: str | Sequence[str] | None = "0001_core"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "eval_questions",
        "reasoning_type",
        existing_type=sa.String(60),
        type_=sa.String(160),
        existing_nullable=True,
    )


def downgrade() -> None:
    op.alter_column(
        "eval_questions",
        "reasoning_type",
        existing_type=sa.String(160),
        type_=sa.String(60),
        existing_nullable=True,
    )
