"""The operation queue's decisions, with the database mocked: what is transient, when an operation is
retried, how a claimed task's writes are fenced, and which tasks a failed renewal cancels.

The same paths against a real PostgreSQL are in ``integration-tests/database/test_operation_queue_reclaim.py``.
"""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Optional

import pytest
from aiohttp import ClientConnectionError
from idegym.api.config import OperationQueueConfig
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.orchestrator import operation_queue
from idegym.orchestrator.database import helpers
from idegym.orchestrator.database.claims import WORKER_ID, Claim, LeaseLostError, current_claim
from kubernetes_asyncio.client import ApiException
from sqlalchemy.exc import DBAPIError, OperationalError

NOW = 1_000_000
OWNER = "pod-a:1"
OPERATION_ID = 7


@pytest.fixture(autouse=True)
def queue_state(monkeypatch):
    """Fresh module state per test, so a registered handler or a tracked task never leaks into the next."""
    monkeypatch.setattr(operation_queue, "_handlers", {})
    monkeypatch.setattr(operation_queue, "_running", {})
    monkeypatch.setattr(operation_queue, "_abandoning", set())
    monkeypatch.setattr(operation_queue, "_settings", OperationQueueConfig())
    monkeypatch.setattr(operation_queue, "current_time_millis", lambda: NOW)
    monkeypatch.setattr(helpers, "current_time_millis", lambda: NOW)


@pytest.fixture
def session(mocker):
    db = mocker.MagicMock()

    @asynccontextmanager
    async def get_db_session():
        yield db

    mocker.patch.object(operation_queue, "get_db_session", get_db_session)
    mocker.patch.object(helpers, "get_db_session", get_db_session)
    return db


@contextmanager
def claimed(attempt: int = 1, replayable: bool = True, operation_id: int = OPERATION_ID):
    token = current_claim.set(Claim(operation_id=operation_id, owner=OWNER, attempt=attempt, replayable=replayable))
    try:
        yield
    finally:
        current_claim.reset(token)


# --------------------------------------------------------------------------------------
# is_transient_error
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "transient"),
    [
        pytest.param(ApiException(status=503), True, id="api-503"),
        pytest.param(ApiException(status=500), True, id="api-500"),
        pytest.param(ApiException(status=429), True, id="api-429"),
        pytest.param(ApiException(status=408), True, id="api-408"),
        pytest.param(ApiException(status=404), False, id="api-404"),
        pytest.param(ApiException(status=409), False, id="api-409"),
        pytest.param(ApiException(reason="no response"), False, id="api-no-status"),
        pytest.param(ClientConnectionError(), True, id="aiohttp-connection"),
        pytest.param(ConnectionResetError(), True, id="connection-reset"),
        pytest.param(OperationalError("SELECT 1", None, Exception("gone")), True, id="db-operational"),
        pytest.param(
            DBAPIError("SELECT 1", None, Exception("gone"), connection_invalidated=True), True, id="db-invalidated"
        ),
        pytest.param(DBAPIError("SELECT 1", None, Exception("constraint")), False, id="db-other"),
        pytest.param(ValueError("bad request"), False, id="value-error"),
    ],
)
def test_transient_errors(error: BaseException, transient: bool) -> None:
    assert operation_queue.is_transient_error(error) is transient


# --------------------------------------------------------------------------------------
# retry_later
# --------------------------------------------------------------------------------------


@pytest.fixture
def defer(mocker, session):
    return mocker.patch.object(operation_queue, "defer_operation", mocker.AsyncMock(return_value=True))


@pytest.mark.parametrize(("attempt", "backoff_ms"), [(1, 10_000), (2, 20_000)])
async def test_a_transient_failure_with_attempts_left_is_deferred_with_exponential_backoff(
    defer, session, attempt: int, backoff_ms: int
) -> None:
    with claimed(attempt=attempt):
        assert await operation_queue.retry_later(ApiException(status=503)) is True

    defer.assert_awaited_once()
    db, operation_id, owner, deferred_attempt, retry_at, error = defer.await_args.args
    assert (db, operation_id, owner, deferred_attempt, retry_at) == (
        session,
        OPERATION_ID,
        OWNER,
        attempt,
        NOW + backoff_ms,
    )
    assert error.startswith("ApiException: (503)")


