"""Up/down round-trip coverage for every Alembic revision against real PostgreSQL.

The rest of this suite builds the schema with ``Base.metadata.create_all``, so the
migrations were never executed by any test — and a release rollback now depends on them.

Each test gets a throwaway database inside the shared container: Alembic owns the whole
schema here, including dropping it, so it cannot share the ORM-created one.
"""

from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import uuid4

import pytest
from idegym.api.exceptions import MigrationError
from idegym.orchestrator.database.models import Base
from idegym.orchestrator.migration_manager import (
    BASE_REVISION,
    MIGRATION_LOCK_ID,
    MigrationDirection,
    MigrationManager,
)
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

# Stands in for a database migrated by a newer image than the one running. Must never collide
# with a real revision id, hence the shape rather than a plausible next number.
UNKNOWN_NEWER_REVISION = "9x9-from-the-future"

CLIENT_ID = "11111111-1111-1111-1111-111111111111"
PREPARE_REQUEST_ID = "22222222-2222-2222-2222-222222222222"

# Tables each revision adds, checked as the schema is walked up and down.
TABLES_BY_REVISION = {
    "001": {"clients", "servers", "resource_limit_rules", "job_statuses", "async_operations"},
    "002": {"snapshot_prepare_requests", "snapshots", "snapshot_jobs"},
    "003": set(),
    "004": set(),
    "005": set(),
    "006": set(),
    "007": set(),
    "008": set(),
}

# Columns revision 003 adds, and whose data its downgrade deliberately discards.
COLUMNS_ADDED_BY_003 = {
    "servers": {"details", "max_restarts", "snapshot_id"},
    "snapshots": {"pod_snapshot_name"},
}

# Same for 004, which persists build contexts.
COLUMNS_ADDED_BY_004 = {
    "job_statuses": {"build_context"},
}

# Same for 005, which adds the keepalive hold.
COLUMNS_ADDED_BY_005 = {
    "servers": {"keepalive_until"},
}

# Same for 006, which marks operations whose payloads retention cleared.
COLUMNS_ADDED_BY_006 = {
    "async_operations": {"payloads_expired_at"},
}

# Same for 007, which stores the idempotency key a client sent with a request.
COLUMNS_ADDED_BY_007 = {
    "async_operations": {"idempotency_key", "request_hash"},
}

# Same for 008, which stores each operation's lease, attempts and deadline.
COLUMNS_ADDED_BY_008 = {
    "async_operations": {"attempts", "lease_owner", "lease_expires_at", "deadline_at", "last_error"},
}

RETENTION_INDEXES = ("ix_async_operations_terminal_finished", "ix_async_operations_payload_retention")
IDEMPOTENCY_INDEX = "uq_async_operations_client_idempotency_key"
LEASE_INDEX = "ix_async_operations_active_lease"
ASYNC_OPERATION_INDEXES = (*RETENTION_INDEXES, IDEMPOTENCY_INDEX, LEASE_INDEX)


@pytest.fixture
def migration_db_url(db_url: str) -> Iterator[str]:
    """Create a database only this test uses, and drop it afterwards."""
    database = f"migrations_{uuid4().hex[:12]}"
    admin_url = db_url.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
    # CREATE/DROP DATABASE cannot run inside a transaction.
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{database}"'))
        try:
            yield db_url.rsplit("/", 1)[0] + f"/{database}"
        finally:
            with admin_engine.connect() as conn:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'))
    finally:
        admin_engine.dispose()


@pytest.fixture
async def manager(migration_db_url: str) -> AsyncIterator[MigrationManager]:
    engine = create_async_engine(migration_db_url, pool_size=1, max_overflow=0)
    try:
        yield MigrationManager(engine=engine, db_url=migration_db_url)
    finally:
        await engine.dispose()


async def table_names(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        return set(await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names()))


async def column_names(engine: AsyncEngine, table: str) -> set[str]:
    async with engine.connect() as conn:
        columns = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_columns(table))
    return {column["name"] for column in columns}


async def execute(engine: AsyncEngine, statement: str, **parameters: Any) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(statement), parameters)


async def scalar(engine: AsyncEngine, statement: str) -> Any:
    async with engine.connect() as conn:
        return (await conn.execute(text(statement))).scalar()


async def execute_outside_transaction(engine: AsyncEngine, statement: str) -> None:
    async with engine.connect() as conn:
        autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await autocommit.execute(text(statement))


