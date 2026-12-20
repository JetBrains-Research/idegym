"""Unit tests for how ``kubernetes_client`` reports deletions and retries creations.

A deletion result decides whether a server's quota is released, so an API outage must surface as
an error rather than as "already gone". The Kubernetes API is mocked and backoff sleeps patched out.
"""

import json
from types import SimpleNamespace

import pytest
from idegym.api.exceptions import KubernetesUnavailableException, ResourceDeletionFailedException
from idegym.backend.utils import kubernetes_client as kc
from kubernetes_asyncio.client import ApiException

pytestmark = pytest.mark.unit


def _api_error(status: int, reason: str = "") -> ApiException:
    error = ApiException(status=status, reason=reason)
    error.body = json.dumps({"kind": "Status", "reason": reason})
    return error


@pytest.fixture(autouse=True)
def no_backoff(mocker):
    return mocker.patch.object(kc, "sleep", mocker.AsyncMock())


@pytest.fixture
def apis(mocker) -> SimpleNamespace:
    apps = mocker.MagicMock()
    apps.list_namespaced_deployment = mocker.AsyncMock(return_value=SimpleNamespace(items=[]))
    apps.delete_namespaced_deployment = mocker.AsyncMock()
    core = mocker.MagicMock()
    core.list_namespaced_service = mocker.AsyncMock(return_value=SimpleNamespace(items=[]))
    core.delete_namespaced_service = mocker.AsyncMock()
    clients = (apps, mocker.MagicMock(), core, mocker.MagicMock(), mocker.MagicMock())
    mocker.patch.object(kc, "create_clients", mocker.AsyncMock(return_value=clients))
    return SimpleNamespace(apps=apps, core=core)


async def test_exists_raises_when_every_query_fails(mocker):
    query = mocker.AsyncMock(side_effect=_api_error(500, "InternalError"))

    with pytest.raises(KubernetesUnavailableException) as raised:
        await kc.exists_with_retries(query, "srv", "deployment", "ns", max_retries=3)

    assert query.await_count == 3
    assert isinstance(raised.value.__cause__, ApiException)


async def test_exists_recovers_from_a_transient_failure(mocker):
    query = mocker.AsyncMock(side_effect=[_api_error(503), SimpleNamespace(items=[])])

    assert await kc.exists_with_retries(query, "srv", "deployment", "ns") is False
    assert query.await_count == 2


async def test_clean_up_skips_delete_when_deployment_is_absent(apis):
    await kc.clean_up_server(name="srv", namespace="ns")

    apis.apps.delete_namespaced_deployment.assert_not_awaited()


async def test_clean_up_treats_delete_404_as_gone(apis):
    apis.apps.list_namespaced_deployment.return_value = SimpleNamespace(items=[object()])
    apis.apps.delete_namespaced_deployment.side_effect = _api_error(404, "NotFound")

    await kc.clean_up_server(name="srv", namespace="ns")

    apis.apps.delete_namespaced_deployment.assert_awaited_once()


async def test_clean_up_raises_when_delete_keeps_failing(apis):
    apis.apps.list_namespaced_deployment.return_value = SimpleNamespace(items=[object()])
    apis.apps.delete_namespaced_deployment.side_effect = _api_error(500, "InternalError")

    with pytest.raises(ResourceDeletionFailedException):
        await kc.clean_up_server(name="srv", namespace="ns", max_retries=3)

    assert apis.apps.delete_namespaced_deployment.await_count == 3


async def test_clean_up_reports_an_outage_instead_of_success(apis):
    apis.apps.list_namespaced_deployment.side_effect = _api_error(503, "ServiceUnavailable")

    with pytest.raises(KubernetesUnavailableException):
        await kc.clean_up_server(name="srv", namespace="ns")

    apis.apps.delete_namespaced_deployment.assert_not_awaited()


async def test_delete_service_treats_404_as_gone(apis):
    apis.core.delete_namespaced_service.side_effect = _api_error(404, "NotFound")

    await kc.delete_service(name="srv", namespace="ns")

    assert apis.core.delete_namespaced_service.await_args.kwargs["name"] == "srv"


async def test_delete_service_raises_when_delete_keeps_failing(apis):
    apis.core.delete_namespaced_service.side_effect = _api_error(500, "InternalError")

    with pytest.raises(ResourceDeletionFailedException):
        await kc.delete_service(name="srv", namespace="ns", max_retries=2)

    assert apis.core.delete_namespaced_service.await_count == 2


