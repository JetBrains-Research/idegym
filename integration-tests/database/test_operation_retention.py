"""Integration tests for the batched operation retention queries against a real PostgreSQL instance."""

from typing import Optional
from uuid import UUID, uuid4

import pytest
from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.orchestrator.database.models import AsyncOperation, Client
from idegym.orchestrator.database.operation_retention import (
    _DELETE_CANDIDATES_SQL,
    _EXPIRE_CANDIDATES_SQL,
    delete_finished_operations,
    expire_operation_payloads,
    oldest_retained_finish_times,
    set_local_timeouts,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.integration

DAY_MS = 24 * 60 * 60 * 1000
NOW = 1_750_000_000_000
METADATA_CUTOFF = NOW - 14 * DAY_MS
PAYLOAD_CUTOFF = NOW - DAY_MS


async def _make_client(db: AsyncSession) -> UUID:
    client = Client(
        id=uuid4(),
        name="retention-test",
        namespace="idegym",
        last_heartbeat_time=NOW,
        availability=AvailabilityStatus.ALIVE,
        nodes_count=0,
    )
    db.add(client)
    await db.commit()
    return client.id


async def _add_operation(
    db: AsyncSession,
    *,
    status: AsyncOperationStatus = AsyncOperationStatus.SUCCEEDED,
    finished_at: Optional[int],
    started_at: Optional[int] = None,
    payloads_expired_at: Optional[int] = None,
    client_id: Optional[UUID] = None,
) -> int:
    operation = AsyncOperation(
        request_type=AsyncOperationType.START_SERVER,
        status=status,
        request='{"request": true}',
        result='{"result": true}',
        client_id=client_id,
        scheduled_at=started_at or finished_at or NOW,
        started_at=started_at,
        finished_at=finished_at,
        payloads_expired_at=payloads_expired_at,
    )
    db.add(operation)
    await db.commit()
    return operation.id


async def _operations(db: AsyncSession) -> dict[int, AsyncOperation]:
    db.expire_all()
    result = await db.execute(select(AsyncOperation))
    operations = {operation.id: operation for operation in result.scalars()}
    await db.commit()
    return operations


async def _delete(db: AsyncSession, finished_before: int = METADATA_CUTOFF, batch_size: int = 100) -> int:
    deleted = await delete_finished_operations(db, finished_before=finished_before, batch_size=batch_size)
    await db.commit()
    return deleted


async def _expire(
    db: AsyncSession,
    finished_before: int = PAYLOAD_CUTOFF,
    finished_since: int = METADATA_CUTOFF,
    batch_size: int = 100,
    expired_at: int = NOW,
) -> int:
    expired = await expire_operation_payloads(
        db,
        finished_before=finished_before,
        finished_since=finished_since,
        expired_at=expired_at,
        batch_size=batch_size,
    )
    await db.commit()
    return expired


def _expired_ids(operations: dict[int, AsyncOperation]) -> set[int]:
    return {ident for ident, operation in operations.items() if operation.payloads_expired_at is not None}


async def test_delete_keeps_the_row_finished_exactly_at_the_cutoff(db: AsyncSession):
    at_cutoff = await _add_operation(db, finished_at=METADATA_CUTOFF)
    await _add_operation(db, finished_at=METADATA_CUTOFF - 1)
    recent = await _add_operation(db, finished_at=NOW)

    assert await _delete(db) == 1

    assert set(await _operations(db)) == {at_cutoff, recent}


async def test_expire_touches_only_rows_inside_the_payload_window(db: AsyncSession):
    at_payload_cutoff = await _add_operation(db, finished_at=PAYLOAD_CUTOFF)
    just_before_payload_cutoff = await _add_operation(db, finished_at=PAYLOAD_CUTOFF - 1)
    at_metadata_cutoff = await _add_operation(db, finished_at=METADATA_CUTOFF)
    due_for_deletion = await _add_operation(db, finished_at=METADATA_CUTOFF - 1)

    assert await _expire(db) == 2

    operations = await _operations(db)
    assert _expired_ids(operations) == {just_before_payload_cutoff, at_metadata_cutoff}
    assert operations[at_payload_cutoff].result is not None
    assert operations[due_for_deletion].result is not None


@pytest.mark.parametrize(
    "status, started_at, finished_at",
    [
        (AsyncOperationStatus.SCHEDULED, None, None),
        (AsyncOperationStatus.IN_PROGRESS, 1, None),
        # A non-terminal status is protected even when finished_at is somehow set.
        (AsyncOperationStatus.IN_PROGRESS, 1, 2),
        (AsyncOperationStatus.SCHEDULED, None, 2),
        # A terminal status without finished_at is not yet retired.
        (AsyncOperationStatus.FAILED, 1, None),
        (AsyncOperationStatus.SUCCEEDED, 1, None),
    ],
)
async def test_active_operations_are_never_touched(
    db: AsyncSession, status: AsyncOperationStatus, started_at: Optional[int], finished_at: Optional[int]
):
    ident = await _add_operation(db, status=status, started_at=started_at, finished_at=finished_at)

    assert await _expire(db, finished_before=NOW, finished_since=0) == 0
    assert await _delete(db, finished_before=NOW) == 0

    operation = (await _operations(db))[ident]
    assert operation.status == status
    assert operation.request is not None
    assert operation.result is not None
    assert operation.payloads_expired_at is None


@pytest.mark.parametrize("status", [s for s in AsyncOperationStatus if s not in ("SCHEDULED", "IN_PROGRESS")])
async def test_every_terminal_status_is_retired(db: AsyncSession, status: AsyncOperationStatus):
    expiring = await _add_operation(db, status=status, finished_at=PAYLOAD_CUTOFF - 1)
    await _add_operation(db, status=status, finished_at=METADATA_CUTOFF - 1)

    assert await _expire(db) == 1
    assert await _delete(db) == 1

    assert _expired_ids(await _operations(db)) == {expiring}


async def test_delete_works_through_partial_batches_oldest_first(db: AsyncSession):
    # Two rows share finished_at, so the id breaks the tie.
    finish_times = [
        METADATA_CUTOFF - 5,
        METADATA_CUTOFF - 9,
        METADATA_CUTOFF - 9,
        METADATA_CUTOFF - 1,
        METADATA_CUTOFF - 7,
    ]
    idents = [await _add_operation(db, finished_at=finished_at) for finished_at in finish_times]
    kept = await _add_operation(db, finished_at=NOW)
    oldest_first = [ident for _, ident in sorted(zip(finish_times, idents))]

    counts = []
    for remaining_after in (oldest_first[2:], oldest_first[4:], [], []):
        counts.append(await _delete(db, batch_size=2))
        assert set(await _operations(db)) == {*remaining_after, kept}

    assert counts == [2, 2, 1, 0]


async def test_expire_works_through_partial_batches_oldest_first(db: AsyncSession):
    finish_times = [PAYLOAD_CUTOFF - 5, PAYLOAD_CUTOFF - 9, PAYLOAD_CUTOFF - 9, PAYLOAD_CUTOFF - 1, PAYLOAD_CUTOFF - 7]
    idents = [await _add_operation(db, finished_at=finished_at) for finished_at in finish_times]
    await _add_operation(db, finished_at=NOW)
    oldest_first = [ident for _, ident in sorted(zip(finish_times, idents))]

    counts = []
    for expired_after in (oldest_first[:2], oldest_first[:4], oldest_first, oldest_first):
        counts.append(await _expire(db, batch_size=2))
        assert _expired_ids(await _operations(db)) == set(expired_after)

    assert counts == [2, 2, 1, 0]


async def test_expire_clears_payloads_and_keeps_the_metadata(db: AsyncSession):
    client_id = await _make_client(db)
    ident = await _add_operation(
        db, status=AsyncOperationStatus.FAILED, started_at=1, finished_at=PAYLOAD_CUTOFF - 1, client_id=client_id
    )

    assert await _expire(db, expired_at=NOW + 42) == 1

    operation = (await _operations(db))[ident]
    assert operation.request is None
    assert operation.result is None
    assert operation.payloads_expired_at == NOW + 42
    assert operation.status == AsyncOperationStatus.FAILED
    assert operation.request_type == AsyncOperationType.START_SERVER
    assert operation.started_at == 1
    assert operation.finished_at == PAYLOAD_CUTOFF - 1
    assert operation.client_id == client_id


async def test_already_expired_operations_are_skipped_by_expiry_and_deleted_by_age(db: AsyncSession):
    await _add_operation(db, finished_at=METADATA_CUTOFF + 1)
    recent = await _add_operation(db, finished_at=PAYLOAD_CUTOFF - 1)

    assert await _expire(db, expired_at=NOW) == 2
    assert await _expire(db, expired_at=NOW + 1) == 0
    assert {operation.payloads_expired_at for operation in (await _operations(db)).values()} == {NOW}

    assert await _delete(db, finished_before=METADATA_CUTOFF + 2) == 1
    assert set(await _operations(db)) == {recent}


@pytest.mark.parametrize("batch_size", [0, -1])
async def test_batch_size_must_be_positive(db: AsyncSession, batch_size: int):
    await _add_operation(db, finished_at=1)

    with pytest.raises(ValueError, match="batch_size"):
        await delete_finished_operations(db, finished_before=NOW, batch_size=batch_size)
    with pytest.raises(ValueError, match="batch_size"):
        await expire_operation_payloads(
            db, finished_before=NOW, finished_since=0, expired_at=NOW, batch_size=batch_size
        )
    await db.rollback()

    assert len(await _operations(db)) == 1


async def test_oldest_retained_finish_times(db: AsyncSession):
    assert await oldest_retained_finish_times(db) == (None, None)
    await db.rollback()

    await _add_operation(db, status=AsyncOperationStatus.IN_PROGRESS, started_at=1, finished_at=1)
    await _add_operation(db, status=AsyncOperationStatus.FAILED, finished_at=None)
    await _add_operation(db, finished_at=100, payloads_expired_at=NOW)
    await _add_operation(db, finished_at=200)
    await _add_operation(db, finished_at=300)

    assert await oldest_retained_finish_times(db) == (100, 200)


async def test_set_local_timeouts_last_for_the_transaction_only(db: AsyncSession):
    default_lock_timeout = (await db.execute(text("SHOW lock_timeout"))).scalar_one()
    await db.commit()

    await set_local_timeouts(db, statement_timeout_ms=1500, lock_timeout_ms=250)
    assert (await db.execute(text("SHOW statement_timeout"))).scalar_one() == "1500ms"
    assert (await db.execute(text("SHOW lock_timeout"))).scalar_one() == "250ms"
    await db.commit()

    assert (await db.execute(text("SHOW lock_timeout"))).scalar_one() == default_lock_timeout


@pytest.fixture
async def other_session(db_url: str):
    """A second connection, so two cleaners can hold transactions open at the same time."""
    engine = create_async_engine(db_url, echo=False, pool_size=1, max_overflow=0)
    try:
        async with async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)() as session:
            yield session
    finally:
        await engine.dispose()


