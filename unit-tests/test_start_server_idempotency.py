"""A start request carrying an idempotency key creates its operation, and its server, once.

The database is replaced by a fake of ``save_async_operation_once`` that keeps the unique index on
(client_id, idempotency_key) in a dict, so the router and the helper run as they do in production.
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from idegym.api.orchestrator.operations import AsyncOperationType
from idegym.api.orchestrator.servers import StartServerRequest
from idegym.orchestrator.database import helpers
from idegym.orchestrator.router import server as server_router
from idegym.orchestrator.snapshot_pipeline import compute_hash_for_start_request

pytestmark = pytest.mark.unit


def _request(**overrides) -> StartServerRequest:
    fields = {"client_id": uuid4(), "image_tag": "registry.test/env:latest", "server_name": "srv"}
    fields.update(overrides)
    return StartServerRequest(**fields)


class _Operations:
    def __init__(self):
        self.rows = {}
        self.unkeyed = 0

    async def save_once(
        self,
        db,
        async_operation_type,
        client_id,
        idempotency_key,
        request_hash,
        server_id=None,
        request=None,
        lease_owner=None,
        lease_expires_at=None,
        deadline_at=None,
    ):
        key = (client_id, idempotency_key)
        if key in self.rows:
            return self.rows[key], False
        self.rows[key] = SimpleNamespace(
            id=len(self.rows) + self.unkeyed + 1, request_type=str(async_operation_type), request_hash=request_hash
        )
        return self.rows[key], True

    async def save(
        self,
        db,
        async_operation_type,
        client_id=None,
        server_id=None,
        request=None,
        lease_owner=None,
        lease_expires_at=None,
        deadline_at=None,
    ):
        self.unkeyed += 1
        return SimpleNamespace(id=len(self.rows) + self.unkeyed)


@pytest.fixture
def operations(mocker) -> _Operations:
    fake = _Operations()

    @asynccontextmanager
    async def session():
        yield mocker.MagicMock()

    mocker.patch.object(helpers, "get_db_session", session)
    mocker.patch.object(helpers, "save_async_operation_once", fake.save_once)
    mocker.patch.object(helpers, "save_async_operation", fake.save)
    return fake


@pytest.fixture
def spawned(mocker):
    mocker.patch.object(server_router, "_task_start_server", mocker.MagicMock())
    return mocker.patch.object(server_router, "submit_operation")


async def _start(request: StartServerRequest):
    return await server_router.start_server_with_config(request=request, config=SimpleNamespace())


async def test_a_repeated_key_returns_the_first_operation_and_starts_once(operations, spawned) -> None:
    request = _request(idempotency_key="run-42")

    first = await _start(request)
    second = await _start(request.model_copy())

    assert first.operation_id == second.operation_id
    assert len(operations.rows) == 1
    spawned.assert_called_once()


async def test_a_repeat_with_labels_in_another_order_is_still_a_repeat(operations, spawned) -> None:
    client_id = uuid4()
    first = await _start(_request(client_id=client_id, idempotency_key="k", labels={"a": "1", "b": "2"}))
    second = await _start(_request(client_id=client_id, idempotency_key="k", labels={"b": "2", "a": "1"}))

    assert first.operation_id == second.operation_id
    spawned.assert_called_once()


async def test_the_same_key_with_another_body_is_a_conflict(operations, spawned) -> None:
    client_id = uuid4()
    first = await _start(_request(client_id=client_id, idempotency_key="run-42"))

    with pytest.raises(HTTPException) as raised:
        await _start(_request(client_id=client_id, idempotency_key="run-42", image_tag="registry.test/other:1"))

    assert raised.value.status_code == 409
    assert "'run-42'" in raised.value.detail
    assert f"operation {first.operation_id}" in raised.value.detail
    assert "registry.test" not in raised.value.detail
    spawned.assert_called_once()


async def test_the_same_key_for_another_operation_type_is_a_conflict(operations) -> None:
    request = _request(idempotency_key="k")
    await helpers.create_async_operation_once(
        async_operation_type=AsyncOperationType.START_SERVER,
        client_id=request.client_id,
        request=request,
        idempotency_key="k",
    )

    with pytest.raises(HTTPException) as raised:
        await helpers.create_async_operation_once(
            async_operation_type=AsyncOperationType.RESTART_SERVER,
            client_id=request.client_id,
            request=request,
            idempotency_key="k",
        )

    assert raised.value.status_code == 409


async def test_keys_are_scoped_to_the_client(operations, spawned) -> None:
    first = await _start(_request(idempotency_key="shared"))
    second = await _start(_request(idempotency_key="shared"))

    assert first.operation_id != second.operation_id
    assert spawned.call_count == 2


async def test_a_request_without_a_key_creates_an_operation_every_time(operations, spawned) -> None:
    request = _request()

    first = await _start(request)
    second = await _start(request)

    assert first.operation_id != second.operation_id
    assert operations.rows == {}
    assert spawned.call_count == 2


def test_the_key_does_not_change_the_snapshot_hash() -> None:
    request = _request()

    assert compute_hash_for_start_request(request) == compute_hash_for_start_request(
        request.model_copy(update={"idempotency_key": "run-42"})
    )


@pytest.mark.parametrize("key", ["", "k" * 129])
def test_an_empty_or_overlong_key_is_rejected(key: str) -> None:
    with pytest.raises(ValueError):
        _request(idempotency_key=key)
