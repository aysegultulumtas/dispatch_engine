"""add unfinished visits and follow-ups

Revision ID: bc6edf6ecd94
Revises: 52c9706332d3
Create Date: 2027-01-02 02:40:15.114228

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "bc6edf6ecd94"
down_revision: str | Sequence[str] | None = "52c9706332d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema. Every job completed so far is taken as done, as it was meant."""
    op.add_column(
        "jobs",
        sa.Column("awaiting_parts", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("jobs", sa.Column("follows_job_id", sa.Uuid(), nullable=True))
    op.add_column("jobs", sa.Column("follows_outcome", sa.String(length=20), nullable=True))
    op.add_column("jobs", sa.Column("outcome", sa.String(length=20), nullable=True))
    op.create_index(op.f("ix_jobs_follows_job_id"), "jobs", ["follows_job_id"], unique=False)
    op.create_foreign_key("jobs_follows_job_id_fkey", "jobs", "jobs", ["follows_job_id"], ["id"])
    # Autogenerate does not see check constraints.
    op.create_check_constraint(
        "outcome_of_a_completed_job", "jobs", "outcome IS NULL OR status = 'completed'"
    )
    op.create_check_constraint(
        "follows_job_and_outcome_together",
        "jobs",
        "(follows_job_id IS NULL) = (follows_outcome IS NULL)",
    )


def downgrade() -> None:
    """Downgrade schema. Lossy on purpose: a visit that did not finish the work counts as
    completed again, and its follow-up is one more waiting job. Runs that left a job waiting
    for its part say "not fitted" instead: the previous code cannot read the new reason, and
    one such run would break its whole list of runs."""
    op.execute(
        """
        UPDATE dispatch_runs
        SET report = jsonb_set(report, '{unplaced}', (
            SELECT jsonb_agg(
                CASE WHEN job ->> 'reason' = 'awaiting_parts'
                     THEN jsonb_set(job, '{reason}', '"not_fitted"')
                     ELSE job END
                ORDER BY position
            )
            FROM jsonb_array_elements(report -> 'unplaced') WITH ORDINALITY AS t (job, position)
        ))
        WHERE report -> 'unplaced' @> '[{"reason": "awaiting_parts"}]'
        """
    )
    op.drop_constraint("follows_job_and_outcome_together", "jobs", type_="check")
    op.drop_constraint("outcome_of_a_completed_job", "jobs", type_="check")
    op.drop_constraint("jobs_follows_job_id_fkey", "jobs", type_="foreignkey")
    op.drop_index(op.f("ix_jobs_follows_job_id"), table_name="jobs")
    op.drop_column("jobs", "outcome")
    op.drop_column("jobs", "follows_outcome")
    op.drop_column("jobs", "follows_job_id")
    op.drop_column("jobs", "awaiting_parts")
