"""add technician time off

Revision ID: 52c9706332d3
Revises: 9c4d7d88ea30
Create Date: 2027-01-02 01:03:27.938864

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "52c9706332d3"
down_revision: str | Sequence[str] | None = "9c4d7d88ea30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema. Everybody starts with no break and no days off, as they work now."""
    op.add_column("technicians", sa.Column("break_start", sa.Time(), nullable=True))
    op.add_column("technicians", sa.Column("break_end", sa.Time(), nullable=True))
    op.add_column(
        "technicians",
        sa.Column(
            "days_off", sa.ARRAY(sa.SmallInteger()), server_default=sa.text("'{}'"), nullable=False
        ),
    )
    op.create_check_constraint(
        "break_is_inside_shift",
        "technicians",
        "(break_start IS NULL) = (break_end IS NULL) AND (break_start IS NULL OR "
        "(break_start >= shift_start AND break_end > break_start AND break_end <= shift_end))",
    )
    op.create_check_constraint(
        "days_off_are_weekdays", "technicians", "days_off <@ '{1,2,3,4,5,6,7}'"
    )
    op.create_table(
        "technician_leaves",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("technician_id", sa.Uuid(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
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
        sa.CheckConstraint("ends_at > starts_at", name="leave_ends_after_start"),
        sa.ForeignKeyConstraint(["technician_id"], ["technicians.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_technician_leaves_technician_id"),
        "technician_leaves",
        ["technician_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema. Breaks, days off and leave are lost. Runs that left a job waiting
    because of leave say "outside shifts" instead: the previous code cannot read the new
    reason, and one such run would break its whole list of runs."""
    op.execute(
        """
        UPDATE dispatch_runs
        SET report = jsonb_set(report, '{unplaced}', (
            SELECT jsonb_agg(
                CASE WHEN job ->> 'reason' = 'on_leave'
                     THEN jsonb_set(job, '{reason}', '"outside_shifts"')
                     ELSE job END
                ORDER BY position
            )
            FROM jsonb_array_elements(report -> 'unplaced') WITH ORDINALITY AS t (job, position)
        ))
        WHERE report -> 'unplaced' @> '[{"reason": "on_leave"}]'
        """
    )
    op.drop_index(op.f("ix_technician_leaves_technician_id"), table_name="technician_leaves")
    op.drop_table("technician_leaves")
    op.drop_constraint("days_off_are_weekdays", "technicians", type_="check")
    op.drop_constraint("break_is_inside_shift", "technicians", type_="check")
    op.drop_column("technicians", "days_off")
    op.drop_column("technicians", "break_end")
    op.drop_column("technicians", "break_start")
