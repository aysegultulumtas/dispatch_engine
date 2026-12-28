"""add customer devices and maintenance visits

Revision ID: a424b196be80
Revises: 5ab337147108
Create Date: 2026-12-28 14:43:55.440600

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a424b196be80"
down_revision: str | Sequence[str] | None = "5ab337147108"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "devices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("skill", sa.String(length=100), nullable=False),
        sa.Column("serial_number", sa.String(length=60), nullable=True),
        sa.Column("warranty_until", sa.Date(), nullable=True),
        sa.Column("interval_months", sa.Integer(), nullable=True),
        sa.Column("last_maintenance_on", sa.Date(), nullable=True),
        sa.Column("next_due_on", sa.Date(), nullable=True),
        sa.Column("notes", sa.String(length=500), nullable=True),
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
        sa.CheckConstraint(
            "interval_months IS NULL OR interval_months > 0", name="interval_positive"
        ),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_devices_customer_id"), "devices", ["customer_id"], unique=False)
    op.create_index(op.f("ix_devices_next_due_on"), "devices", ["next_due_on"], unique=False)
    op.add_column("jobs", sa.Column("device_id", sa.Uuid(), nullable=True))
    op.add_column("jobs", sa.Column("device_label", sa.String(length=170), nullable=True))
    op.add_column(
        "jobs",
        sa.Column("maintenance", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.create_index(op.f("ix_jobs_device_id"), "jobs", ["device_id"], unique=False)
    op.create_foreign_key("jobs_device_id_fkey", "jobs", "devices", ["device_id"], ["id"])


def downgrade() -> None:
    """Downgrade schema. Lossy on purpose: the device records and the maintenance
    dates go; every job keeps its title and history."""
    op.drop_constraint("jobs_device_id_fkey", "jobs", type_="foreignkey")
    op.drop_index(op.f("ix_jobs_device_id"), table_name="jobs")
    op.drop_column("jobs", "maintenance")
    op.drop_column("jobs", "device_label")
    op.drop_column("jobs", "device_id")
    op.drop_index(op.f("ix_devices_next_due_on"), table_name="devices")
    op.drop_index(op.f("ix_devices_customer_id"), table_name="devices")
    op.drop_table("devices")
