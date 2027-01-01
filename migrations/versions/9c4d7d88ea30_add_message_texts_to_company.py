"""add message texts to company

Revision ID: 9c4d7d88ea30
Revises: 72e6a7c0d71c
Create Date: 2027-01-01 15:01:02.952474

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "9c4d7d88ea30"
down_revision: str | Sequence[str] | None = "72e6a7c0d71c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "company",
        sa.Column(
            "messages",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Downgrade schema. The firm's own message texts are lost, and so is which messages
    were opened: the previous code has no such event kind."""
    op.execute("DELETE FROM job_events WHERE kind = 'message_opened'")
    op.drop_column("company", "messages")
