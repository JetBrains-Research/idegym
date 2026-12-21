from uuid import uuid4

import pytest
from idegym.api.orchestrator.servers import ErrorResponse, StartServerResponse
from idegym.client.exceptions import IdeGYMConnectionError
from idegym.client.operations.servers import ServerOperations

pytestmark = pytest.mark.unit

IMAGE = "registry.test/env:latest"


def _server_operations(mocker, make_request_side_effect, terminal_results: list):
    utils = mocker.MagicMock()
    utils.validate_client_id.side_effect = lambda value: value
    utils.validate_namespace.side_effect = lambda namespace: namespace or "idegym"
    utils.make_request = mocker.AsyncMock(side_effect=make_request_side_effect)
    utils.parse_response.side_effect = lambda response_raw, model_class: model_class.model_validate(response_raw)
    utils.wait_for_async_operation_to_end = mocker.AsyncMock(side_effect=terminal_results)
    return ServerOperations(utils=utils, project=mocker.MagicMock()), utils


def _accepted(client_id) -> dict:
    return {"namespace": "idegym", "client_id": str(client_id), "operation_id": 3}


def _sent_keys(utils) -> list[str]:
    return [call.args[2].idempotency_key for call in utils.make_request.call_args_list]


async def test_start_server_sends_the_callers_key(mocker) -> None:
    client_id = uuid4()
    started = StartServerResponse(namespace="idegym", client_id=client_id, server_id=5)
    operations, utils = _server_operations(mocker, [_accepted(client_id)], [started])

    await operations.start_server(image_tag=IMAGE, client_id=client_id, idempotency_key="my-key")

    assert _sent_keys(utils) == ["my-key"]


async def test_a_lost_connection_is_re_posted_with_the_same_key(mocker) -> None:
    mocker.patch("idegym.client.operations.servers.sleep", new=mocker.AsyncMock())
    client_id = uuid4()
    started = StartServerResponse(namespace="idegym", client_id=client_id, server_id=5)
    operations, utils = _server_operations(mocker, [IdeGYMConnectionError("reset"), _accepted(client_id)], [started])

    response = await operations.start_server(image_tag=IMAGE, client_id=client_id, idempotency_key="my-key")

    assert response is started
    assert _sent_keys(utils) == ["my-key", "my-key"]


async def test_a_connection_error_past_the_deadline_is_raised(mocker) -> None:
    mocker.patch("idegym.client.operations.servers.sleep", new=mocker.AsyncMock())
    operations, _ = _server_operations(mocker, IdeGYMConnectionError("reset"), [])

    with pytest.raises(IdeGYMConnectionError):
        await operations.start_server(
            image_tag=IMAGE, client_id=uuid4(), server_start_wait_timeout_in_seconds=10, retry_delay_in_seconds=1000
        )


async def test_each_429_re_attempt_gets_a_new_key(mocker) -> None:
    mocker.patch("idegym.client.operations.servers.sleep", new=mocker.AsyncMock())
    client_id = uuid4()
    started = StartServerResponse(namespace="idegym", client_id=client_id, server_id=5)
    busy = ErrorResponse(status_code=429, body="quota")
    operations, utils = _server_operations(mocker, [_accepted(client_id)] * 3, [busy, busy, started])

    await operations.start_server(image_tag=IMAGE, client_id=client_id, idempotency_key="key")

    keys = _sent_keys(utils)
    assert keys[0] == "key"
    assert len(set(keys)) == 3
    assert "key-1" not in keys


async def test_a_429_re_attempt_key_fits_the_length_limit(mocker) -> None:
    mocker.patch("idegym.client.operations.servers.sleep", new=mocker.AsyncMock())
    client_id = uuid4()
    started = StartServerResponse(namespace="idegym", client_id=client_id, server_id=5)
    busy = ErrorResponse(status_code=429, body="quota")
    operations, utils = _server_operations(mocker, [_accepted(client_id)] * 2, [busy, started])

    await operations.start_server(image_tag=IMAGE, client_id=client_id, idempotency_key="k" * 128)

    assert len(_sent_keys(utils)[1]) <= 128


async def test_a_generated_key_is_shared_by_the_posts_of_one_call(mocker) -> None:
    mocker.patch("idegym.client.operations.servers.sleep", new=mocker.AsyncMock())
    client_id = uuid4()
    started = StartServerResponse(namespace="idegym", client_id=client_id, server_id=5)
    operations, utils = _server_operations(mocker, [IdeGYMConnectionError("reset"), _accepted(client_id)], [started])

    await operations.start_server(image_tag=IMAGE, client_id=client_id)

    first, second = _sent_keys(utils)
    assert first and first == second
