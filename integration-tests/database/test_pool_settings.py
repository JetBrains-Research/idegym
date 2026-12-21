"""Per-connection PostgreSQL timeouts that every pooled connection carries, against a real server."""

import asyncio
from collections.abc import AsyncIterator, Callable

import pytest
from idegym.api.config import SQLAlchemyConfig
from idegym.orchestrator.database import database
from idegym.orchestrator.database.database import connect_db_engine
from idegym.orchestrator.migration_manager import MIGRATION_LOCK_ID, MigrationManager
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

pytestmark = pytest.mark.integration

SETTINGS = ("lock_timeout", "statement_timeout", "idle_in_transaction_session_timeout", "application_name")


@pytest.fixture
async def create_engine(db_url: str, monkeypatch) -> AsyncIterator[Callable[..., AsyncEngine]]:
    """Build engines through ``connect_db_engine``, the path the orchestrator and watcher take."""
    # connect_db_engine replaces the module-global session factory; put the original back afterwards.
    monkeypatch.setattr(database, "SessionFactory", database.SessionFactory)
    engines: list[AsyncEngine] = []

    def create(**fields) -> AsyncEngine:
        engine = connect_db_engine(db_url, SQLAlchemyConfig(pool_size=2, max_overflow=0, **fields))
        engines.append(engine)
        return engine

    yield create

    for engine in engines:
        await engine.dispose()


async def show_settings(conn: AsyncConnection) -> dict[str, str]:
    return {name: (await conn.execute(text(f"SHOW {name}"))).scalar_one() for name in SETTINGS}


async def test_pooled_connections_carry_the_default_timeouts(create_engine):
    engine = create_engine()
    expected = {
        "lock_timeout": "10s",
        "statement_timeout": "30s",
        "idle_in_transaction_session_timeout": "1min",
        "application_name": "idegym-orchestrator",
    }

    async with engine.connect() as conn:
        assert await show_settings(conn) == expected
        await conn.rollback()
    # The settings belong to the connection, so a second checkout of the same one still has them.
    async with engine.connect() as conn:
        assert await show_settings(conn) == expected


async def test_configured_values_reach_the_server(create_engine):
    engine = create_engine(
        lock_timeout_ms=1500,
        statement_timeout_ms=2500,
        idle_in_transaction_timeout_ms=3500,
        application_name="idegym-watcher",
    )

    async with engine.connect() as conn:
        assert await show_settings(conn) == {
            "lock_timeout": "1500ms",
            "statement_timeout": "2500ms",
            "idle_in_transaction_session_timeout": "3500ms",
            "application_name": "idegym-watcher",
        }


async def test_zero_disables_each_timeout(create_engine):
    engine = create_engine(lock_timeout_ms=0, statement_timeout_ms=0, idle_in_transaction_timeout_ms=0)

    async with engine.connect() as conn:
        settings = await show_settings(conn)

    assert settings["lock_timeout"] == "0"
    assert settings["statement_timeout"] == "0"
    assert settings["idle_in_transaction_session_timeout"] == "0"


async def test_statement_timeout_cancels_a_long_statement(create_engine):
    engine = create_engine(statement_timeout_ms=200)

    async with engine.connect() as conn:
        with pytest.raises(DBAPIError, match="statement timeout"):
            await conn.execute(text("SELECT pg_sleep(2)"))


async def test_lock_timeout_fails_a_statement_waiting_on_a_lock(create_engine):
    engine = create_engine(lock_timeout_ms=200)

    async with engine.connect() as holder, engine.connect() as waiter:
        await holder.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": MIGRATION_LOCK_ID + 1})
        with pytest.raises(DBAPIError, match="lock timeout"):
            await waiter.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": MIGRATION_LOCK_ID + 1})


async def test_session_idle_in_a_transaction_is_terminated_and_the_pool_recovers(create_engine):
    engine = create_engine(idle_in_transaction_timeout_ms=500)

    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))  # opens the transaction
        await asyncio.sleep(1.5)
        with pytest.raises(DBAPIError):
            await conn.execute(text("SELECT 1"))

    # The terminated connection is invalidated rather than handed out again.
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1


async def test_migration_lock_outlives_the_idle_in_transaction_timeout(create_engine, db_url: str):
    engine = create_engine(idle_in_transaction_timeout_ms=500)
    manager = MigrationManager(engine=engine, db_url=db_url)

    async with manager._advisory_lock() as lock_connection:
        assert lock_connection is not None
        await asyncio.sleep(1.5)
        # migrate_to reads the current revision on the lock connection after waiting; it must still be alive.
        assert (await lock_connection.execute(text("SELECT 1"))).scalar_one() == 1
    # Leaving the block ran pg_advisory_unlock on the same session, so the lock is free again.

    async with engine.connect() as conn:
        acquired = (
            await conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID})
        ).scalar_one()
        assert acquired is True
        await conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": MIGRATION_LOCK_ID})
