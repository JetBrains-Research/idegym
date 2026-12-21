"""Every router that starts a background operation hands it to the queue, which keeps its lease renewed.

A bare ``asyncio.create_task`` would leave the operation unleased, so another orchestrator would
reclaim and fail it while it still runs. Every database and Kubernetes collaborator is mocked.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from idegym.api.config import Config, PodSnapshotConfig
from idegym.api.orchestrator.clients import AvailabilityStatus, RegisterClientRequest, StopClientRequest
from idegym.api.orchestrator.operations import AsyncOperationType
from idegym.api.orchestrator.snapshots import CreateSnapshotRequest
from idegym.orchestrator.router import client as client_router
from idegym.orchestrator.router import forwarding as forwarding_router
from idegym.orchestrator.router import snapshot as snapshot_router
from starlette.datastructures import Headers
from starlette.requests import Request

pytestmark = pytest.mark.unit

OPERATION_ID = 7


def _server() -> SimpleNamespace:
    return SimpleNamespace(
        id=5,
        generated_name="srv-5",
        namespace="idegym",
        service_port=80,
        container_runtime="gvisor",
        snapshot_name=None,
    )


async def test_forward_request_is_submitted_to_the_queue(mocker) -> None:
    mocker.patch.object(forwarding_router, "validate_server", mocker.AsyncMock(return_value=_server()))
    mocker.patch.object(forwarding_router, "create_async_operation", mocker.AsyncMock(return_value=OPERATION_ID))
    mocker.patch.object(forwarding_router, "_task_forward_request", mocker.MagicMock())
    submitted = mocker.patch.object(forwarding_router, "submit_operation")

    response = await forwarding_router.forward_request_to_server(
        client_id=uuid4(),
        server_id=5,
        path="api/tools",
        method="POST",
        headers=Headers({}),
        body="{}",
        http_client=mocker.MagicMock(),
    )

    assert response.async_operation_id == OPERATION_ID
    assert submitted.call_args.args[:2] == (OPERATION_ID, AsyncOperationType.FORWARD_REQUEST)


async def test_snapshot_is_submitted_to_the_queue(mocker) -> None:
    config = Config()
    config.orchestrator.pod_snapshot = PodSnapshotConfig(enabled=True)
    low_level_request = Request(
        {"type": "http", "method": "POST", "headers": [], "app": SimpleNamespace(state=SimpleNamespace(config=config))}
    )
    mocker.patch.object(snapshot_router, "validate_server", mocker.AsyncMock(return_value=_server()))
    mocker.patch.object(snapshot_router, "create_async_operation", mocker.AsyncMock(return_value=OPERATION_ID))
    mocker.patch.object(snapshot_router, "_task_create_snapshot", mocker.MagicMock())
    submitted = mocker.patch.object(snapshot_router, "submit_operation")

    response = await snapshot_router.create_snapshot(
        CreateSnapshotRequest(client_id=uuid4(), server_id=5), low_level_request
    )

    assert response.operation_id == OPERATION_ID
    assert submitted.call_args.args[:2] == (OPERATION_ID, AsyncOperationType.SNAPSHOT_SERVER)


async def test_stop_client_is_submitted_to_the_queue(mocker) -> None:
    mocker.patch.object(client_router, "validate_client", mocker.AsyncMock())
    mocker.patch.object(client_router, "find_alive_servers", mocker.AsyncMock(return_value=[]))
    mocker.patch.object(client_router, "create_async_operation", mocker.AsyncMock(return_value=OPERATION_ID))
    mocker.patch.object(client_router, "_task_stop_client", mocker.MagicMock())
    submitted = mocker.patch.object(client_router, "submit_operation")

    response = await client_router.stop_client(StopClientRequest(client_id=uuid4()))

    assert response.operation_id == OPERATION_ID
    assert submitted.call_args.args[:2] == (OPERATION_ID, AsyncOperationType.STOP_CLIENT)


async def test_node_registration_is_submitted_to_the_queue(mocker) -> None:
    client = SimpleNamespace(
        id=uuid4(),
        name="c",
        namespace="idegym",
        nodes_count=2,
        created_at=0,
        last_heartbeat_time=0,
        availability=AvailabilityStatus.ALIVE,
    )
    mocker.patch.object(
        client_router, "safely_register_new_client_in_db", mocker.AsyncMock(return_value=(client, True))
    )
    mocker.patch.object(client_router, "create_async_operation", mocker.AsyncMock(return_value=OPERATION_ID))
    mocker.patch.object(client_router, "_task_spin_up_client_nodes", mocker.MagicMock())
    submitted = mocker.patch.object(client_router, "submit_operation")

    response = await client_router.register_client_with_node_pool(
        RegisterClientRequest(name="c", nodes_count=2), node_pool=mocker.MagicMock(), scheduling=mocker.MagicMock()
    )

    assert response.operation_id == OPERATION_ID
    assert submitted.call_args.args[:2] == (OPERATION_ID, AsyncOperationType.REGISTER_CLIENT_WITH_NODES)
