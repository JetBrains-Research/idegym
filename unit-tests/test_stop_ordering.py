"""Unit tests for the order in which the stop tasks delete and record.

Writing STOPPED releases the server's quota, and a later DELETION_FAILED write is ignored on the
now-terminal row. So a single-server stop first marks the row DELETION_FAILED, which takes it out of
the reuse pool and keeps its quota, then deletes the Deployment, and only then settles the row to
STOPPED. A failed delete leaves it DELETION_FAILED until the watcher settles it. A client stop
deletes first and records each server afterwards. Every database and Kubernetes collaborator is
mocked.
"""

from asyncio import CancelledError
from unittest.mock import Mock, call
from uuid import uuid4

import pytest
from idegym.api.exceptions import KubernetesUnavailableException, ResourceDeletionFailedException
from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.api.orchestrator.operations import AsyncOperationStatus
from idegym.api.orchestrator.servers import AliveServerInfo
from idegym.orchestrator.router import client as client_router
from idegym.orchestrator.router import server as server_router
from idegym.orchestrator.util import decorators
from sqlalchemy.exc import OperationalError

pytestmark = pytest.mark.unit

COLLABORATORS = (
    "update_operation_status",
    "update_operation_with_error",
    "update_server_status",
    "settle_server_deletion",
    "update_client_status",
    "clean_up_server",
    "change_number_of_spun_nodes",
)

DELETION_ERRORS = [
    ResourceDeletionFailedException("delete failed"),
    KubernetesUnavailableException("api unreachable"),
]

NAMESPACE = "ns"
OPERATION_ID = 7
SERVER_ID = 42
SERVER_NAME = "srv-42"


@pytest.fixture
def collaborators(mocker) -> Mock:
    """One mock per collaborator, patched in every module that looks it up; ``mock_calls`` is the order."""
    manager = mocker.Mock()
    for name in COLLABORATORS:
        mock = mocker.AsyncMock()
        manager.attach_mock(mock, name)
        for module in (server_router, client_router, decorators):
            if hasattr(module, name):
                mocker.patch.object(module, name, mock)
    manager.change_number_of_spun_nodes.return_value = False
    return manager


def _db_error() -> OperationalError:
    return OperationalError("UPDATE async_operations", {}, Exception("connection refused"))


def _server_status_writes(collaborators: Mock) -> list[tuple[int, AvailabilityStatus]]:
    return [
        (c.kwargs["server_id"], c.kwargs["availability_status"])
        for c in collaborators.update_server_status.await_args_list
    ]


def _operation_statuses(collaborators: Mock) -> list[AsyncOperationStatus]:
    return [c.kwargs["async_operation_status"] for c in collaborators.update_operation_status.await_args_list]


async def _stop_server() -> None:
    await server_router._task_stop_server(
        server_id=SERVER_ID,
        server_generated_name=SERVER_NAME,
        namespace=NAMESPACE,
        async_operation_id=OPERATION_ID,
    )


async def test_stop_server_leaves_the_reuse_pool_before_deleting_and_settles_after(collaborators):
    await _stop_server()

    order = [name for name, _, _ in collaborators.mock_calls if name in COLLABORATORS]
    assert order == [
        "update_operation_status",
        "update_server_status",
        "clean_up_server",
        "settle_server_deletion",
        "update_operation_status",
    ]
    collaborators.clean_up_server.assert_awaited_once_with(name=SERVER_NAME, namespace=NAMESPACE)
    assert _server_status_writes(collaborators) == [(SERVER_ID, AvailabilityStatus.DELETION_FAILED)]
    collaborators.settle_server_deletion.assert_awaited_once_with(server_id=SERVER_ID)
    assert _operation_statuses(collaborators) == [AsyncOperationStatus.IN_PROGRESS, AsyncOperationStatus.SUCCEEDED]
    collaborators.update_operation_with_error.assert_not_awaited()


@pytest.mark.parametrize("error", DELETION_ERRORS, ids=type)
async def test_stop_server_delete_failure_records_deletion_failed_not_stopped(collaborators, error):
    collaborators.clean_up_server.side_effect = error

    await _stop_server()

    assert _server_status_writes(collaborators) == [(SERVER_ID, AvailabilityStatus.DELETION_FAILED)] * 2
    collaborators.settle_server_deletion.assert_not_awaited()
    assert _operation_statuses(collaborators) == [AsyncOperationStatus.IN_PROGRESS]
    collaborators.update_operation_with_error.assert_awaited_once()
    assert collaborators.update_operation_with_error.await_args.kwargs["async_operation_id"] == OPERATION_ID
    assert collaborators.update_operation_with_error.await_args.kwargs["status_code"] == 500
    assert "async_operation_status" not in collaborators.update_operation_with_error.await_args.kwargs


