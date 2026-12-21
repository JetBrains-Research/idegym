"""What the routers' operations do when the queue resumes, retries or abandons them.

A resumed START_SERVER must neither reserve quota twice nor deploy a second server, a transient
failure must leave the objects the retry builds on, and a task that lost its lease must not touch
what the new owner is running. Every database and Kubernetes collaborator is mocked on the router
module; the queue's own ``retry_later`` runs for real against a mocked ``defer_operation``.
"""

from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from typing import Optional
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from idegym.api.orchestrator.clients import AvailabilityStatus, RegisterClientRequest, StopClientRequest
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.api.orchestrator.servers import (
    RestartServerRequest,
    ServerReuseStrategy,
    StartServerRequest,
    StopServerRequest,
)
from idegym.orchestrator import operation_queue
from idegym.orchestrator.database.claims import Claim, LeaseLostError, current_claim
from idegym.orchestrator.router import client as client_router
from idegym.orchestrator.router import server as server_router
from idegym.orchestrator.util import decorators
from kubernetes_asyncio.client import ApiException
from sqlalchemy.exc import OperationalError

NOW = 10_000_000
OPERATION_ID = 7
SCHEDULED_AT = NOW - 60_000
NAMESPACE = "idegym"

SERVER_COLLABORATORS = (
    "find_matching_finished_server_in_db",
    "validate_client",
    "check_resources_and_save_server_in_db",
    "update_server_owner",
    "deploy_server",
    "wait_for_pods_ready",
    "restart_pods",
    "clean_up_server",
    "get_owned_server",
    "update_server_status",
    "settle_server_deletion",
    "update_operation_status",
    "update_operation_with_error",
)


@pytest.fixture
def mocks(mocker) -> SimpleNamespace:
    """One mock per collaborator, patched in every module that looks it up."""
    found = {}
    for name in SERVER_COLLABORATORS:
        mock = mocker.AsyncMock()
        for module in (server_router, client_router, decorators):
            if hasattr(module, name):
                mocker.patch.object(module, name, mock)
        found[name] = mock
    found["extract_resources_request"] = mocker.patch.object(
        server_router, "extract_resources_request", return_value=(1.0, 1.0)
    )
    found["find_matching_finished_server_in_db"].return_value = (None, "client-name")
    found["validate_client"].return_value = SimpleNamespace(name="client-name")
    found["check_resources_and_save_server_in_db"].return_value = _server(id=11, created_at=NOW)
    mocker.patch.object(server_router, "current_time_millis", lambda: NOW)
    return SimpleNamespace(**found)


@pytest.fixture
def defer(mocker):
    @asynccontextmanager
    async def session():
        yield mocker.MagicMock()

    mocker.patch.object(operation_queue, "get_db_session", session)
    mocker.patch.object(operation_queue, "_settings", operation_queue.OperationQueueConfig())
    return mocker.patch.object(operation_queue, "defer_operation", mocker.AsyncMock(return_value=True))


@contextmanager
def claimed(attempt: int = 1):
    token = current_claim.set(Claim(operation_id=OPERATION_ID, owner="pod-a:1", attempt=attempt, replayable=True))
    try:
        yield
    finally:
        current_claim.reset(token)


def _server(**overrides) -> SimpleNamespace:
    fields = {
        "id": 5,
        "server_name": "srv",
        "image_tag": "registry.test/env:latest",
        "namespace": NAMESPACE,
        "availability": AvailabilityStatus.ALIVE,
        "created_at": SCHEDULED_AT + 1_000,
        "details": None,
    }
    fields.update(overrides)
    return SimpleNamespace(generated_name=f"srv-{fields['id']}", **fields)


def _start_request(**overrides) -> StartServerRequest:
    fields = {"client_id": uuid4(), "image_tag": "registry.test/env:latest", "server_name": "srv"}
    fields.update(overrides)
    return StartServerRequest(**fields)


def _operation(request, server_id: Optional[int] = None, deadline_at: Optional[int] = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=OPERATION_ID,
        request=request.model_dump_json(),
        client_id=request.client_id,
        server_id=server_id,
        scheduled_at=SCHEDULED_AT,
        deadline_at=deadline_at,
    )


