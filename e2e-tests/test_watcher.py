"""End-to-end test for the standalone watcher service.

Deploys as part of the Helm chart (see ``e2e-tests/config/values.yaml``), then verifies the
watcher — running in its own deployment, separate from the orchestrator — actually performs
cleanup in-cluster: a stale server row is transitioned to ``KILLED``.
"""

import time

import pytest
from idegym.utils.logging import get_logger
from kubernetes_asyncio.client import ApiException, V1ObjectMeta, V1Pod
from utils import k8s_client
from utils.constants import DEFAULT_NAMESPACE, POSTGRESQL_APP_LABEL, POSTGRESQL_DB, POSTGRESQL_USER, WATCHER_APP_LABEL
from utils.k8s_setup import wait_for_pod_ready

logger = get_logger(__name__)

_PG_SUPERUSER_PASSWORD = "postgres"
_WATCHER_SELECTOR = f"app.kubernetes.io/name={WATCHER_APP_LABEL}"
# The identity the watcher image declares (`watcher/Dockerfile`) and the chart pins by default.
_WATCHER_UID = 1000
_WATCHER_GID = 1000
_RESTRICTED_NAMESPACE = "idegym-e2e-psa-restricted"


def _exec_psql(sql: str) -> str:
    pod_names = k8s_client.list_pod_names(
        namespace=DEFAULT_NAMESPACE, label_selector=f"app.kubernetes.io/name={POSTGRESQL_APP_LABEL}"
    )
    if not pod_names:
        raise RuntimeError(f"No postgresql pod found in namespace {DEFAULT_NAMESPACE}")
    return k8s_client.exec_in_pod(
        pod_name=pod_names[0],
        namespace=DEFAULT_NAMESPACE,
        command=[
            "env",
            f"PGPASSWORD={_PG_SUPERUSER_PASSWORD}",
            "psql",
            "-U",
            POSTGRESQL_USER,
            "-d",
            POSTGRESQL_DB,
            "-tAc",
            sql,
        ],
    )


@pytest.mark.e2e
def test_watcher_cleans_up_stale_server(test_id):
    # The watcher runs in its own deployment; helm --wait already gates on it, but assert explicitly.
    assert wait_for_pod_ready(WATCHER_APP_LABEL, timeout=120), "Watcher pod did not become ready"

    generated_name = f"watcher-e2e-{test_id}"
    now_ms = int(time.time() * 1000)

    # Insert a stale client + server (last_heartbeat_time=0 => always past the inactivity timeout).
    # No backing Kubernetes deployment exists, so the watcher's clean_up_server is a no-op success
    # and the server is transitioned to KILLED.
    insert_sql = (
        "WITH c AS ("
        "  INSERT INTO clients (id, name, namespace, created_at, last_heartbeat_time, availability, nodes_count)"
        f"  VALUES (gen_random_uuid(), 'watcher-e2e', '{DEFAULT_NAMESPACE}', {now_ms}, 0, 'ALIVE', 0)"
        "  RETURNING id"
        ") "
        "INSERT INTO servers (client_id, client_name, server_name, generated_name, namespace, created_at,"
        " last_heartbeat_time, availability, cpu, ram, run_as_root, server_kind, service_port) "
        f"SELECT id, 'watcher-e2e', 'srv', '{generated_name}', '{DEFAULT_NAMESPACE}', {now_ms}, 0, 'ALIVE',"
        " 0, 0, false, 'idegym', 80 FROM c;"
    )
    _exec_psql(insert_sql)
    logger.info(f"Inserted stale server {generated_name}")

    deadline = time.time() + 90
    status = ""
    while time.time() < deadline:
        status = _exec_psql(f"SELECT availability FROM servers WHERE generated_name = '{generated_name}';").strip()
        logger.info(f"Server {generated_name} availability: {status!r}")
        if status == "KILLED":
            return
        time.sleep(3)

    pytest.fail(f"Watcher did not transition stale server to KILLED in time (last status: {status!r})")


