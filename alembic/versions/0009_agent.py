"""agent: customer accounts and tool steps

Revision ID: 0009_agent
Revises: 0008_answers
Create Date: 2026-12-01

"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "0009_agent"
down_revision: str | None = "0008_answers"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # Nullable, so existing members need no value: they simply have nothing to look up.
    op.add_column(
        "workspace_members", sa.Column("account_ref", sa.String(length=100), nullable=True)
    )
    op.add_column("answers", sa.Column("account_ref", sa.String(length=100), nullable=True))
    op.add_column("answers", sa.Column("agent_version", sa.String(length=32), nullable=True))
    op.create_table(
        "answer_steps",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("answer_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("tool", sa.String(length=64), nullable=False),
        sa.Column("args", JSONB(), nullable=False),
        sa.Column("label", sa.String(length=8), nullable=True),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("result", sa.Text(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        # Steps go with their answer, and answers with their workspace or ticket.
        sa.ForeignKeyConstraint(["answer_id"], ["answers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_answer_steps_answer_id", "answer_steps", ["answer_id"])


def downgrade() -> None:
    op.drop_table("answer_steps")
    op.drop_column("answers", "agent_version")
    op.drop_column("answers", "account_ref")
    op.drop_column("workspace_members", "account_ref")