def _statuses(mocks: SimpleNamespace) -> list[AsyncOperationStatus]:
    return [c.kwargs["async_operation_status"] for c in mocks.update_operation_status.await_args_list]


def _result(mocks: SimpleNamespace):
    return mocks.update_operation_status.await_args.kwargs["result"]


def _server_writes(mocks: SimpleNamespace) -> list[tuple[int, AvailabilityStatus]]:
    return [
        (c.kwargs["server_id"], c.kwargs["availability_status"]) for c in mocks.update_server_status.await_args_list
    ]


# --------------------------------------------------------------------------------------
# Resuming START_SERVER
# --------------------------------------------------------------------------------------


async def test_resuming_a_start_with_its_server_linked_deploys_that_server_without_reserving_again(mocks) -> None:
    mocks.get_owned_server.return_value = _server()
    request = _start_request()

    await server_router._resume_start_server(_operation(request, server_id=5), config=MagicMock())

    mocks.check_resources_and_save_server_in_db.assert_not_awaited()
    mocks.find_matching_finished_server_in_db.assert_not_awaited()
    mocks.get_owned_server.assert_awaited_once_with(client_id=request.client_id, server_id=5)
    assert mocks.deploy_server.await_args.kwargs["server_name"] == "srv-5"
    assert mocks.wait_for_pods_ready.await_args.kwargs["label_selector"] == "app=srv-5"
    assert _server_writes(mocks) == [(5, AvailabilityStatus.ALIVE)]
    assert _statuses(mocks) == [AsyncOperationStatus.IN_PROGRESS, AsyncOperationStatus.SUCCEEDED]
    assert (_result(mocks).server_id, _result(mocks).reused) == (5, False)


async def test_a_resumed_start_waits_only_for_what_is_left_of_its_deadline(mocks) -> None:
    mocks.get_owned_server.return_value = _server()
    request = _start_request(server_start_wait_timeout_in_seconds=300)

    await server_router._resume_start_server(
        _operation(request, server_id=5, deadline_at=NOW + 30_000), config=MagicMock()
    )

    assert mocks.wait_for_pods_ready.await_args.kwargs["wait_timeout"] == 30


async def test_resuming_a_start_with_no_linked_server_starts_over_including_the_reservation(mocks) -> None:
    request = _start_request()

    await server_router._resume_start_server(_operation(request), config=MagicMock())

    mocks.get_owned_server.assert_not_awaited()
    mocks.check_resources_and_save_server_in_db.assert_awaited_once()
    assert mocks.check_resources_and_save_server_in_db.await_args.kwargs["async_operation_id"] == OPERATION_ID
    assert mocks.deploy_server.await_args.kwargs["server_name"] == "srv-11"
    assert _statuses(mocks)[-1] == AsyncOperationStatus.SUCCEEDED


async def test_resuming_a_restart_reuse_restarts_the_linked_server_again_without_relinking_it(mocks) -> None:
    mocks.get_owned_server.return_value = _server(availability=AvailabilityStatus.REUSED, created_at=SCHEDULED_AT - 1)
    request = _start_request(reuse_strategy=ServerReuseStrategy.RESTART)

    await server_router._resume_start_server(_operation(request, server_id=5), config=MagicMock())

    assert mocks.restart_pods.await_args.kwargs["name"] == "srv-5"
    mocks.update_server_owner.assert_not_awaited()
    mocks.find_matching_finished_server_in_db.assert_not_awaited()
    mocks.deploy_server.assert_not_awaited()
    assert _server_writes(mocks) == [(5, AvailabilityStatus.ALIVE)]
    assert (_result(mocks).reused, _result(mocks).need_to_reset) == (True, False)


async def test_resuming_a_reset_reuse_hands_the_server_back_to_be_reset(mocks) -> None:
    mocks.get_owned_server.return_value = _server(availability=AvailabilityStatus.REUSED, created_at=SCHEDULED_AT - 1)
    request = _start_request(reuse_strategy=ServerReuseStrategy.RESET)

    await server_router._resume_start_server(_operation(request, server_id=5), config=MagicMock())

    mocks.restart_pods.assert_not_awaited()
    mocks.deploy_server.assert_not_awaited()
    assert _server_writes(mocks) == []
    assert (_result(mocks).reused, _result(mocks).need_to_reset) == (True, True)