async def index_definitions(engine: AsyncEngine) -> dict[str, str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT indexname, indexdef FROM pg_indexes WHERE indexname = ANY(:names)"),
            {"names": list(ASYNC_OPERATION_INDEXES)},
        )
        return {name: definition for name, definition in rows}


async def seed_revision_001(engine: AsyncEngine) -> None:
    await execute(
        engine,
        "INSERT INTO clients (id, name, namespace, created_at, last_heartbeat_time, availability, nodes_count)"
        " VALUES (:id, 'round-trip', 'idegym', 1, 1, 'AVAILABLE', 1)",
        id=CLIENT_ID,
    )
    await execute(
        engine,
        "INSERT INTO servers (client_id, client_name, server_name, generated_name, namespace, created_at,"
        " last_heartbeat_time, availability, image_tag, cpu, ram)"
        " VALUES (:client_id, 'round-trip', 'srv', 'srv-abc', 'idegym', 1, 1, 'AVAILABLE', 'tag', 1.0, 2.0)",
        client_id=CLIENT_ID,
    )
    await execute(
        engine,
        "INSERT INTO async_operations (request_type, status, request, result, client_id, scheduled_at,"
        " started_at, finished_at) VALUES ('START_SERVER', 'SUCCEEDED', '{}', '{}', :client_id, 1, 2, 3)",
        client_id=CLIENT_ID,
    )


async def seed_revision_002(engine: AsyncEngine) -> None:
    await execute(
        engine,
        "INSERT INTO snapshot_prepare_requests (id, total_requested, succeeded, failed, created_at, updated_at)"
        " VALUES (:id, 1, 0, 0, 1, 1)",
        id=PREPARE_REQUEST_ID,
    )
    await execute(
        engine,
        "INSERT INTO snapshots (snapshot_name, request_hash, namespace, image_tag, server_name, server_kind,"
        " created_at, updated_at) VALUES ('snap', 'hash', 'idegym', 'tag', 'srv', 'idegym', 1, 1)",
    )
    await execute(
        engine,
        "INSERT INTO snapshot_jobs (job_id, status, request_hash, request, snapshot_id, prepare_request_id,"
        " created_at, updated_at)"
        " VALUES ('job', 'SUCCESS', 'hash', '{}', (SELECT id FROM snapshots LIMIT 1), :prepare_request_id, 1, 1)",
        prepare_request_id=PREPARE_REQUEST_ID,
    )


async def seed_revision_003(engine: AsyncEngine) -> None:
    await execute(
        engine,
        "UPDATE servers SET details = 'crashed once', max_restarts = 3, snapshot_id = 'group-1'",
    )
    await execute(engine, "UPDATE snapshots SET pod_snapshot_name = 'pod-snapshot-1'")


async def seed_revision_004(engine: AsyncEngine) -> None:
    await execute(
        engine,
        "INSERT INTO job_statuses (job_name, tag, build_context)"
        " VALUES ('build-id', 'image:tag', 'cloudbuild_gke://project/region/build-id')",
    )


async def seed_revision_005(engine: AsyncEngine) -> None:
    await execute(engine, "UPDATE servers SET keepalive_until = 1")


async def seed_revision_006(engine: AsyncEngine) -> None:
    await execute(engine, "UPDATE async_operations SET request = NULL, result = NULL, payloads_expired_at = 4")


async def seed_revision_007(engine: AsyncEngine) -> None:
    await execute(engine, "UPDATE async_operations SET idempotency_key = 'retry-1', request_hash = 'hash'")


async def seed_revision_008(engine: AsyncEngine) -> None:
    await execute(
        engine,
        "UPDATE async_operations SET attempts = 2, lease_owner = 'pod-a:1', lease_expires_at = 5,"
        " deadline_at = 6, last_error = 'timed out'",
    )


SEEDS = {
    "001": seed_revision_001,
    "002": seed_revision_002,
    "003": seed_revision_003,
    "004": seed_revision_004,
    "005": seed_revision_005,
    "006": seed_revision_006,
    "007": seed_revision_007,
    "008": seed_revision_008,
}