async def test_stop_server_deletes_even_when_in_progress_write_fails(collaborators):
    collaborators.update_operation_status.side_effect = [_db_error(), None]

    await _stop_server()

    collaborators.clean_up_server.assert_awaited_once_with(name=SERVER_NAME, namespace=NAMESPACE)
    collaborators.settle_server_deletion.assert_awaited_once_with(server_id=SERVER_ID)
    assert _operation_statuses(collaborators)[-1] == AsyncOperationStatus.SUCCEEDED
    collaborators.update_operation_with_error.assert_not_awaited()


async def test_stop_server_does_not_swallow_cancellation_of_the_in_progress_write(collaborators):
    collaborators.update_operation_status.side_effect = CancelledError()

    with pytest.raises(CancelledError):
        await _stop_server()

    collaborators.clean_up_server.assert_not_awaited()
    collaborators.update_server_status.assert_not_awaited()
    assert (
        collaborators.update_operation_with_error.await_args.kwargs["async_operation_status"]
        == AsyncOperationStatus.CANCELLED
    )


async def test_stop_server_settle_failure_after_delete_leaves_deletion_failed(collaborators):
    """The Deployment is gone, so the watcher can settle the DELETION_FAILED row and release its quota."""
    collaborators.settle_server_deletion.side_effect = _db_error()

    await _stop_server()

    collaborators.clean_up_server.assert_awaited_once()
    assert _server_status_writes(collaborators) == [(SERVER_ID, AvailabilityStatus.DELETION_FAILED)] * 2
    collaborators.update_operation_with_error.assert_awaited_once()


def _servers() -> list[AliveServerInfo]:
    return [AliveServerInfo(id=server_id, generated_name=f"srv-{server_id}") for server_id in (1, 2, 3)]


async def _stop_client(client_id) -> None:
    await client_router._task_stop_client(
        servers_info=_servers(),
        client_id=client_id,
        namespace=NAMESPACE,
        async_operation_id=OPERATION_ID,
    )


@pytest.mark.parametrize("error", DELETION_ERRORS, ids=type)
async def test_stop_client_marks_only_the_failed_server_deletion_failed(collaborators, error):
    client_id = uuid4()
    collaborators.clean_up_server.side_effect = [None, error, None]

    await _stop_client(client_id)

    assert collaborators.clean_up_server.await_args_list == [
        call(name=f"srv-{server_id}", namespace=NAMESPACE) for server_id in (1, 2, 3)
    ]
    assert _server_status_writes(collaborators) == [
        (1, AvailabilityStatus.DELETION_FAILED),
        (2, AvailabilityStatus.DELETION_FAILED),
        (2, AvailabilityStatus.DELETION_FAILED),
        (3, AvailabilityStatus.DELETION_FAILED),
    ]
    assert collaborators.settle_server_deletion.await_args_list == [call(server_id=1), call(server_id=3)]
    collaborators.update_client_status.assert_awaited_once_with(
        client_id=client_id, availability_status=AvailabilityStatus.DELETION_FAILED
    )
    collaborators.update_operation_with_error.assert_awaited_once()
    assert _operation_statuses(collaborators) == [AsyncOperationStatus.IN_PROGRESS]


async def test_stop_client_leaves_the_reuse_pool_before_deleting_each_server(collaborators):
    collaborators.clean_up_server.side_effect = [None, ResourceDeletionFailedException("delete failed"), None]

    await _stop_client(uuid4())

    order = [
        (name, kwargs.get("name") or kwargs.get("server_id"))
        for name, _, kwargs in collaborators.mock_calls
        if name in ("clean_up_server", "update_server_status", "settle_server_deletion")
    ]
    assert order == [
        ("update_server_status", 1),
        ("clean_up_server", "srv-1"),
        ("settle_server_deletion", 1),
        ("update_server_status", 2),
        ("clean_up_server", "srv-2"),
        ("update_server_status", 2),
        ("update_server_status", 3),
        ("clean_up_server", "srv-3"),
        ("settle_server_deletion", 3),
    ]


async def test_stop_client_deletes_even_when_in_progress_write_fails(collaborators):
    collaborators.update_operation_status.side_effect = _db_error()
    collaborators.clean_up_server.side_effect = [None, ResourceDeletionFailedException("delete failed"), None]

    await _stop_client(uuid4())

    assert collaborators.clean_up_server.await_count == 3
    assert _server_status_writes(collaborators) == [
        (1, AvailabilityStatus.DELETION_FAILED),
        (2, AvailabilityStatus.DELETION_FAILED),
        (2, AvailabilityStatus.DELETION_FAILED),
        (3, AvailabilityStatus.DELETION_FAILED),
    ]
    assert collaborators.settle_server_deletion.await_args_list == [call(server_id=1), call(server_id=3)]
