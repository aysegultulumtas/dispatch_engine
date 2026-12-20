"""add customers

Revision ID: ee424ec62196
Revises: b62adf452d5d
Create Date: 2026-12-20 23:15:41.933008

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ee424ec62196"
down_revision: str | Sequence[str] | None = "b62adf452d5d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "customers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("phone", sa.String(length=30), nullable=True),
        sa.Column("address", sa.String(length=200), nullable=True),
        sa.Column("lat", sa.Float(), nullable=True),
        sa.Column("lng", sa.Float(), nullable=True),
        sa.Column("notes", sa.String(length=1000), nullable=True),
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
        sa.CheckConstraint("(lat IS NULL) = (lng IS NULL)", name="lat_lng_together"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.add_column("jobs", sa.Column("customer_id", sa.Uuid(), nullable=True))
    op.create_index(op.f("ix_jobs_customer_id"), "jobs", ["customer_id"], unique=False)
    op.create_foreign_key("jobs_customer_id_fkey", "jobs", "customers", ["customer_id"], ["id"])


def downgrade() -> None:
    """Downgrade schema. Lossy on purpose: the records and the links go; every job
    still has its own copy of the name, phone and address."""
    op.drop_constraint("jobs_customer_id_fkey", "jobs", type_="foreignkey")
    op.drop_index(op.f("ix_jobs_customer_id"), table_name="jobs")
    op.drop_column("jobs", "customer_id")
    op.drop_table("customers")