async def test_round_trip_through_every_revision(manager: MigrationManager):
    """Walk base -> head one revision at a time with data in place, then walk back down.

    Seeding at each revision is what makes it meaningful: an empty schema reverts cleanly
    even when the SQL would fail on a populated one.
    """
    engine = manager.engine
    chain = manager.revision_chain()
    assert chain == ["001", "002", "003", "004", "005", "006", "007", "008"], (
        "update this test's per-revision expectations"
    )

    expected_tables: set[str] = set()
    for revision in chain:
        plan = await manager.migrate_to(revision)
        assert plan.direction is MigrationDirection.UPGRADE
        assert await manager.get_current_revision() == revision

        expected_tables |= TABLES_BY_REVISION[revision]
        assert expected_tables <= await table_names(engine)
        await SEEDS[revision](engine)

    for added in (
        COLUMNS_ADDED_BY_003,
        COLUMNS_ADDED_BY_004,
        COLUMNS_ADDED_BY_005,
        COLUMNS_ADDED_BY_006,
        COLUMNS_ADDED_BY_007,
        COLUMNS_ADDED_BY_008,
    ):
        for table, columns in added.items():
            assert columns <= await column_names(engine, table)

    for revision, previous in zip(reversed(chain), [*reversed(chain[:-1]), BASE_REVISION], strict=True):
        plan = await manager.migrate_to(previous, allow_downgrade=True)
        assert plan.direction is MigrationDirection.DOWNGRADE
        assert plan.revisions == (revision,)
        assert await manager.get_current_revision() == (None if previous == BASE_REVISION else previous)

        expected_tables -= TABLES_BY_REVISION[revision]
        assert expected_tables == await table_names(engine) - {"alembic_version"}

    # Back up to head: the schema returns, the data does not — dropping a table is the
    # documented cost of downgrading past the revision that created it.
    await manager.migrate_to("heads")
    assert await manager.get_current_revision() == chain[-1]
    assert TABLES_BY_REVISION["001"] | TABLES_BY_REVISION["002"] <= await table_names(engine)


async def test_downgrading_only_the_last_revision_preserves_rows(manager: MigrationManager):
    """head -> 007, the one-release rollback: rows survive, only the lease state and its index go.

    Upgrading again gives the row attempts = 0 and no lease, as for a row the previous release wrote.
    """
    engine = manager.engine
    await manager.migrate_to("heads")
    for seed in SEEDS.values():
        await seed(engine)
    assert set(await index_definitions(engine)) == set(ASYNC_OPERATION_INDEXES)

    plan = await manager.migrate_to("007", allow_downgrade=True)
    assert plan.revisions == ("008",)
    assert await manager.get_current_revision() == "007"
    for table, columns in COLUMNS_ADDED_BY_008.items():
        assert not columns & await column_names(engine, table)
    assert set(await index_definitions(engine)) == {*RETENTION_INDEXES, IDEMPOTENCY_INDEX}
    assert await scalar(engine, "SELECT count(*) FROM async_operations") == 1
    assert await scalar(engine, "SELECT idempotency_key FROM async_operations") == "retry-1"

    await manager.migrate_to("heads")
    assert await scalar(engine, "SELECT attempts FROM async_operations") == 0
    assert await scalar(engine, "SELECT lease_expires_at FROM async_operations") is None


async def test_downgrading_past_revision_007_preserves_rows(manager: MigrationManager):
    """head -> 006: rows survive, only the lease state, the idempotency keys, and their indexes go.

    Upgrading again brings the columns back empty, and a second row with the key the seeded row
    had is then accepted, since nothing remembers it.
    """
    engine = manager.engine
    await manager.migrate_to("heads")
    for seed in SEEDS.values():
        await seed(engine)
    assert set(await index_definitions(engine)) == set(ASYNC_OPERATION_INDEXES)

    plan = await manager.migrate_to("006", allow_downgrade=True)
    assert plan.revisions == ("008", "007")
    assert await manager.get_current_revision() == "006"
    for added in (COLUMNS_ADDED_BY_007, COLUMNS_ADDED_BY_008):
        for table, columns in added.items():
            assert not columns & await column_names(engine, table)
    assert set(await index_definitions(engine)) == set(RETENTION_INDEXES)
    assert await scalar(engine, "SELECT count(*) FROM async_operations") == 1
    assert await scalar(engine, "SELECT payloads_expired_at FROM async_operations") == 4

    await manager.migrate_to("heads")
    assert await scalar(engine, "SELECT idempotency_key FROM async_operations") is None
    await execute(
        engine,
        "INSERT INTO async_operations (request_type, client_id, idempotency_key) VALUES ('START_SERVER', :id, 'retry-1')",
        id=CLIENT_ID,
    )
    assert await scalar(engine, "SELECT count(*) FROM async_operations WHERE idempotency_key = 'retry-1'") == 1