@pytest.mark.e2e
def test_watcher_leaves_a_server_held_by_keepalive(test_id):
    """A stale row that would be reaped survives while its keepalive window is open.

    Uses the same always-stale row as the test above, so the only difference between the two
    outcomes is `keepalive_until`.
    """
    assert wait_for_pod_ready(WATCHER_APP_LABEL, timeout=120), "Watcher pod did not become ready"

    generated_name = f"watcher-keepalive-{test_id}"
    now_ms = int(time.time() * 1000)
    held_until_ms = now_ms + 30 * 60 * 1000

    insert_sql = (
        "WITH c AS ("
        "  INSERT INTO clients (id, name, namespace, created_at, last_heartbeat_time, availability, nodes_count)"
        f"  VALUES (gen_random_uuid(), 'watcher-keepalive', '{DEFAULT_NAMESPACE}', {now_ms}, {now_ms}, 'ALIVE', 0)"
        "  RETURNING id"
        ") "
        "INSERT INTO servers (client_id, client_name, server_name, generated_name, namespace, created_at,"
        " last_heartbeat_time, keepalive_until, availability, cpu, ram, run_as_root, server_kind, service_port) "
        f"SELECT id, 'watcher-keepalive', 'srv', '{generated_name}', '{DEFAULT_NAMESPACE}', {now_ms}, 0,"
        f" {held_until_ms}, 'ALIVE', 0, 0, false, 'idegym', 80 FROM c;"
    )
    _exec_psql(insert_sql)
    logger.info(f"Inserted held server {generated_name}")

    # Long enough for several cleanup passes; the unheld test above proves one lands well inside this.
    deadline = time.time() + 90
    while time.time() < deadline:
        status = _exec_psql(f"SELECT availability FROM servers WHERE generated_name = '{generated_name}';").strip()
        assert status == "ALIVE", f"Watcher reaped a server held by keepalive (status: {status!r})"
        time.sleep(5)


def _proc_status_fields(status: str) -> dict[str, str]:
    return dict(line.split(":\t", 1) for line in status.splitlines() if ":\t" in line)


@pytest.mark.e2e
def test_watcher_runs_as_the_image_non_root_user():
    """The default chart runs the watcher as UID/GID 1000, unprivileged, under a seccomp filter.

    Reads PID 1's kernel view rather than the pod spec, so it proves what the container runtime
    applied, not what the chart asked for.
    """
    assert wait_for_pod_ready(WATCHER_APP_LABEL, timeout=120), "Watcher pod did not become ready"
    pods = k8s_client.list_pods(namespace=DEFAULT_NAMESPACE, label_selector=_WATCHER_SELECTOR)
    running = [pod.metadata.name for pod in pods if pod.status and pod.status.phase == "Running"]
    assert running, "No running watcher pod"

    status = _proc_status_fields(
        k8s_client.exec_in_pod(pod_name=running[0], namespace=DEFAULT_NAMESPACE, command=["cat", "/proc/1/status"])
    )

    # Uid/Gid lines list the real, effective, saved and filesystem IDs.
    assert set(status["Uid"].split()) == {str(_WATCHER_UID)}
    assert set(status["Gid"].split()) == {str(_WATCHER_GID)}
    assert status["NoNewPrivs"].strip() == "1", "allowPrivilegeEscalation: false was not applied"
    assert int(status["CapEff"], 16) == 0, "capabilities were not dropped"
    assert int(status["CapBnd"], 16) == 0, "capabilities were not dropped"
    assert status["Seccomp"].strip() == "2", "the RuntimeDefault seccomp filter is not active"


def _watcher_pod(name: str, deployment_name: str, *, secured: bool = True) -> V1Pod:
    spec = k8s_client.read_deployment_pod_spec(namespace=DEFAULT_NAMESPACE, deployment_name=deployment_name)
    # Pod admission requires the service account to exist; the namespace's default one stands in.
    spec.service_account_name = None
    spec.service_account = None
    if not secured:
        spec.security_context = None
        for container in spec.containers:
            container.security_context = None
    return V1Pod(metadata=V1ObjectMeta(name=name), spec=spec)


@pytest.mark.e2e
def test_watcher_pod_spec_is_admitted_under_restricted_pod_security():
    """The watcher's rendered pod spec passes the "restricted" Pod Security Standard.

    The release namespace cannot enforce it (the bundled subcharts and sandbox pods do not
    comply), so the spec is replayed as a server-side dry run into a namespace that does.
    """
    deployments = k8s_client.list_deployment_names(namespace=DEFAULT_NAMESPACE, label_selector=_WATCHER_SELECTOR)
    assert len(deployments) == 1, f"Expected one watcher deployment, found {deployments}"

    k8s_client.ensure_namespace_exists(
        _RESTRICTED_NAMESPACE,
        labels={
            "pod-security.kubernetes.io/enforce": "restricted",
            "pod-security.kubernetes.io/enforce-version": "latest",
        },
    )
    try:
        k8s_client.create_service_account(namespace=_RESTRICTED_NAMESPACE, name="default")

        # Control: without its security context the same spec must be refused, or the namespace
        # is not enforcing and the admission below would prove nothing.
        with pytest.raises(ApiException) as rejected:
            k8s_client.create_pod_dry_run(
                namespace=_RESTRICTED_NAMESPACE,
                pod=_watcher_pod("watcher-psa-control", deployments[0], secured=False),
            )
        assert rejected.value.status == 403, rejected.value.body

        k8s_client.create_pod_dry_run(
            namespace=_RESTRICTED_NAMESPACE,
            pod=_watcher_pod("watcher-psa-probe", deployments[0]),
        )
    finally:
        k8s_client.delete_namespace(_RESTRICTED_NAMESPACE)
