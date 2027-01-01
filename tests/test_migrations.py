"""Migrations that rewrite rows, run for real on the disposable dispatch_test database
(same skip/CI policy as test_postgres_repository.py). CI also rolls every migration
back and forward; that says nothing about what happens to the data."""

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://dispatch:dispatch@localhost:5432/dispatch_test"
)
BEFORE = "968f1f3ff279"  # the last revision that took a skill any way it was typed


def run(*statements: sa.Executable) -> list[list[sa.Row[tuple[object, ...]]]]:
    """The statements in one transaction; the rows of those that return any."""

    async def execute() -> list[list[sa.Row[tuple[object, ...]]]]:
        engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                results = [await conn.execute(statement) for statement in statements]
                return [list(r.all()) for r in results if r.returns_rows]
        finally:
            await engine.dispose()

    return asyncio.run(execute())


@pytest.fixture
def alembic(monkeypatch: pytest.MonkeyPatch) -> Iterator[Config]:
    try:
        run(sa.text("SELECT 1"))
    except OSError as exc:
        if os.environ.get("CI"):
            pytest.fail(f"Postgres required in CI but unreachable: {exc}")
        pytest.skip(f"Postgres not reachable: {exc}")
    # migrations/env.py reads it when a command starts. No .ini file either: that
    # would also replace the test run's logging.
    monkeypatch.setattr("dispatch_engine.infra.db.DATABASE_URL", TEST_DATABASE_URL)
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent.parent / "migrations"))
    yield config
    command.downgrade(config, "base")
    run(sa.text("DROP TABLE alembic_version"))


def test_different_spellings_of_a_skill_become_one(alembic: Config) -> None:
    command.upgrade(alembic, BEFORE)
    team = sa.table(
        "technicians",
        sa.column("id", sa.Uuid),
        sa.column("name", sa.String),
        sa.column("max_jobs", sa.Integer),
        sa.column("skills", sa.ARRAY(sa.String)),
    )
    skills = {
        "a": ["KOMBİ", "klima"],
        "b": ["Kombi", "su arıtma"],
        "c": ["Kombi", "kombi ", "Klima"],  # one skill written twice on one person
        "d": ["elektrik"],
    }
    ids = {name: uuid4() for name in skills}
    customer = uuid4()
    run(
        *(
            sa.insert(team).values(id=ids[name], name=name, max_jobs=5, skills=written)
            for name, written in skills.items()
        ),
        sa.text("INSERT INTO customers (id, name) VALUES (:id, 'Ali')").bindparams(id=customer),
        *(
            sa.text(
                "INSERT INTO devices (id, customer_id, name, skill) VALUES (:id, :owner, :s, :s)"
            ).bindparams(id=uuid4(), owner=customer, s=written)
            for written in ("kombi", "SU ARITMA", "asansör")
        ),
        *(
            sa.text(
                "INSERT INTO jobs (id, title, skill, status) VALUES (:id, :s, :s, :status)"
            ).bindparams(id=uuid4(), s=written, status=status)
            for written, status in (
                ("KOMBI", "pending"),
                ("Klima", "completed"),
                ("çatı", "pending"),
            )
        ),
    )

    def stored() -> tuple[dict[object, object], dict[object, object], dict[object, object]]:
        found = run(
            sa.select(team.c.name, team.c.skills),
            # The name holds what was typed, to find the row by.
            sa.text("SELECT name, skill FROM devices"),
            sa.text("SELECT title, skill FROM jobs"),
        )
        people, devices, jobs = ({row[0]: row[1] for row in rows} for rows in found)
        return people, devices, jobs

    merged = (
        # "Kombi" is how most of the team has it; "klima" and "Klima" tie, and the
        # same one wins every time.
        {
            "a": ["Klima", "Kombi"],
            "b": ["Kombi", "su arıtma"],
            "c": ["Klima", "Kombi"],
            "d": ["elektrik"],
        },
        {"kombi": "Kombi", "SU ARITMA": "su arıtma", "asansör": "asansör"},
        {"KOMBI": "Kombi", "Klima": "Klima", "çatı": "çatı"},
    )
    command.upgrade(alembic, "head")
    assert stored() == merged

    # Back and forward again: the old spellings are gone, which hurts nobody.
    command.downgrade(alembic, BEFORE)
    assert stored() == merged
    command.upgrade(alembic, "head")
    assert stored() == merged


def test_undoing_messages_leaves_a_history_the_older_code_can_read(alembic: Config) -> None:
    """It knows no such event: one left behind would break that job's history and
    the live feed of every screen."""
    command.upgrade(alembic, "head")
    job = uuid4()
    run(
        sa.text(
            "INSERT INTO jobs (id, title, skill, status) VALUES (:id, 'x', 'x', 'pending')"
        ).bindparams(id=job),
        *(
            sa.text(
                "INSERT INTO job_events (id, job_id, kind, from_status, to_status, actor)"
                " VALUES (:id, :job, :kind, 'pending', 'pending', 'x')"
            ).bindparams(id=uuid4(), job=job, kind=kind)
            for kind in ("created", "message_opened")
        ),
        sa.text("INSERT INTO company (id, name, messages) VALUES (1, 'Ada', '{\"done\": \"x\"}')"),
    )

    command.downgrade(alembic, "72e6a7c0d71c")
    [kinds, companies] = run(
        sa.text("SELECT kind FROM job_events"), sa.text("SELECT name FROM company")
    )
    assert ([k for (k,) in kinds], [n for (n,) in companies]) == (["created"], ["Ada"])

    command.upgrade(alembic, "head")  # the standard texts again
    assert run(sa.text("SELECT messages FROM company"))[0][0][0] == {}