async def test_downgrading_past_revision_006_preserves_rows(manager: MigrationManager):
    """head -> 005: rows survive, only the expiry marker, the idempotency keys, the lease state, and their indexes go.

    Upgrading again brings the columns back empty, since the downgrade discards the markers.
    """
    engine = manager.engine
    await manager.migrate_to("heads")
    for seed in SEEDS.values():
        await seed(engine)
    assert set(await index_definitions(engine)) == set(ASYNC_OPERATION_INDEXES)

    plan = await manager.migrate_to("005", allow_downgrade=True)
    assert plan.revisions == ("008", "007", "006")
    assert await manager.get_current_revision() == "005"
    # Not a dict union: the three share a table key, so | would keep only the last one's columns.
    for added in (COLUMNS_ADDED_BY_006, COLUMNS_ADDED_BY_007, COLUMNS_ADDED_BY_008):
        for table, columns in added.items():
            assert not columns & await column_names(engine, table)
    assert await index_definitions(engine) == {}
    assert await scalar(engine, "SELECT count(*) FROM async_operations") == 1
    assert await scalar(engine, "SELECT count(*) FROM servers") == 1
    assert await scalar(engine, "SELECT keepalive_until FROM servers") == 1

    await manager.migrate_to("heads")
    assert await scalar(engine, "SELECT count(*) FROM async_operations") == 1
    assert await scalar(engine, "SELECT finished_at FROM async_operations") == 3
    assert await scalar(engine, "SELECT payloads_expired_at FROM async_operations") is None


async def test_async_operation_indexes_match_the_orm_models(manager: MigrationManager):
    """006_up.sql, 007_up.sql, 008_up.sql, and ``models.py`` build the same partial indexes.

    The rest of the suite gets its indexes from the models, so a predicate that drifted in
    the SQL would leave production without the index the retention queries were tested on,
    or with one ON CONFLICT cannot infer.
    """
    engine = manager.engine
    await manager.migrate_to("heads")
    migrated = await index_definitions(engine)
    assert "WHERE" in migrated["ix_async_operations_terminal_finished"]
    assert "payloads_expired_at IS NULL" in migrated["ix_async_operations_payload_retention"]
    assert "UNIQUE" in migrated[IDEMPOTENCY_INDEX]
    assert "WHERE" in migrated[LEASE_INDEX]

    for index in ASYNC_OPERATION_INDEXES:
        await execute(engine, f"DROP INDEX {index}")
    async with engine.begin() as conn:
        for index in Base.metadata.tables["async_operations"].indexes:
            await conn.run_sync(index.create)

    assert await index_definitions(engine) == migrated


async def test_an_invalid_leftover_index_stops_the_upgrade(manager: MigrationManager):
    """A failed CONCURRENTLY build leaves an INVALID index that IF NOT EXISTS would keep.

    The upgrade has to refuse it and stay on 005, and dropping the index as the error says
    has to be enough for the next attempt to go through.
    """
    engine = manager.engine
    await manager.migrate_to("005")
    await seed_revision_001(engine)
    await execute(engine, "INSERT INTO async_operations (request_type) VALUES ('START_SERVER')")
    # Two rows share request_type, so the unique build fails and leaves the index INVALID.
    with pytest.raises(DBAPIError):
        await execute_outside_transaction(
            engine,
            "CREATE UNIQUE INDEX CONCURRENTLY ix_async_operations_terminal_finished ON async_operations (request_type)",
        )

    with pytest.raises(MigrationError, match="ix_async_operations_terminal_finished is missing or invalid"):
        await manager.migrate_to("heads")
    assert await manager.get_current_revision() == "005"
    # The column was committed before the index build: the retry relies on IF NOT EXISTS.
    assert COLUMNS_ADDED_BY_006["async_operations"] <= await column_names(engine, "async_operations")

    await execute_outside_transaction(engine, "DROP INDEX CONCURRENTLY IF EXISTS ix_async_operations_terminal_finished")
    await manager.migrate_to("heads")
    assert await manager.get_current_revision() == "008"
    assert set(await index_definitions(engine)) == set(ASYNC_OPERATION_INDEXES)
    assert await scalar(engine, "SELECT count(*) FROM async_operations") == 2


