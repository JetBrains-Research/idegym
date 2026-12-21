"""The operation queue against a real PostgreSQL: one process's operations taken over by another.

Two fake worker ids stand in for two orchestrator processes. The queue's loop runs for real, with a
short poll interval and a long lease, so a lease only ever expires because a test expires it.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from idegym.api.config import Config, OperationQueueConfig, OrchestratorConfig
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.orchestrator import operation_queue
from idegym.orchestrator.database import database, helpers
from idegym.orchestrator.database.claims import Claim, LeaseLostError, current_claim
from idegym.orchestrator.database.database import create_client
from idegym.orchestrator.database.models import AsyncOperation, Client, current_time_millis
from idegym.orchestrator.util.decorators import handle_async_task_exceptions
from kubernetes_asyncio.client import ApiException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.integration

WORKER_A = "pod-a:1"
WORKER_B = "pod-b:1"
OPERATIONS = OperationQueueConfig(
    lease_ttl=timedelta(seconds=60),
    poll_interval=timedelta(milliseconds=50),
    max_attempts=3,
    retry_backoff=timedelta(seconds=10),
    deadline=timedelta(minutes=30),
)
CONFIG = Config(orchestrator=OrchestratorConfig(operations=OPERATIONS))


@pytest.fixture
async def engine(db: AsyncSession, db_url: str) -> AsyncIterator[AsyncEngine]:
    """The pool the queue and the helpers use; depends on ``db`` for the schema."""
    engine = create_async_engine(db_url, pool_size=4, max_overflow=0)
    yield engine
    await engine.dispose()


@pytest.fixture(autouse=True)
async def queue(monkeypatch, engine: AsyncEngine) -> AsyncIterator[None]:
    sessions = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(database, "SessionFactory", sessions)
    monkeypatch.setattr(operation_queue, "_handlers", {})
    monkeypatch.setattr(operation_queue, "_running", {})
    monkeypatch.setattr(operation_queue, "_abandoning", set())
    monkeypatch.setattr(operation_queue, "_settings", OPERATIONS)
    yield
    for running in operation_queue._running.values():
        running.task.cancel()
    await asyncio.gather(*(running.task for running in operation_queue._running.values()), return_exceptions=True)


@pytest.fixture
def as_worker(monkeypatch) -> Callable[[str], None]:
    """Make this process create, claim, renew and release as ``worker``."""

    def switch(worker: str) -> None:
        monkeypatch.setattr(operation_queue, "WORKER_ID", worker)
        monkeypatch.setattr(helpers, "WORKER_ID", worker)

    return switch


@asynccontextmanager
async def running_queue() -> AsyncIterator[None]:
    task = asyncio.create_task(operation_queue.run_operation_queue(CONFIG))
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
async def client(db: AsyncSession) -> Client:
    return await create_client(db, name="queue-client", namespace="idegym")


async def _reload(db: AsyncSession, operation_id: int) -> AsyncOperation:
    query = select(AsyncOperation).where(AsyncOperation.id == operation_id).execution_options(populate_existing=True)
    operation = (await db.execute(query)).scalar_one()
    await db.commit()
    return operation


async def _set(db: AsyncSession, operation_id: int, **values) -> None:
    await db.execute(update(AsyncOperation).where(AsyncOperation.id == operation_id).values(**values))
    await db.commit()


async def _eventually(check: Callable[[], Awaitable[bool]], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not await check():
            await asyncio.sleep(0.02)


async def _create(client: Client, operation_type: AsyncOperationType = AsyncOperationType.START_SERVER) -> int:
    return await helpers.create_async_operation(async_operation_type=operation_type, client_id=client.id)


@asynccontextmanager
async def _under(claim: Claim) -> AsyncIterator[None]:
    token = current_claim.set(claim)
    try:
        yield
    finally:
        current_claim.reset(token)


@handle_async_task_exceptions("waiting in a test")
async def _wait_forever(async_operation_id: int, started: asyncio.Event) -> None:
    await helpers.update_operation_status(
        async_operation_id=async_operation_id, async_operation_status=AsyncOperationStatus.IN_PROGRESS
    )
    started.set()
    await asyncio.Event().wait()


async def test_an_expired_operation_is_resumed_by_another_worker_through_its_handler(
    db: AsyncSession, engine: AsyncEngine, client: Client, as_worker
) -> None:
    seen = []
    resumed = asyncio.Event()

    @operation_queue.resumes(AsyncOperationType.START_SERVER)
    async def resume(operation: AsyncOperation, config: Config) -> None:
        # Read from another connection, so the claim is visible only once it is committed.
        seen.append(
            (operation.attempts, current_claim.get(), engine.pool.checkedout(), await _reload(db, operation.id))
        )
        resumed.set()

    as_worker(WORKER_A)
    before = current_time_millis()
    operation_id = await _create(client)
    created = await _reload(db, operation_id)
    assert (created.lease_owner, created.attempts) == (WORKER_A, 1)
    assert before + 60_000 <= created.lease_expires_at <= current_time_millis() + 60_000
    assert before + 30 * 60_000 <= created.deadline_at <= current_time_millis() + 30 * 60_000

    await _set(db, operation_id, lease_expires_at=current_time_millis() - 1)
    as_worker(WORKER_B)
    async with running_queue():
        await asyncio.wait_for(resumed.wait(), timeout=5)

    [(attempts, claim, checked_out, committed)] = seen
    assert attempts == 2
    assert claim == Claim(operation_id=operation_id, owner=WORKER_B, attempt=2, replayable=True)
    assert checked_out == 0, "a session was open while the handler ran"
    assert (committed.lease_owner, committed.attempts) == (WORKER_B, 2)

    # The process that lost the lease can no longer write the operation; the one holding it can.
    async with _under(Claim(operation_id=operation_id, owner=WORKER_A, attempt=1, replayable=True)):
        with pytest.raises(LeaseLostError):
            await helpers.update_operation_with_error(async_operation_id=operation_id, status_code=500, body="late")
    assert (await _reload(db, operation_id)).status == AsyncOperationStatus.SCHEDULED
    async with _under(claim):
        await helpers.update_operation_status(
            async_operation_id=operation_id, async_operation_status=AsyncOperationStatus.SUCCEEDED
        )
    assert (await _reload(db, operation_id)).status == AsyncOperationStatus.SUCCEEDED


async def test_a_non_replayable_expired_operation_fails_naming_its_previous_pod(
    db: AsyncSession, client: Client, as_worker
) -> None:
    as_worker(WORKER_A)
    operation_id = await _create(client, AsyncOperationType.FORWARD_REQUEST)
    await _set(
        db,
        operation_id,
        status=AsyncOperationStatus.IN_PROGRESS,
        orchestrator_pod="pod-a",
        lease_expires_at=current_time_millis() - 1,
    )

    as_worker(WORKER_B)
    async with running_queue():
        await _eventually(lambda: _is_failed(db, operation_id))

    operation = await _reload(db, operation_id)
    result = json.loads(operation.result)
    assert result["status_code"] == 500
    assert "pod-a" in result["body"]
    assert "not replayed" in result["body"]
    assert operation.lease_owner == WORKER_B


async def _is_failed(db: AsyncSession, operation_id: int) -> bool:
    return (await _reload(db, operation_id)).status == AsyncOperationStatus.FAILED


@pytest.mark.parametrize(
    ("values", "status_code"),
    [
        pytest.param({"attempts": 3}, 500, id="out-of-attempts"),
        pytest.param({"deadline_at": 1}, 504, id="past-deadline"),
    ],
)
async def test_an_operation_out_of_attempts_or_past_its_deadline_fails_and_is_cleaned_up_once(
    db: AsyncSession, client: Client, as_worker, values: dict, status_code: int
) -> None:
    abandoned = []

    async def on_abandon(operation: AsyncOperation) -> None:
        abandoned.append(operation.id)

    @operation_queue.resumes(AsyncOperationType.START_SERVER, on_abandon=on_abandon)
    async def resume(operation: AsyncOperation, config: Config) -> None:
        raise AssertionError("an abandoned operation was resumed")

    as_worker(WORKER_A)
    operation_id = await _create(client)
    await _set(
        db,
        operation_id,
        lease_expires_at=current_time_millis() - 1,
        last_error="ApiException: (503) Service Unavailable",
        orchestrator_pod="pod-a",
        **values,
    )

    as_worker(WORKER_B)
    async with running_queue():
        await _eventually(lambda: _is_failed(db, operation_id))
        await asyncio.sleep(0.3)  # several more passes, none of which may touch it again

    result = json.loads((await _reload(db, operation_id)).result)
    assert result["status_code"] == status_code
    assert "ApiException: (503) Service Unavailable" in result["body"]
    assert "pod-a" in result["body"]
    assert abandoned == [operation_id]


async def test_a_transient_failure_is_deferred_by_the_backoff(db: AsyncSession, client: Client, as_worker) -> None:
    operation_queue.resumes(AsyncOperationType.START_SERVER)(lambda operation, config: None)
    as_worker(WORKER_A)
    operation_id = await _create(client)

    async def fail_transiently() -> bool:
        return await operation_queue.retry_later(ApiException(status=503, reason="Service Unavailable"))

    before = current_time_millis()
    task = operation_queue.submit_operation(operation_id, AsyncOperationType.START_SERVER, fail_transiently())
    await task

    operation = await _reload(db, operation_id)
    assert operation.status == AsyncOperationStatus.SCHEDULED
    assert operation.lease_owner is None
    assert before + 10_000 <= operation.lease_expires_at <= current_time_millis() + 10_000
    assert operation.last_error.startswith("ApiException: (503)")
    assert operation.attempts == 1


@pytest.mark.parametrize("operation_type", [AsyncOperationType.START_SERVER, AsyncOperationType.FORWARD_REQUEST])
async def test_a_task_whose_lease_was_taken_over_is_cancelled_and_its_cancellation_dropped(
    db: AsyncSession, client: Client, as_worker, operation_type: AsyncOperationType
) -> None:
    operation_queue.resumes(AsyncOperationType.START_SERVER)(lambda operation, config: None)
    as_worker(WORKER_A)
    operation_id = await _create(client, operation_type)
    started = asyncio.Event()
    task = operation_queue.submit_operation(
        operation_id, operation_type, _wait_forever(async_operation_id=operation_id, started=started)
    )
    await asyncio.wait_for(started.wait(), timeout=5)

    await _set(db, operation_id, lease_owner=WORKER_B, attempts=2)
    async with running_queue():
        await asyncio.wait([task], timeout=5)

    assert task.cancelled()
    operation = await _reload(db, operation_id)
    assert operation.status == AsyncOperationStatus.IN_PROGRESS
    assert (operation.lease_owner, operation.attempts) == (WORKER_B, 2)
    assert (operation.result, operation.last_error) == (None, None)


async def test_stopping_hands_the_operations_over_to_another_worker(
    db: AsyncSession, client: Client, as_worker
) -> None:
    resumed = []
    both_resumed = asyncio.Event()

    @operation_queue.resumes(AsyncOperationType.START_SERVER)
    async def resume(operation: AsyncOperation, config: Config) -> None:
        resumed.append((operation.id, operation.attempts))
        if len(resumed) == 2:
            both_resumed.set()

    as_worker(WORKER_A)
    # One records its own cancellation, as every operation task does; the other leaves it to the release.
    handled_id, bare_id = await _create(client), await _create(client)
    started = asyncio.Event()
    tasks = [
        operation_queue.submit_operation(
            handled_id, AsyncOperationType.START_SERVER, _wait_forever(async_operation_id=handled_id, started=started)
        ),
        operation_queue.submit_operation(bare_id, AsyncOperationType.START_SERVER, asyncio.Event().wait()),
    ]
    await asyncio.wait_for(started.wait(), timeout=5)

    await operation_queue.stop_operation_queue()
    stopped_at = current_time_millis()

    assert all(task.cancelled() for task in tasks)
    handled, bare = await _reload(db, handled_id), await _reload(db, bare_id)
    assert (handled.status, bare.status) == (AsyncOperationStatus.IN_PROGRESS, AsyncOperationStatus.SCHEDULED)
    assert handled.lease_expires_at <= stopped_at and bare.lease_expires_at <= stopped_at
    assert WORKER_A in handled.last_error

    as_worker(WORKER_B)
    async with running_queue():
        await asyncio.wait_for(both_resumed.wait(), timeout=5)
    assert sorted(resumed) == [(handled_id, 2), (bare_id, 2)]
