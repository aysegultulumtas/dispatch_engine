"""soft delete technicians and jobs

Revision ID: b62adf452d5d
Revises: a6694a56d256
Create Date: 2026-12-20 01:27:27.468242

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b62adf452d5d"
down_revision: str | Sequence[str] | None = "a6694a56d256"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("jobs", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("technicians", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Downgrade schema. Lossy on purpose: removed rows come back into view, and the
    edit and delete events go, since the previous code has no such event kinds."""
    op.execute("DELETE FROM job_events WHERE kind IN ('edited', 'deleted')")
    op.drop_column("technicians", "deleted_at")
    op.drop_column("jobs", "deleted_at")