async def test_an_invalid_leftover_idempotency_index_stops_the_upgrade(manager: MigrationManager):
    """Same for 007: an INVALID unique index would make every ON CONFLICT insert fail.

    The upgrade stays on 006 with the columns already added, and goes through once the
    index is dropped as the error says.
    """
    engine = manager.engine
    await manager.migrate_to("006")
    await seed_revision_001(engine)
    await execute(engine, "INSERT INTO async_operations (request_type) VALUES ('START_SERVER')")
    with pytest.raises(DBAPIError):
        await execute_outside_transaction(
            engine, f"CREATE UNIQUE INDEX CONCURRENTLY {IDEMPOTENCY_INDEX} ON async_operations (request_type)"
        )

    with pytest.raises(MigrationError, match=f"{IDEMPOTENCY_INDEX} is missing or invalid"):
        await manager.migrate_to("heads")
    assert await manager.get_current_revision() == "006"
    assert COLUMNS_ADDED_BY_007["async_operations"] <= await column_names(engine, "async_operations")

    await execute_outside_transaction(engine, f"DROP INDEX CONCURRENTLY IF EXISTS {IDEMPOTENCY_INDEX}")
    await manager.migrate_to("heads")
    assert await manager.get_current_revision() == "008"
    assert "idempotency_key IS NOT NULL" in (await index_definitions(engine))[IDEMPOTENCY_INDEX]


async def test_an_invalid_leftover_lease_index_stops_the_upgrade(manager: MigrationManager):
    """Same for 008: an INVALID index would leave every reclaim scan without it.

    The upgrade stays on 007 with the columns already added, and goes through once the
    index is dropped as the error says.
    """
    engine = manager.engine
    await manager.migrate_to("007")
    await seed_revision_001(engine)
    await execute(engine, "INSERT INTO async_operations (request_type) VALUES ('START_SERVER')")
    with pytest.raises(DBAPIError):
        await execute_outside_transaction(
            engine, f"CREATE UNIQUE INDEX CONCURRENTLY {LEASE_INDEX} ON async_operations (request_type)"
        )

    with pytest.raises(MigrationError, match=f"{LEASE_INDEX} is missing or invalid"):
        await manager.migrate_to("heads")
    assert await manager.get_current_revision() == "007"
    assert COLUMNS_ADDED_BY_008["async_operations"] <= await column_names(engine, "async_operations")

    await execute_outside_transaction(engine, f"DROP INDEX CONCURRENTLY IF EXISTS {LEASE_INDEX}")
    await manager.migrate_to("heads")
    assert await manager.get_current_revision() == "008"
    assert "lease_expires_at" in (await index_definitions(engine))[LEASE_INDEX]
    assert await scalar(engine, "SELECT count(*) FROM async_operations WHERE attempts = 0") == 2


async def test_downgrading_past_revision_003_preserves_rows(manager: MigrationManager):
    """head -> 002 -> 003: undoing several revisions in one plan keeps every row.

    The upgrade back to 003 restores exactly the columns 003 added, empty.
    """
    engine = manager.engine
    await manager.migrate_to("heads")
    await seed_revision_001(engine)
    await seed_revision_002(engine)
    await seed_revision_003(engine)

    await manager.migrate_to("002", allow_downgrade=True)
    for table, columns in COLUMNS_ADDED_BY_003.items():
        assert not columns & await column_names(engine, table)
    assert await scalar(engine, "SELECT count(*) FROM servers") == 1
    assert await scalar(engine, "SELECT count(*) FROM snapshots") == 1

    await manager.migrate_to("003")
    assert await scalar(engine, "SELECT count(*) FROM servers") == 1
    assert await scalar(engine, "SELECT generated_name FROM servers") == "srv-abc"
    assert await scalar(engine, "SELECT details FROM servers") is None
    assert await scalar(engine, "SELECT max_restarts FROM servers") == 0
    assert await scalar(engine, "SELECT pod_snapshot_name FROM snapshots") is None


async def test_downgrade_to_base_leaves_alembic_bookkeeping_intact(manager: MigrationManager):
    """A migration must not drop ``alembic_version``.

    Alembic deletes the revision row in the same transaction, so dropping the table aborts
    the whole downgrade — which is why this used to be impossible rather than lossy.
    """
    await manager.migrate_to("heads")
    await seed_revision_001(manager.engine)

    await manager.migrate_to(BASE_REVISION, allow_downgrade=True)

    assert await table_names(manager.engine) == {"alembic_version"}
    assert await manager.get_current_revision() is None


