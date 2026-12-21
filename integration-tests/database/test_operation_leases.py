"""Leases on async operations against a real PostgreSQL: claiming, renewing, fencing, and queue stats.

A claim is fenced by (lease_owner, attempts). Every test that checks a refused write also checks
that the row and everything written with it stayed as it was.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Optional

import pytest
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.orchestrator.database.claims import LeaseLostError
from idegym.orchestrator.database.database import (
    OperationQueueStats,
    check_resources_and_save_server,
    claim_expired_operations,
    create_client,
    create_resource_limit_rule,
    defer_operation,
    mark_stale_async_operations_as_finished,
    operation_queue_stats,
    release_operation_leases,
    renew_operation_leases,
    save_async_operation,
    save_async_operation_once,
    save_idegym_server,
    update_async_operation,
    update_idegym_server_owner,
)
from idegym.orchestrator.database.models import AsyncOperation, Client, IdeGYMServer, ResourceLimitRule
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.integration

_NAMESPACE = "idegym"
NOW = 1_000_000
OWNER = "pod-a:1"
OTHER = "pod-b:1"


@pytest.fixture
async def engine(db: AsyncSession, db_url: str) -> AsyncIterator[AsyncEngine]:
    """A pool of its own, so concurrent callers each get a connection; depends on ``db`` for the schema."""
    engine = create_async_engine(db_url, pool_size=4, max_overflow=0)
    yield engine
    await engine.dispose()


@pytest.fixture
def sessions(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)


@pytest.fixture
async def client(db: AsyncSession) -> Client:
    return await create_client(db, name="lease-client", namespace=_NAMESPACE)


async def _operation(
    db: AsyncSession,
    client: Client,
    *,
    request_type: AsyncOperationType = AsyncOperationType.START_SERVER,
    status: AsyncOperationStatus = AsyncOperationStatus.IN_PROGRESS,
    lease_owner: Optional[str] = OWNER,
    lease_expires_at: Optional[int] = NOW + 60_000,
    attempts: int = 1,
    scheduled_at: int = NOW - 1_000,
    finished_at: Optional[int] = None,
    orchestrator_pod: Optional[str] = None,
) -> AsyncOperation:
    operation = AsyncOperation(
        request_type=str(request_type),
        status=status,
        client_id=client.id,
        lease_owner=lease_owner,
        lease_expires_at=lease_expires_at,
        attempts=attempts,
        scheduled_at=scheduled_at,
        finished_at=finished_at,
        orchestrator_pod=orchestrator_pod,
    )
    db.add(operation)
    await db.commit()
    return operation


async def _reload(db: AsyncSession, operation_id: int) -> AsyncOperation:
    query = select(AsyncOperation).where(AsyncOperation.id == operation_id).execution_options(populate_existing=True)
    operation = (await db.execute(query)).scalar_one()
    await db.commit()
    return operation


async def _usage(db: AsyncSession, rule_id: int) -> tuple[int, float, float]:
    query = select(ResourceLimitRule.current_pods, ResourceLimitRule.used_cpu, ResourceLimitRule.used_ram).where(
        ResourceLimitRule.id == rule_id
    )
    usage = tuple((await db.execute(query)).one())
    await db.commit()
    return usage


async def _server_count(db: AsyncSession) -> int:
    count = (await db.execute(select(func.count()).select_from(IdeGYMServer))).scalar_one()
    await db.commit()
    return count


async def _rule(db: AsyncSession) -> ResourceLimitRule:
    return await create_resource_limit_rule(
        db, client_name_regex=".*", pods_limit=5, cpu_limit=10.0, ram_limit=20.0, priority=-1
    )


async def _reserve(db: AsyncSession, client: Client, operation_id: int, owner: Optional[str], attempt: Optional[int]):
    return await check_resources_and_save_server(
        db,
        client.id,
        client.name,
        "leased",
        _NAMESPACE,
        cpu_request=2.0,
        ram_request=4.0,
        async_operation_id=operation_id,
        lease_owner=owner,
        attempt=attempt,
    )


# ===========================================================================
# Creating an operation with its first claim
# ===========================================================================


async def test_saving_with_an_owner_claims_the_operation_as_attempt_one(db: AsyncSession, client: Client):
    leased = await save_async_operation(
        db,
        AsyncOperationType.STOP_SERVER,
        client_id=client.id,
        lease_owner=OWNER,
        lease_expires_at=NOW,
        deadline_at=NOW + 5,
    )
    keyed, created = await save_async_operation_once(
        db,
        AsyncOperationType.START_SERVER,
        client.id,
        "retry-1",
        "hash",
        lease_owner=OWNER,
        lease_expires_at=NOW,
        deadline_at=NOW + 5,
    )
    unleased = await save_async_operation(db, AsyncOperationType.STOP_SERVER, client_id=client.id)

    assert created
    for operation in (leased, keyed):
        stored = await _reload(db, operation.id)
        assert (stored.attempts, stored.lease_owner, stored.lease_expires_at, stored.deadline_at) == (
            1,
            OWNER,
            NOW,
            NOW + 5,
        )
    stored = await _reload(db, unleased.id)
    assert (stored.attempts, stored.lease_owner, stored.lease_expires_at) == (0, None, None)


async def test_a_repeated_key_keeps_the_first_claim(db: AsyncSession, client: Client):
    first, _ = await save_async_operation_once(
        db, AsyncOperationType.START_SERVER, client.id, "retry-1", "hash", lease_owner=OWNER, lease_expires_at=NOW
    )
    again, created = await save_async_operation_once(
        db, AsyncOperationType.START_SERVER, client.id, "retry-1", "hash", lease_owner=OTHER, lease_expires_at=NOW + 1
    )

    assert not created
    assert again.id == first.id
    assert (again.lease_owner, again.lease_expires_at, again.attempts) == (OWNER, NOW, 1)


# ===========================================================================
# Rows the previous release writes during a rollout
# ===========================================================================


async def test_rows_written_without_a_lease_are_never_claimed_and_still_go_stale(db: AsyncSession, client: Client):
    """The previous release inserts and updates only the columns it knows."""
    inserted = await db.execute(
        text(
            "INSERT INTO async_operations (request_type, status, client_id, scheduled_at, started_at)"
            " VALUES ('START_SERVER', 'IN_PROGRESS', :client_id, 1, 1) RETURNING id"
        ),
        {"client_id": client.id},
    )
    legacy_id = inserted.scalar_one()
    await db.commit()
    leased = await _operation(db, client, lease_expires_at=NOW - 1)
    await db.execute(text("UPDATE async_operations SET started_at = 1 WHERE id = :id"), {"id": leased.id})
    await db.commit()

    legacy = await _reload(db, legacy_id)
    assert (legacy.attempts, legacy.lease_owner, legacy.lease_expires_at) == (0, None, None)

    claimed = await claim_expired_operations(db, OTHER, now=NOW, until=NOW + 60_000, limit=10)
    assert [operation.id for operation in claimed] == [leased.id]

    marked = await mark_stale_async_operations_as_finished(db, current_time=NOW, stale_inprogress=timedelta(seconds=1))
    assert marked == 1
    assert (await _reload(db, legacy_id)).status == AsyncOperationStatus.FINISHED_BY_WATCHER
    assert (await _reload(db, leased.id)).status == AsyncOperationStatus.IN_PROGRESS


# ===========================================================================
# Claiming expired leases
# ===========================================================================


async def test_claiming_takes_active_expired_leases_oldest_first(db: AsyncSession, client: Client):
    oldest = await _operation(db, client, lease_expires_at=NOW - 30, attempts=1, orchestrator_pod="pod-a")
    older = await _operation(db, client, status=AsyncOperationStatus.SCHEDULED, lease_expires_at=NOW - 20, attempts=2)
    await _operation(db, client, lease_expires_at=NOW - 10)  # expired, but past the limit
    await _operation(db, client, lease_expires_at=NOW)  # expires at NOW, not before
    await _operation(db, client, lease_expires_at=NOW + 1)
    await _operation(db, client, status=AsyncOperationStatus.FAILED, lease_expires_at=NOW - 40, finished_at=NOW)

    claimed = await claim_expired_operations(db, OTHER, now=NOW, until=NOW + 60_000, limit=2)

    assert sorted(operation.id for operation in claimed) == sorted([oldest.id, older.id])
    stored = await _reload(db, oldest.id)
    assert (stored.lease_owner, stored.lease_expires_at, stored.attempts) == (OTHER, NOW + 60_000, 2)
    assert stored.orchestrator_pod == "pod-a"
    assert (await _reload(db, older.id)).attempts == 3


async def test_concurrent_claimers_never_take_the_same_operation(db: AsyncSession, client: Client, sessions):
    ids = {(await _operation(db, client, lease_expires_at=NOW - 1 - index)).id for index in range(20)}

    async def claim(owner: str) -> list[int]:
        async with sessions() as session:
            return [operation.id for operation in await claim_expired_operations(session, owner, NOW, NOW + 1, 15)]

    first, second = await asyncio.gather(claim(OWNER), claim(OTHER))

    assert not set(first) & set(second)
    assert set(first) | set(second) == ids


async def test_a_claimer_skips_rows_another_claim_has_locked(db: AsyncSession, client: Client, engine, sessions):
    locked = await _operation(db, client, lease_expires_at=NOW - 2)
    free = await _operation(db, client, lease_expires_at=NOW - 1)

    async with engine.connect() as holder:
        await holder.execute(text("SELECT id FROM async_operations WHERE id = :id FOR UPDATE"), {"id": locked.id})
        async with sessions() as session, asyncio.timeout(10):
            claimed = await claim_expired_operations(session, OTHER, NOW, NOW + 1, 10)
        await holder.rollback()

    assert [operation.id for operation in claimed] == [free.id]


# ===========================================================================
# Renewing, deferring and releasing
# ===========================================================================


async def test_renewing_extends_only_the_owners_active_leases(db: AsyncSession, client: Client):
    mine = await _operation(db, client, lease_expires_at=NOW - 1)  # expired but not yet reclaimed: still held
    theirs = await _operation(db, client, lease_owner=OTHER)
    finished = await _operation(db, client, status=AsyncOperationStatus.SUCCEEDED, finished_at=NOW)

    renewed = await renew_operation_leases(db, OWNER, [mine.id, theirs.id, finished.id], until=NOW + 90_000)

    assert renewed == {mine.id}
    assert (await _reload(db, mine.id)).lease_expires_at == NOW + 90_000
    assert (await _reload(db, theirs.id)).lease_expires_at == NOW + 60_000
    assert await renew_operation_leases(db, OWNER, [], until=NOW) == set()


async def test_deferring_hands_the_operation_back_until_the_retry_time(db: AsyncSession, client: Client):
    operation = await _operation(db, client, attempts=2)

    assert not await defer_operation(db, operation.id, OWNER, 1, retry_at=NOW + 10, error="stale attempt")
    assert (await _reload(db, operation.id)).last_error is None

    assert await defer_operation(db, operation.id, OWNER, 2, retry_at=NOW + 10, error="503 from Kubernetes")
    stored = await _reload(db, operation.id)
    assert (stored.lease_owner, stored.lease_expires_at, stored.last_error) == (None, NOW + 10, "503 from Kubernetes")

    # Neither the former owner's renewal nor its shutdown cuts the wait short.
    assert await renew_operation_leases(db, OWNER, [operation.id], until=NOW + 90_000) == set()
    assert await release_operation_leases(db, OWNER, now=NOW) == 0
    assert await claim_expired_operations(db, OTHER, now=NOW + 10, until=NOW + 60_000, limit=10) == []
    claimed = await claim_expired_operations(db, OTHER, now=NOW + 11, until=NOW + 60_000, limit=10)
    assert [(c.id, c.lease_owner, c.attempts) for c in claimed] == [(operation.id, OTHER, 3)]


async def test_releasing_expires_the_owners_active_leases_now(db: AsyncSession, client: Client):
    mine = await _operation(db, client)
    scheduled = await _operation(db, client, status=AsyncOperationStatus.SCHEDULED)
    theirs = await _operation(db, client, lease_owner=OTHER)
    finished = await _operation(db, client, status=AsyncOperationStatus.FAILED, finished_at=NOW)

    assert await release_operation_leases(db, OWNER, now=NOW) == 2

    assert (await _reload(db, mine.id)).lease_expires_at == NOW
    assert (await _reload(db, scheduled.id)).lease_expires_at == NOW
    assert (await _reload(db, theirs.id)).lease_expires_at == NOW + 60_000
    assert (await _reload(db, finished.id)).lease_expires_at == NOW + 60_000
    claimed = await claim_expired_operations(db, OTHER, now=NOW + 1, until=NOW + 60_000, limit=10)
    assert sorted(c.id for c in claimed) == sorted([mine.id, scheduled.id])


# ===========================================================================
# Fenced writes
#
# A refused write rolls its session back, which expires every object that session loaded, so the
# refused call runs in a session of its own, as the orchestrator's helpers do.
# ===========================================================================


@pytest.mark.parametrize(("owner", "attempt"), [(OWNER, 1), (OTHER, 2)], ids=["stale-attempt", "other-owner"])
async def test_a_fenced_status_write_under_a_stale_claim_changes_nothing(
    db: AsyncSession, client: Client, sessions, owner: str, attempt: int
):
    operation = await _operation(db, client, attempts=2)

    async with sessions() as session:
        written = await update_async_operation(
            session,
            operation.id,
            AsyncOperationStatus.FAILED,
            orchestrator_pod="pod-a",
            result="boom",
            lease_owner=owner,
            attempt=attempt,
        )

    assert written is None
    stored = await _reload(db, operation.id)
    assert (stored.status, stored.result, stored.finished_at, stored.orchestrator_pod) == (
        AsyncOperationStatus.IN_PROGRESS,
        None,
        None,
        None,
    )


async def test_a_fenced_status_write_under_the_current_claim_goes_through(db: AsyncSession, client: Client):
    operation = await _operation(db, client, attempts=2)

    written = await update_async_operation(
        db, operation.id, AsyncOperationStatus.SUCCEEDED, result={"ok": True}, lease_owner=OWNER, attempt=2
    )

    assert written is not None
    stored = await _reload(db, operation.id)
    assert stored.status == AsyncOperationStatus.SUCCEEDED
    assert stored.finished_at is not None


async def test_a_reservation_links_the_server_to_its_operation(db: AsyncSession, client: Client):
    rule = await _rule(db)
    operation = await _operation(db, client, attempts=2)

    server = await _reserve(db, client, operation.id, OWNER, 2)

    assert server is not None
    assert (await _reload(db, operation.id)).server_id == server.id
    assert await _usage(db, rule.id) == (1, 2.0, 4.0)


@pytest.mark.parametrize(("owner", "attempt"), [(OWNER, 1), (OTHER, 2)], ids=["stale-attempt", "other-owner"])
async def test_a_reservation_under_a_stale_claim_keeps_neither_quota_nor_server(
    db: AsyncSession, client: Client, sessions, owner: str, attempt: int
):
    rule = await _rule(db)
    operation = await _operation(db, client, attempts=2)

    async with sessions() as session:
        with pytest.raises(LeaseLostError):
            await _reserve(session, client, operation.id, owner, attempt)

    assert await _usage(db, rule.id) == (0, 0.0, 0.0)
    assert await _server_count(db) == 0
    assert (await _reload(db, operation.id)).server_id is None


async def test_an_operation_that_has_a_server_cannot_reserve_another(db: AsyncSession, client: Client, sessions):
    rule = await _rule(db)
    operation = await _operation(db, client, attempts=2)
    first = await _reserve(db, client, operation.id, OWNER, 2)

    async with sessions() as session:
        with pytest.raises(LeaseLostError):
            await _reserve(session, client, operation.id, OWNER, 2)

    assert await _usage(db, rule.id) == (1, 2.0, 4.0)
    assert await _server_count(db) == 1
    assert (await _reload(db, operation.id)).server_id == first.id


async def test_handing_over_a_reused_server_links_it_under_the_current_claim(
    db: AsyncSession, client: Client, sessions
):
    previous = await create_client(db, name="previous-owner", namespace=_NAMESPACE)
    server = await save_idegym_server(db, previous.id, previous.name, "reused", _NAMESPACE)
    operation = await _operation(db, client, attempts=2)

    async with sessions() as session:
        with pytest.raises(LeaseLostError):
            await update_idegym_server_owner(session, server.id, client.id, operation.id, OWNER, 1)
    stored = await db.get(IdeGYMServer, server.id, populate_existing=True)
    assert stored.client_id == previous.id
    assert (await _reload(db, operation.id)).server_id is None

    updated = await update_idegym_server_owner(db, server.id, client.id, operation.id, OWNER, 2)

    assert updated.client_id == client.id
    assert (await _reload(db, operation.id)).server_id == server.id


# ===========================================================================
# Queue stats
# ===========================================================================


async def test_operation_queue_stats_counts_each_type(db: AsyncSession, client: Client):
    since = NOW - 100
    start = AsyncOperationType.START_SERVER
    await _operation(
        db, client, status=AsyncOperationStatus.SCHEDULED, lease_expires_at=NOW - 1, scheduled_at=NOW - 5_000
    )
    await _operation(db, client, attempts=2, scheduled_at=NOW - 1_000)
    await _operation(db, client, status=AsyncOperationStatus.FAILED, attempts=3, finished_at=NOW - 10)
    await _operation(db, client, status=AsyncOperationStatus.FAILED, attempts=2, finished_at=since)  # before the window
    await _operation(db, client, status=AsyncOperationStatus.SUCCEEDED, attempts=2, finished_at=NOW - 5)
    await _operation(db, client, status=AsyncOperationStatus.FAILED, attempts=1, finished_at=NOW + 1)  # after it
    # Written by the previous release: counted as active, never as an expired lease.
    await _operation(
        db,
        client,
        request_type=AsyncOperationType.STOP_SERVER,
        lease_owner=None,
        lease_expires_at=None,
        attempts=0,
        scheduled_at=NOW - 200,
    )
    await _operation(
        db,
        client,
        request_type=AsyncOperationType.FORWARD_REQUEST,
        status=AsyncOperationStatus.CANCELLED,
        finished_at=1,
    )

    stats = await operation_queue_stats(db, now=NOW, finished_since=since)

    assert stats == [
        OperationQueueStats(
            request_type=str(start),
            scheduled=1,
            in_progress=1,
            oldest_active_ms=5_000,
            expired_leases=1,
            retrying=1,
            failed_since=1,
            retries_since=3,
        ),
        OperationQueueStats(
            request_type=str(AsyncOperationType.STOP_SERVER),
            scheduled=0,
            in_progress=1,
            oldest_active_ms=200,
            expired_leases=0,
            retrying=0,
            failed_since=0,
            retries_since=0,
        ),
    ]
