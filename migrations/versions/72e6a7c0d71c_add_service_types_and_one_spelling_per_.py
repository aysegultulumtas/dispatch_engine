"""add service types and one spelling per skill

Revision ID: 72e6a7c0d71c
Revises: 968f1f3ff279
Create Date: 2027-01-01 13:29:53.149433

"""

import unicodedata
from collections import Counter, defaultdict
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "72e6a7c0d71c"
down_revision: str | Sequence[str] | None = "968f1f3ff279"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_technicians = sa.table(
    "technicians", sa.column("id", sa.Uuid), sa.column("skills", sa.ARRAY(sa.String))
)
_single = [sa.table(name, sa.column("skill", sa.String)) for name in ("devices", "jobs")]


def _key(skill: str) -> str:
    """domain/skills.py match_key as it was when this was written."""
    folded = unicodedata.normalize("NFKD", skill.casefold()).replace("ı", "i")
    return "".join(c for c in folded if c.isalnum())


def _merge_spellings(conn: sa.Connection) -> None:
    """ "Kombi" and "KOMBİ" become whichever most technicians have, else most rows.
    Not written to job_events: the work asked for is the same."""
    team: Counter[str] = Counter()
    rows: Counter[str] = Counter()
    technicians = conn.execute(sa.select(_technicians.c.id, _technicians.c.skills)).all()
    for _, skills in technicians:
        team.update(skills)
    for table in _single:
        used = sa.select(table.c.skill, sa.func.count()).group_by(table.c.skill)
        rows.update({skill: count for skill, count in conn.execute(used)})

    alike: defaultdict[str, set[str]] = defaultdict(set)
    for skill in {*team, *rows}:
        alike[_key(skill) or skill].add(skill)
    written: dict[str, str] = {}
    for spellings in alike.values():
        best = min(spellings, key=lambda s: (-team[s], -rows[s], s))
        written |= dict.fromkeys(spellings, " ".join(best.split()) or best)

    for technician_id, skills in technicians:
        merged = sorted({written[s] for s in skills})
        if merged != sorted(skills):
            row = _technicians.c.id == technician_id
            conn.execute(sa.update(_technicians).where(row).values(skills=merged))
    for old, new in written.items():
        if old != new:
            for table in _single:
                conn.execute(sa.update(table).where(table.c.skill == old).values(skill=new))


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "service_types",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("skill", sa.String(length=100), nullable=False),
        sa.Column("duration_min", sa.Integer(), nullable=False),
        sa.Column("fee_kurus", sa.Integer(), nullable=True),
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
        sa.CheckConstraint("duration_min > 0", name="duration_positive"),
        sa.CheckConstraint("fee_kurus IS NULL OR fee_kurus >= 0", name="fee_not_negative"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.add_column("jobs", sa.Column("quoted_fee_kurus", sa.Integer(), nullable=True))
    # Autogenerate does not see check constraints.
    op.create_check_constraint(
        "quote_not_negative", "jobs", "quoted_fee_kurus IS NULL OR quoted_fee_kurus >= 0"
    )
    _merge_spellings(op.get_bind())


def downgrade() -> None:
    """Downgrade schema. The service types and quoted fees are lost. Skills keep the
    one spelling: which row had which is not remembered, and nothing needs it."""
    op.drop_constraint("quote_not_negative", "jobs", type_="check")
    op.drop_column("jobs", "quoted_fee_kurus")
    op.drop_table("service_types")