@pytest.mark.parametrize(
    ("error", "attempt", "replayable"),
    [
        pytest.param(ApiException(status=404), 1, True, id="permanent-error"),
        pytest.param(ApiException(status=503), 3, True, id="last-attempt"),
        pytest.param(ApiException(status=503), 1, False, id="not-replayable"),
    ],
)
async def test_an_operation_is_not_deferred_unless_retrying_can_help(
    defer, error: BaseException, attempt: int, replayable: bool
) -> None:
    with claimed(attempt=attempt, replayable=replayable):
        assert await operation_queue.retry_later(error) is False
    defer.assert_not_awaited()


async def test_outside_a_claim_nothing_is_deferred(defer) -> None:
    assert await operation_queue.retry_later(ApiException(status=503)) is False
    defer.assert_not_awaited()


async def test_a_deferral_the_claim_no_longer_holds_raises_lease_lost(defer) -> None:
    defer.return_value = False
    with claimed(), pytest.raises(LeaseLostError):
        await operation_queue.retry_later(ApiException(status=503))


# --------------------------------------------------------------------------------------
# Fenced status writes
# --------------------------------------------------------------------------------------


@pytest.fixture
def writes(mocker, session):
    update = mocker.patch.object(helpers, "update_async_operation", mocker.AsyncMock(return_value=SimpleNamespace()))
    defer = mocker.patch.object(helpers, "defer_operation", mocker.AsyncMock(return_value=True))
    return SimpleNamespace(update=update, defer=defer)


async def test_a_status_write_outside_a_claim_is_unconditional(writes) -> None:
    await helpers.update_operation_status(OPERATION_ID, AsyncOperationStatus.IN_PROGRESS)
    assert "lease_owner" not in writes.update.await_args.kwargs


async def test_a_claim_on_another_operation_does_not_fence_the_write(writes) -> None:
    with claimed(operation_id=OPERATION_ID + 1):
        await helpers.update_operation_status(OPERATION_ID, AsyncOperationStatus.IN_PROGRESS)
    assert "lease_owner" not in writes.update.await_args.kwargs


async def test_a_status_write_under_a_claim_is_fenced_on_it(writes) -> None:
    with claimed(attempt=2):
        await helpers.update_operation_status(OPERATION_ID, AsyncOperationStatus.SUCCEEDED)
    assert writes.update.await_args.kwargs["lease_owner"] == OWNER
    assert writes.update.await_args.kwargs["attempt"] == 2


async def test_a_fenced_off_status_write_raises_lease_lost(writes) -> None:
    writes.update.return_value = None
    with claimed(), pytest.raises(LeaseLostError):
        await helpers.update_operation_with_error(OPERATION_ID, status_code=500, body="boom")


async def test_cancelling_a_replayable_operation_hands_it_over_instead_of_ending_it(writes) -> None:
    with claimed(attempt=2):
        await helpers.update_operation_with_error(
            OPERATION_ID, status_code=499, body="cancelled", async_operation_status=AsyncOperationStatus.CANCELLED
        )
    writes.update.assert_not_awaited()
    args, kwargs = writes.defer.await_args
    assert args[1:] == (OPERATION_ID, OWNER, 2)
    assert kwargs["retry_at"] == NOW
    assert OWNER in kwargs["error"]


@pytest.mark.parametrize("replayable", [True, False])
async def test_a_cancellation_the_claim_no_longer_holds_is_dropped(writes, replayable: bool) -> None:
    writes.update.return_value = None
    writes.defer.return_value = False
    with claimed(replayable=replayable):
        await helpers.update_operation_with_error(
            OPERATION_ID, status_code=499, body="cancelled", async_operation_status=AsyncOperationStatus.CANCELLED
        )


# --------------------------------------------------------------------------------------
# Creation and the server link
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("deadline_ms", "deadline_at"),
    [
        pytest.param(None, NOW + 30 * 60_000, id="configured"),
        pytest.param(60_000, NOW + 30 * 60_000, id="shorter-than-configured"),
        pytest.param(2 * 60 * 60_000, NOW + 2 * 60 * 60_000, id="longer-than-configured"),
    ],
)
async def test_an_operation_is_created_claimed_by_this_process(
    mocker, session, deadline_ms: Optional[int], deadline_at: int
) -> None:
    save = mocker.patch.object(helpers, "save_async_operation", mocker.AsyncMock(return_value=SimpleNamespace(id=5)))

    assert await helpers.create_async_operation(AsyncOperationType.STOP_SERVER, deadline_ms=deadline_ms) == 5

    kwargs = save.await_args.kwargs
    assert (kwargs["lease_owner"], kwargs["lease_expires_at"], kwargs["deadline_at"]) == (
        WORKER_ID,
        NOW + 60_000,
        deadline_at,
    )