async def test_concurrent_deletes_claim_disjoint_batches(db: AsyncSession, other_session: AsyncSession):
    idents = [await _add_operation(db, finished_at=METADATA_CUTOFF - 10 + offset) for offset in range(5)]
    kept = await _add_operation(db, finished_at=METADATA_CUTOFF)

    async with other_session.begin():
        assert await delete_finished_operations(other_session, finished_before=METADATA_CUTOFF, batch_size=2) == 2

        # The first cleaner still holds its two rows. lock_timeout turns any wait on them into an error.
        await set_local_timeouts(db, statement_timeout_ms=5000, lock_timeout_ms=500)
        assert await _delete(db, batch_size=10) == 3
        assert set(await _operations(db)) == {*idents[:2], kept}

    assert set(await _operations(db)) == {kept}


async def test_concurrent_expiries_claim_disjoint_batches(db: AsyncSession, other_session: AsyncSession):
    idents = [await _add_operation(db, finished_at=PAYLOAD_CUTOFF - 10 + offset) for offset in range(5)]
    kept = await _add_operation(db, finished_at=PAYLOAD_CUTOFF)

    async with other_session.begin():
        first = await expire_operation_payloads(
            other_session, finished_before=PAYLOAD_CUTOFF, finished_since=METADATA_CUTOFF, expired_at=1, batch_size=2
        )
        assert first == 2

        await set_local_timeouts(db, statement_timeout_ms=5000, lock_timeout_ms=500)
        assert await _expire(db, batch_size=10, expired_at=2) == 3

    operations = await _operations(db)
    assert {ident for ident in idents if operations[ident].payloads_expired_at == 1} == set(idents[:2])
    assert {ident for ident in idents if operations[ident].payloads_expired_at == 2} == set(idents[2:])
    assert operations[kept].payloads_expired_at is None


@pytest.mark.parametrize(
    "candidates_sql, index_name",
    [
        (_DELETE_CANDIDATES_SQL, "ix_async_operations_terminal_finished"),
        (_EXPIRE_CANDIDATES_SQL, "ix_async_operations_payload_retention"),
    ],
)
async def test_candidate_queries_use_the_partial_indexes(db: AsyncSession, candidates_sql: str, index_name: str):
    for offset in range(20):
        await _add_operation(db, finished_at=METADATA_CUTOFF - offset, payloads_expired_at=NOW if offset % 2 else None)
        await _add_operation(db, status=AsyncOperationStatus.IN_PROGRESS, started_at=1, finished_at=None)
    await db.execute(text("ANALYZE async_operations"))
    await db.commit()

    await db.execute(text("SET LOCAL enable_seqscan = off"))
    # A generic plan is what asyncpg's prepared statements settle on; the index must match it too.
    await db.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
    plan = (
        await db.execute(
            text(f"EXPLAIN {candidates_sql}"),
            {"finished_before": NOW, "finished_since": 0, "batch_size": 10},
        )
    ).scalars()
    plan_text = "\n".join(plan)
    await db.rollback()

    assert index_name in plan_text, plan_text