async def test_resuming_a_start_whose_server_is_terminal_fails_the_operation(mocks) -> None:
    mocks.get_owned_server.return_value = _server(availability=AvailabilityStatus.CRASHED, details="OOMKilled")

    await server_router._resume_start_server(_operation(_start_request(), server_id=5), config=SimpleNamespace())

    mocks.deploy_server.assert_not_awaited()
    mocks.clean_up_server.assert_not_awaited()
    kwargs = mocks.update_operation_with_error.await_args.kwargs
    assert kwargs["status_code"] == 410
    assert "CRASHED" in kwargs["body"] and "OOMKilled" in kwargs["body"]


async def test_a_fresh_reuse_links_the_server_before_restarting_it(mocks, mocker) -> None:
    order = mocker.Mock()
    order.attach_mock(mocks.update_server_owner, "update_server_owner")
    order.attach_mock(mocks.restart_pods, "restart_pods")
    mocks.find_matching_finished_server_in_db.return_value = (_server(), "client-name")
    request = _start_request(reuse_strategy=ServerReuseStrategy.RESTART)

    await server_router._task_start_server(config=mocker.MagicMock(), request=request, async_operation_id=OPERATION_ID)

    assert [name for name, _, _ in order.mock_calls] == ["update_server_owner", "restart_pods"]
    assert mocks.update_server_owner.await_args.kwargs["async_operation_id"] == OPERATION_ID


# --------------------------------------------------------------------------------------
# Failures of START_SERVER
# --------------------------------------------------------------------------------------


async def _start() -> StartServerRequest:
    request = _start_request()
    await server_router._task_start_server(config=MagicMock(), request=request, async_operation_id=OPERATION_ID)
    return request


async def test_a_transient_deploy_failure_with_attempts_left_is_retried_without_cleaning_up(mocks, defer) -> None:
    mocks.deploy_server.side_effect = ApiException(status=503)

    with claimed(attempt=1):
        await _start()

    defer.assert_awaited_once()
    mocks.clean_up_server.assert_not_awaited()
    mocks.update_operation_with_error.assert_not_awaited()
    assert AvailabilityStatus.FAILED_TO_START not in [status for _, status in _server_writes(mocks)]


@pytest.mark.parametrize(
    ("error", "attempt"),
    [
        pytest.param(ValueError("bad spec"), 1, id="permanent"),
        pytest.param(ApiException(status=503), 3, id="last-attempt"),
    ],
)
async def test_a_permanent_failure_or_the_last_attempt_cleans_up_and_fails(
    mocks, defer, error: Exception, attempt: int
) -> None:
    mocks.deploy_server.side_effect = error

    with claimed(attempt=attempt):
        request = await _start()

    defer.assert_not_awaited()
    mocks.clean_up_server.assert_awaited_once_with(name="srv-11", namespace=NAMESPACE)
    assert _server_writes(mocks) == [(11, AvailabilityStatus.FAILED_TO_START)]
    kwargs = mocks.update_operation_with_error.await_args.kwargs
    assert kwargs["status_code"] == 500
    message = f"Error creating IdeGYM server for client ID {request.client_id} with tag {request.image_tag}"
    assert kwargs["body"] == server_router.format_error(message=message, exception=error)


async def test_losing_the_lease_at_the_reservation_touches_neither_kubernetes_nor_the_operation(mocks, defer) -> None:
    mocks.check_resources_and_save_server_in_db.side_effect = LeaseLostError("taken over")

    with claimed():
        await _start()

    mocks.deploy_server.assert_not_awaited()
    mocks.clean_up_server.assert_not_awaited()
    mocks.update_server_status.assert_not_awaited()
    mocks.update_operation_with_error.assert_not_awaited()
    assert _statuses(mocks) == [AsyncOperationStatus.IN_PROGRESS]
    defer.assert_not_awaited()