async def test_the_lease_follows_the_configured_ttl(monkeypatch) -> None:
    monkeypatch.setattr(
        operation_queue, "_settings", OperationQueueConfig(lease_ttl=timedelta(minutes=2), deadline=timedelta(hours=1))
    )
    assert operation_queue.new_lease() == (NOW + 120_000, NOW + 3_600_000)


@pytest.mark.parametrize(
    ("claim_operation_id", "fence"),
    [pytest.param(OPERATION_ID, (OWNER, 3), id="held"), pytest.param(OPERATION_ID + 1, (None, None), id="other")],
)
async def test_the_server_link_is_fenced_on_the_claim_of_its_operation(
    mocker, session, claim_operation_id: int, fence: tuple
) -> None:
    reserve = mocker.patch.object(
        helpers, "check_resources_and_save_server", mocker.AsyncMock(return_value=SimpleNamespace(id=11))
    )
    with claimed(attempt=3, operation_id=claim_operation_id):
        await helpers.check_resources_and_save_server_in_db(
            client_id=None,
            client_name="client",
            server_name="server",
            namespace="idegym",
            cpu_request=1.0,
            ram_request=1.0,
            async_operation_id=OPERATION_ID,
        )
    kwargs = reserve.await_args.kwargs
    assert kwargs["async_operation_id"] == OPERATION_ID
    assert (kwargs["lease_owner"], kwargs["attempt"]) == fence


async def test_a_reused_server_is_linked_under_the_claim(mocker, session) -> None:
    hand_over = mocker.patch.object(helpers, "update_idegym_server_owner", mocker.AsyncMock())
    with claimed(attempt=2):
        await helpers.update_server_owner(server_id=11, client_id=None, async_operation_id=OPERATION_ID)
    kwargs = hand_over.await_args.kwargs
    assert (kwargs["async_operation_id"], kwargs["lease_owner"], kwargs["attempt"]) == (OPERATION_ID, OWNER, 2)


# --------------------------------------------------------------------------------------
# Running and renewing
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("registered", [True, False])
async def test_a_submitted_operation_runs_under_its_first_claim(registered: bool) -> None:
    if registered:
        operation_queue.resumes(AsyncOperationType.START_SERVER)(lambda operation, config: None)
    seen = []

    async def work():
        seen.append(current_claim.get())

    task = operation_queue.submit_operation(OPERATION_ID, AsyncOperationType.START_SERVER, work())
    assert operation_queue._running[OPERATION_ID].task is task
    await task

    assert seen == [Claim(operation_id=OPERATION_ID, owner=WORKER_ID, attempt=1, replayable=registered)]
    assert current_claim.get() is None
    assert operation_queue._running == {}


async def test_a_lost_lease_ends_the_task_quietly() -> None:
    async def work():
        raise LeaseLostError("taken over")

    task = operation_queue.submit_operation(OPERATION_ID, AsyncOperationType.FORWARD_REQUEST, work())
    await task
    assert task.exception() is None


@pytest.mark.parametrize(
    ("row", "cancelled"),
    [
        pytest.param(
            {"status": AsyncOperationStatus.IN_PROGRESS, "lease_owner": "pod-b:1", "attempts": 2}, True, id="taken-over"
        ),
        pytest.param(
            {"status": AsyncOperationStatus.SUCCEEDED, "lease_owner": WORKER_ID, "attempts": 1}, False, id="finished"
        ),
        pytest.param(
            {"status": AsyncOperationStatus.SCHEDULED, "lease_owner": None, "attempts": 1}, False, id="deferred"
        ),
    ],
)
async def test_only_a_takeover_cancels_a_task_whose_lease_was_not_renewed(
    mocker, session, row: dict, cancelled: bool
) -> None:
    renew = mocker.patch.object(operation_queue, "renew_operation_leases", mocker.AsyncMock(return_value=set()))
    mocker.patch.object(operation_queue, "get_async_operation", mocker.AsyncMock(return_value=SimpleNamespace(**row)))
    session.commit = mocker.AsyncMock()
    task = operation_queue.submit_operation(OPERATION_ID, AsyncOperationType.START_SERVER, asyncio.Event().wait())
    await asyncio.sleep(0)

    await operation_queue._renew_leases()
    await asyncio.sleep(0)

    assert set(renew.await_args.args[2]) == {OPERATION_ID}
    assert task.cancelled() is cancelled
    task.cancel()
