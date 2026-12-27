"""add service reports and company

Revision ID: 5ab337147108
Revises: ee424ec62196
Create Date: 2026-12-27 20:17:34.433295

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5ab337147108"
down_revision: str | Sequence[str] | None = "ee424ec62196"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "company",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("address", sa.String(length=200), nullable=True),
        sa.Column("phone", sa.String(length=30), nullable=True),
        sa.Column("email", sa.String(length=254), nullable=True),
        sa.Column("slip_note", sa.String(length=1500), nullable=True),
        sa.CheckConstraint("id = 1", name="single_row"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.add_column("jobs", sa.Column("work_done", sa.String(length=2000), nullable=True))
    op.add_column("jobs", sa.Column("device", sa.String(length=200), nullable=True))
    op.add_column(
        "jobs",
        sa.Column("under_warranty", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("jobs", sa.Column("fee_kurus", sa.Integer(), nullable=True))
    op.add_column("jobs", sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True))
    # Autogenerate does not see check constraints.
    op.create_check_constraint("fee_not_negative", "jobs", "fee_kurus IS NULL OR fee_kurus >= 0")


def downgrade() -> None:
    """Downgrade schema. Filed service reports and the company details are lost."""
    op.drop_constraint("fee_not_negative", "jobs", type_="check")
    op.execute("DELETE FROM job_events WHERE kind = 'reported'")
    op.drop_column("jobs", "completed_at")
    op.drop_column("jobs", "fee_kurus")
    op.drop_column("jobs", "under_warranty")
    op.drop_column("jobs", "device")
    op.drop_column("jobs", "work_done")
    op.drop_table("company")
