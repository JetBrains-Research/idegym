"""Operation status once retention has cleared an operation's request and result.

The status response says so in ``payloads_expired_at``, and the SDK poller turns it into a 410
instead of returning ``None`` as if the operation had produced an empty result.
"""

from http import HTTPStatus
from uuid import uuid4

import httpx
import pytest
from idegym.api.orchestrator.operations import AsyncOperationStatusResponse
from idegym.api.orchestrator.servers import ServerActionResponse
from idegym.client.exceptions import IdeGYMNotFoundError
from idegym.client.operations.utils import HTTPUtils, PollingConfig
from idegym.orchestrator.database.models import AsyncOperation


def _status(status: str, result=None, payloads_expired_at=None) -> dict:
    return {
        "id": 1,
        "request_type": "x",
        "status": status,
        "result": result,
        "scheduled_at": 0,
        "payloads_expired_at": payloads_expired_at,
    }


def _polling_utils(statuses: list[dict]) -> tuple[HTTPUtils, list[httpx.Request]]:
    polls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        polls.append(request)
        return httpx.Response(200, json=statuses[min(len(polls), len(statuses)) - 1])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://idegym.test")
    return HTTPUtils(http_client=client, current_namespace="idegym", current_client_id=None), polls


def _polling(wait_timeout: float, poll_interval: float) -> PollingConfig:
    # model_construct, since the field is whole seconds and these tests should not take one.
    return PollingConfig.model_construct(
        initial_delay_in_sec=0.0,
        wait_timeout_in_sec=wait_timeout,
        poll_interval_in_sec=poll_interval,
        factor_for_exponential_wait=1.5,
        max_delay_for_exponential_wait_in_sec=120.0,
    )


# --------------------------------------------------------------------------------------
# Status response
# --------------------------------------------------------------------------------------


def _operation(payloads_expired_at=None) -> AsyncOperation:
    return AsyncOperation(
        id=1,
        request_type="START_SERVER",
        status="SUCCEEDED",
        request=None if payloads_expired_at else '{"a": 1}',
        result=None if payloads_expired_at else '{"b": 2}',
        client_id=uuid4(),
        scheduled_at=0,
        finished_at=10,
        payloads_expired_at=payloads_expired_at,
    )


def test_the_status_response_reports_when_payloads_expired() -> None:
    response = AsyncOperationStatusResponse.model_validate(_operation(payloads_expired_at=123), from_attributes=True)

    assert response.payloads_expired_at == 123
    assert response.request is None
    assert response.result is None


def test_the_status_response_of_a_kept_operation_has_no_expiry() -> None:
    response = AsyncOperationStatusResponse.model_validate(_operation(), from_attributes=True)

    assert response.payloads_expired_at is None
    assert response.result == '{"b": 2}'


def test_a_status_from_an_orchestrator_without_the_field_still_validates() -> None:
    old = {"id": 1, "request_type": "x", "status": "SUCCEEDED", "result": "done", "scheduled_at": 0}

    assert AsyncOperationStatusResponse.model_validate(old).payloads_expired_at is None


# --------------------------------------------------------------------------------------
# Polling
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("response_model", [None, ServerActionResponse])
async def test_polling_an_ended_operation_with_expired_payloads_raises_gone(status, response_model) -> None:
    utils, _ = _polling_utils([_status(status, payloads_expired_at=123)])

    with pytest.raises(IdeGYMNotFoundError, match="removed by operation retention") as raised:
        await utils.wait_for_async_operation_to_end(
            operation_id=1,
            success_response_model=response_model,
            error_response_model=response_model,
            polling_config=_polling(1.0, 0.01),
        )

    assert raised.value.status_code == HTTPStatus.GONE
    assert f"ended with status {status}" in raised.value.message


async def test_polling_waits_past_in_progress_and_then_raises_gone() -> None:
    utils, polls = _polling_utils([_status("IN_PROGRESS"), _status("SUCCEEDED", payloads_expired_at=123)])

    with pytest.raises(IdeGYMNotFoundError):
        await utils.wait_for_async_operation_to_end(operation_id=1, polling_config=_polling(1.0, 0.01))

    assert len(polls) == 2


async def test_polling_an_operation_with_kept_payloads_returns_its_result() -> None:
    utils, _ = _polling_utils([_status("SUCCEEDED", result="done")])

    assert await utils.wait_for_async_operation_to_end(operation_id=1, polling_config=_polling(1.0, 0.01)) == "done"