async def test_head_schema_matches_the_orm_models(manager: MigrationManager):
    """Every ORM table and column exists at head, in the database the migrations built.

    A column in ``models.py`` but not in a migration (or the reverse) otherwise surfaces
    only at runtime, since the rest of the suite builds its schema from the models.
    """
    await manager.migrate_to("heads")

    migrated = await table_names(manager.engine)
    assert set(Base.metadata.tables) <= migrated

    for name, table in Base.metadata.tables.items():
        assert {column.name for column in table.columns} == await column_names(manager.engine, name), name


async def test_downgrade_needs_explicit_approval(manager: MigrationManager):
    await manager.migrate_to("heads")

    with pytest.raises(MigrationError, match="downgrade"):
        await manager.migrate_to("002")

    assert await manager.get_current_revision() == manager.revision_chain()[-1]
    expected = COLUMNS_ADDED_BY_003["servers"] | COLUMNS_ADDED_BY_005["servers"]
    assert expected <= await column_names(manager.engine, "servers")


async def test_unknown_target_is_rejected_before_touching_the_schema(manager: MigrationManager):
    await manager.migrate_to("heads")

    with pytest.raises(MigrationError, match="not one of the migrations in this image"):
        await manager.migrate_to("999", allow_downgrade=True)

    assert await manager.get_current_revision() == manager.revision_chain()[-1]


async def test_revision_this_image_does_not_contain_is_rejected(manager: MigrationManager):
    """The failure mode of rolling back with the wrong (older) image.

    Alembic cannot traverse a revision it has no script for, so the error has to name that
    rather than surface as a missing-revision KeyError.
    """
    await manager.migrate_to("heads")
    head = manager.revision_chain()[-1]
    # Deliberately not head + 1: that becomes a real revision the next time someone adds one,
    # and this test would then quietly stop testing anything.
    await execute(manager.engine, f"UPDATE alembic_version SET version_num = '{UNKNOWN_NEWER_REVISION}'")

    with pytest.raises(MigrationError, match="use the image that introduced it"):
        await manager.migrate_to(head, allow_downgrade=True)


async def test_a_lock_held_elsewhere_stops_the_migration(manager: MigrationManager, migration_db_url: str):
    """Someone else migrating is a hard failure, not something to work around.

    The lock is taken before the revision is read, so no plan is ever resolved against a
    schema another process is moving — reachable in a plain pod restart, since every
    orchestrator runs `upgrade heads` as it starts.
    """
    holder = create_async_engine(migration_db_url, pool_size=1, max_overflow=0)
    try:
        async with holder.begin() as conn:
            acquired = await conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID})
            assert acquired.scalar()

            with pytest.raises(MigrationError, match="Another process holds the migration lock"):
                await manager.migrate_to("heads")

            await conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": MIGRATION_LOCK_ID})
    finally:
        await holder.dispose()

    # Released: the same call now goes through.
    assert (await manager.migrate_to("heads")).direction is MigrationDirection.UPGRADE


async def test_a_no_op_migration_also_waits_for_the_lock(manager: MigrationManager, migration_db_url: str):
    """ "Already at the target" is only true if nobody is moving the schema right now."""
    await manager.migrate_to("heads")

    holder = create_async_engine(migration_db_url, pool_size=1, max_overflow=0)
    try:
        async with holder.begin() as conn:
            await conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID})

            with pytest.raises(MigrationError, match="Another process holds the migration lock"):
                await manager.migrate_to("heads")

            await conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": MIGRATION_LOCK_ID})
    finally:
        await holder.dispose()

    assert (await manager.migrate_to("heads")).direction is MigrationDirection.NOOP


async def test_build_context_downgrade_preserves_jobs(manager: MigrationManager):
    await manager.migrate_to("heads")
    await seed_revision_004(manager.engine)
    await manager.migrate_to("003", allow_downgrade=True)
    assert "build_context" not in await column_names(manager.engine, "job_statuses")
    assert await scalar(manager.engine, "SELECT tag FROM job_statuses WHERE job_name = 'build-id'") == "image:tag"
    await manager.migrate_to("004")
    assert await scalar(manager.engine, "SELECT build_context FROM job_statuses WHERE job_name = 'build-id'") is None