async def test_abandoning_a_start_cleans_up_its_linked_server(mocks) -> None:
    mocks.get_owned_server.return_value = _server()

    await server_router._abandon_start_server(_operation(_start_request(), server_id=5))

    mocks.clean_up_server.assert_awaited_once_with(name="srv-5", namespace=NAMESPACE)
    assert _server_writes(mocks) == [(5, AvailabilityStatus.FAILED_TO_START)]


async def test_abandoning_a_start_that_reserved_nothing_does_nothing(mocks) -> None:
    await server_router._abandon_start_server(_operation(_start_request()))

    mocks.get_owned_server.assert_not_awaited()
    mocks.clean_up_server.assert_not_awaited()
    mocks.update_server_status.assert_not_awaited()


# --------------------------------------------------------------------------------------
# STOP_SERVER and RESTART_SERVER
# --------------------------------------------------------------------------------------


def _stop_operation(request_namespace: str = "elsewhere") -> SimpleNamespace:
    request = StopServerRequest(client_id=uuid4(), server_id=5, namespace=request_namespace)
    return _operation(request, server_id=5)


async def test_a_resumed_stop_deletes_the_server_the_row_names(mocks) -> None:
    mocks.get_owned_server.return_value = _server(namespace="team-ns")

    await server_router._resume_stop_server(_stop_operation(), config=SimpleNamespace())

    mocks.clean_up_server.assert_awaited_once_with(name="srv-5", namespace="team-ns")
    mocks.settle_server_deletion.assert_awaited_once_with(server_id=5)
    assert _statuses(mocks)[-1] == AsyncOperationStatus.SUCCEEDED


async def test_a_stop_that_lost_its_lease_does_not_delete(mocks) -> None:
    mocks.get_owned_server.return_value = _server()
    mocks.update_operation_status.side_effect = LeaseLostError("taken over")

    await server_router._resume_stop_server(_stop_operation(), config=SimpleNamespace())

    mocks.clean_up_server.assert_not_awaited()
    mocks.update_server_status.assert_not_awaited()
    mocks.update_operation_with_error.assert_not_awaited()


async def test_a_transient_stop_failure_is_retried_without_recording_the_failure(mocks, defer) -> None:
    mocks.get_owned_server.return_value = _server()
    mocks.settle_server_deletion.side_effect = OperationalError("UPDATE servers", {}, Exception("gone"))

    with claimed():
        await server_router._resume_stop_server(_stop_operation(), config=SimpleNamespace())

    defer.assert_awaited_once()
    mocks.update_operation_with_error.assert_not_awaited()
    assert _server_writes(mocks) == [(5, AvailabilityStatus.DELETION_FAILED)]


async def test_a_resumed_restart_restarts_the_row_s_server_within_the_deadline(mocks) -> None:
    mocks.get_owned_server.return_value = _server(namespace="team-ns")
    request = RestartServerRequest(client_id=uuid4(), server_id=5, server_start_wait_timeout_in_seconds=300)

    await server_router._resume_restart_server(
        _operation(request, server_id=5, deadline_at=NOW + 45_000), config=MagicMock()
    )

    kwargs = mocks.restart_pods.await_args.kwargs
    assert (kwargs["name"], kwargs["namespace"], kwargs["wait_timeout"]) == ("srv-5", "team-ns", 45)
    assert _server_writes(mocks) == [(5, AvailabilityStatus.ALIVE)]


@pytest.mark.parametrize(
    ("abandon", "status"),
    [
        pytest.param(server_router._abandon_stop_server, AvailabilityStatus.DELETION_FAILED, id="stop"),
        pytest.param(server_router._abandon_restart_server, AvailabilityStatus.RESTART_FAILED, id="restart"),
    ],
)
async def test_abandoning_a_server_operation_records_its_failure_status(mocks, abandon, status) -> None:
    await abandon(_stop_operation())

    assert _server_writes(mocks) == [(5, status)]


# --------------------------------------------------------------------------------------
# STOP_CLIENT and REGISTER_CLIENT_WITH_NODES
# --------------------------------------------------------------------------------------


