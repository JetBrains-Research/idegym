"""Unit tests for deploy_server adopting objects left behind by an earlier attempt."""

import json

import pytest
from idegym.backend.utils.kubernetes_client import deploy_server
from kubernetes_asyncio.client import ApiException

pytestmark = pytest.mark.unit


def _already_exists() -> ApiException:
    exception = ApiException(status=409, reason="Conflict")
    exception.body = json.dumps({"reason": "AlreadyExists"})
    return exception


async def _deploy():
    await deploy_server(image_tag="img:latest", server_name="srv", namespace="idegym")


async def test_existing_deployment_is_read_back_for_owner_references(kube_clients, mocker):
    existing = mocker.MagicMock()
    existing.api_version = "apps/v1"
    existing.kind = "Deployment"
    existing.metadata.name = "srv"
    existing.metadata.uid = "existing-uid"
    kube_clients.apps.create_namespaced_deployment.side_effect = _already_exists()
    kube_clients.apps.read_namespaced_deployment = mocker.AsyncMock(return_value=existing)

    await _deploy()

    kube_clients.apps.read_namespaced_deployment.assert_awaited_once_with(name="srv", namespace="idegym")
    service = kube_clients.core.create_namespaced_service.await_args.kwargs["body"]
    pdb = kube_clients.policy.create_namespaced_pod_disruption_budget.await_args.kwargs["body"]
    assert service.metadata.owner_references[0].uid == "existing-uid"
    assert pdb.metadata.owner_references[0].uid == "existing-uid"


async def test_existing_service_and_pdb_do_not_raise(kube_clients):
    kube_clients.core.create_namespaced_service.side_effect = _already_exists()
    kube_clients.policy.create_namespaced_pod_disruption_budget.side_effect = _already_exists()

    await _deploy()


async def test_other_api_errors_still_raise(kube_clients):
    kube_clients.apps.create_namespaced_deployment.side_effect = ApiException(status=403, reason="Forbidden")

    with pytest.raises(ApiException):
        await _deploy()
