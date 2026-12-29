"""add payments

Revision ID: 968f1f3ff279
Revises: a424b196be80
Create Date: 2026-12-29 21:00:00.406600

Downgrading drops the recorded payments.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "968f1f3ff279"
down_revision: str | Sequence[str] | None = "a424b196be80"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "payments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("amount_kurus", sa.Integer(), nullable=False),
        sa.Column("method", sa.String(length=10), nullable=False),
        sa.Column("received_on", sa.Date(), nullable=False),
        sa.Column("note", sa.String(length=300), nullable=True),
        sa.Column("recorded_by", sa.String(length=100), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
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
            nullable=False,
        ),
        sa.CheckConstraint("method IN ('cash', 'card', 'transfer')", name="method_known"),
        sa.CheckConstraint("amount_kurus > 0", name="amount_positive"),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_payments_job_id"), "payments", ["job_id"], unique=False)
    op.create_index(op.f("ix_payments_received_on"), "payments", ["received_on"], unique=False)
    op.add_column(
        "jobs", sa.Column("paid_kurus", sa.Integer(), server_default=sa.text("0"), nullable=False)
    )
    op.create_check_constraint(
        "paid_within_fee", "jobs", "paid_kurus >= 0 AND paid_kurus <= COALESCE(fee_kurus, 0)"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint("paid_within_fee", "jobs", type_="check")
    op.drop_column("jobs", "paid_kurus")
    op.drop_index(op.f("ix_payments_received_on"), table_name="payments")
    op.drop_index(op.f("ix_payments_job_id"), table_name="payments")
    op.drop_table("payments")