async def test_list_sandbox_resources_filters_by_label(apis):
    deployment, service = object(), object()
    apis.apps.list_namespaced_deployment.return_value = SimpleNamespace(items=[deployment])
    apis.core.list_namespaced_service.return_value = SimpleNamespace(items=[service])

    result = await kc.list_sandbox_resources("app=idegym", "ns")

    assert result == ([deployment], [service])
    expected = {"namespace": "ns", "label_selector": "app=idegym"}
    assert apis.apps.list_namespaced_deployment.await_args.kwargs == expected
    assert apis.core.list_namespaced_service.await_args.kwargs == expected


async def test_list_sandbox_resources_propagates_api_errors(apis):
    apis.core.list_namespaced_service.side_effect = _api_error(403, "Forbidden")

    with pytest.raises(ApiException):
        await kc.list_sandbox_resources("app=idegym", "ns")


async def _deploy(kube_clients) -> None:
    await kc.deploy_server(image_tag="img:latest", server_name="srv", namespace="ns")


def _owner_uids(create_mock) -> list[str]:
    return [ref.uid for ref in create_mock.await_args.kwargs["body"].metadata.owner_references]


async def test_deploy_retries_a_quota_conflict(kube_clients, no_backoff):
    created = kube_clients.apps.create_namespaced_deployment.return_value
    kube_clients.apps.create_namespaced_deployment.side_effect = [
        _api_error(409, "Conflict"),
        _api_error(409, "Conflict"),
        created,
    ]

    await _deploy(kube_clients)

    assert kube_clients.apps.create_namespaced_deployment.await_count == 3
    assert no_backoff.await_count == 2
    assert _owner_uids(kube_clients.core.create_namespaced_service) == ["uid-123"]


async def test_deploy_backoff_is_bounded_and_jittered(kube_clients, no_backoff):
    created = kube_clients.apps.create_namespaced_deployment.return_value
    kube_clients.apps.create_namespaced_deployment.side_effect = [_api_error(503)] * 7 + [created]

    await _deploy(kube_clients)

    delays = [call.args[0] for call in no_backoff.await_args_list]
    assert len(delays) == 7
    assert all(0 < delay <= kc._CREATE_RETRY_MAX_SECONDS for delay in delays)
    assert delays[0] <= kc._CREATE_RETRY_BASE_SECONDS


async def test_deploy_gives_up_after_the_last_attempt(kube_clients):
    kube_clients.apps.create_namespaced_deployment.side_effect = _api_error(429, "TooManyRequests")

    with pytest.raises(ApiException):
        await _deploy(kube_clients)

    assert kube_clients.apps.create_namespaced_deployment.await_count == kc._CREATE_RETRY_ATTEMPTS
    kube_clients.core.create_namespaced_service.assert_not_awaited()


async def test_deploy_adopts_a_deployment_an_earlier_attempt_created(kube_clients, mocker):
    existing = mocker.MagicMock()
    existing.api_version, existing.kind = "apps/v1", "Deployment"
    existing.metadata.name, existing.metadata.uid = "srv", "uid-existing"
    kube_clients.apps.create_namespaced_deployment.side_effect = _api_error(409, "AlreadyExists")
    kube_clients.apps.read_namespaced_deployment = mocker.AsyncMock(return_value=existing)

    await _deploy(kube_clients)

    kube_clients.apps.read_namespaced_deployment.assert_awaited_once_with(name="srv", namespace="ns")
    assert _owner_uids(kube_clients.core.create_namespaced_service) == ["uid-existing"]
    assert _owner_uids(kube_clients.policy.create_namespaced_pod_disruption_budget) == ["uid-existing"]


async def test_deploy_counts_an_existing_service_as_created(kube_clients):
    kube_clients.core.create_namespaced_service.side_effect = _api_error(409, "AlreadyExists")

    await _deploy(kube_clients)

    kube_clients.core.create_namespaced_service.assert_awaited_once()
    kube_clients.policy.create_namespaced_pod_disruption_budget.assert_awaited_once()


async def test_deploy_raises_a_bad_request_immediately(kube_clients, no_backoff):
    kube_clients.apps.create_namespaced_deployment.side_effect = _api_error(400, "BadRequest")

    with pytest.raises(ApiException):
        await _deploy(kube_clients)

    kube_clients.apps.create_namespaced_deployment.assert_awaited_once()
    no_backoff.assert_not_awaited()


@pytest.mark.parametrize("body", [None, "", "not json", b"[1]", json.dumps({"reason": None})])
def test_reason_is_empty_for_an_unparseable_body(body):
    error = ApiException(status=500)
    error.body = body

    assert kc._api_exception_reason(error) == ""