async def test_a_resumed_client_stop_stops_the_servers_still_alive(mocker) -> None:
    alive = [SimpleNamespace(id=3, generated_name="srv-3")]
    mocker.patch.object(client_router, "find_alive_servers", mocker.AsyncMock(return_value=alive))
    task = mocker.patch.object(client_router, "_task_stop_client", mocker.AsyncMock())
    request = StopClientRequest(client_id=uuid4(), namespace="team-ns")

    await client_router._resume_stop_client(_operation(request), config=SimpleNamespace())

    client_router.find_alive_servers.assert_awaited_once_with(client_id=request.client_id)
    task.assert_awaited_once_with(
        servers_info=alive, client_id=request.client_id, namespace="team-ns", async_operation_id=OPERATION_ID
    )


async def test_abandoning_a_client_stop_marks_the_client_deletion_failed(mocker) -> None:
    update = mocker.patch.object(client_router, "update_client_status", mocker.AsyncMock())
    request = StopClientRequest(client_id=uuid4())

    await client_router._abandon_stop_client(_operation(request))

    update.assert_awaited_once_with(client_id=request.client_id, availability_status=AvailabilityStatus.DELETION_FAILED)


async def test_a_resumed_node_spin_up_reads_the_client_again(mocker) -> None:
    client = SimpleNamespace(id=uuid4(), name="client-name")
    mocker.patch.object(client_router, "validate_client", mocker.AsyncMock(return_value=client))
    task = mocker.patch.object(client_router, "_task_spin_up_client_nodes", mocker.AsyncMock())
    request = RegisterClientRequest(name="client-name", nodes_count=2, namespace="team-ns")
    operation = SimpleNamespace(id=OPERATION_ID, request=request.model_dump_json(), client_id=client.id)
    config = SimpleNamespace(orchestrator=SimpleNamespace(node_pool="pool", scheduling="scheduling"))

    await client_router._resume_spin_up_client_nodes(operation, config=config)

    client_router.validate_client.assert_awaited_once_with(client_id=client.id)
    task.assert_awaited_once_with(
        client=client,
        nodes_count=2,
        namespace="team-ns",
        async_operation_id=OPERATION_ID,
        node_pool="pool",
        scheduling="scheduling",
    )


# --------------------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------------------


def test_only_the_kubernetes_lifecycle_operations_are_replayed() -> None:
    replayed = {
        AsyncOperationType.START_SERVER,
        AsyncOperationType.STOP_SERVER,
        AsyncOperationType.RESTART_SERVER,
        AsyncOperationType.STOP_CLIENT,
        AsyncOperationType.REGISTER_CLIENT_WITH_NODES,
    }
    assert {str(t) for t in replayed} <= set(operation_queue._handlers)
    assert str(AsyncOperationType.FORWARD_REQUEST) not in operation_queue._handlers
    assert str(AsyncOperationType.SNAPSHOT_SERVER) not in operation_queue._handlers


@pytest.mark.parametrize(
    ("submit", "operation_type"),
    [
        pytest.param(
            lambda: server_router.stop_server_request(StopServerRequest(client_id=uuid4(), server_id=5)),
            AsyncOperationType.STOP_SERVER,
            id="stop",
        ),
        pytest.param(
            lambda: server_router.restart_server_with_config(
                RestartServerRequest(client_id=uuid4(), server_id=5, server_start_wait_timeout_in_seconds=120),
                config=SimpleNamespace(orchestrator=SimpleNamespace(scheduling=None)),
            ),
            AsyncOperationType.RESTART_SERVER,
            id="restart",
        ),
    ],
)
async def test_server_operations_are_submitted_to_the_queue(mocker, submit, operation_type) -> None:
    mocker.patch.object(server_router, "validate_server", mocker.AsyncMock(return_value=_server()))
    create = mocker.patch.object(server_router, "create_async_operation", mocker.AsyncMock(return_value=OPERATION_ID))
    submitted = mocker.patch.object(server_router, "submit_operation")
    mocker.patch.object(server_router, "_task_stop_server", mocker.MagicMock())
    mocker.patch.object(server_router, "_task_restart_server", mocker.MagicMock())

    response = await submit()

    assert response.operation_id == OPERATION_ID
    assert submitted.call_args.args[:2] == (OPERATION_ID, operation_type)
    if operation_type == AsyncOperationType.RESTART_SERVER:
        assert create.await_args.kwargs["deadline_ms"] == 120_000
