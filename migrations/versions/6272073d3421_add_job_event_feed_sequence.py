"""add job event feed sequence

Revision ID: 6272073d3421
Revises: baf09319a4c3
Create Date: 2026-12-05 00:20:41.784467

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "6272073d3421"
down_revision: str | Sequence[str] | None = "baf09319a4c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema.

    Existing events get their seq in chronological order, then the column becomes
    an identity that continues from there, so the feed's order matches history.
    """
    op.add_column("job_events", sa.Column("seq", sa.BigInteger(), nullable=True))
    op.execute(
        "UPDATE job_events SET seq = ordered.n FROM ("
        "  SELECT id, row_number() OVER (ORDER BY created_at, id) AS n FROM job_events"
        ") AS ordered WHERE job_events.id = ordered.id"
    )
    op.alter_column("job_events", "seq", nullable=False)
    op.execute(
        "DO $$ DECLARE next_seq bigint; BEGIN "
        "SELECT COALESCE(MAX(seq), 0) + 1 INTO next_seq FROM job_events; "
        "EXECUTE format('ALTER TABLE job_events ALTER COLUMN seq "
        "ADD GENERATED ALWAYS AS IDENTITY (START WITH %s)', next_seq); END $$"
    )
    op.create_unique_constraint("job_events_seq_key", "job_events", ["seq"])
    op.add_column("job_events", sa.Column("from_technician_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "job_events_from_technician_id_fkey",
        "job_events",
        "technicians",
        ["from_technician_id"],
        ["id"],
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint("job_events_from_technician_id_fkey", "job_events", type_="foreignkey")
    op.drop_column("job_events", "from_technician_id")
    op.drop_constraint("job_events_seq_key", "job_events", type_="unique")
    op.drop_column("job_events", "seq")
