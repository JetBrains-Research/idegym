import hashlib
import math
import time
from asyncio import sleep
from http import HTTPStatus
from typing import Optional
from uuid import UUID, uuid4

from idegym.api.capabilities import CapabilitiesResponse
from idegym.api.orchestrator.servers import (
    ErrorResponse,
    FinishServerRequest,
    KeepaliveServerRequest,
    KeepaliveServerResponse,
    ListServersResponse,
    RestartServerRequest,
    ServerActionResponse,
    ServerKind,
    ServerReuseStrategy,
    ServerStatusResponse,
    SnapshotRef,
    StartServerRequest,
    StartServerResponse,
    StopServerRequest,
)
from idegym.api.orchestrator.snapshots import (
    CreateSnapshotRequest,
    CreateSnapshotResponse,
    PrepareSnapshotsRequest,
    PrepareSnapshotsResponse,
    PrepareSnapshotsStatusResponse,
    SnapshotExistsRequest,
    SnapshotExistsResponse,
)
from idegym.api.pod_spec import (
    KubernetesEnvFromSource,
    KubernetesPodOverrides,
    KubernetesVolume,
    KubernetesVolumeMount,
)
from idegym.api.resources import KubernetesResources
from idegym.api.status import Status
from idegym.api.type import (
    KubernetesAnnotations,
    KubernetesLabels,
    KubernetesNodeSelector,
    KubernetesObjectName,
    OCIImageName,
)
from idegym.client.exceptions import (
    IdeGYMBusyError,
    IdeGYMConnectionError,
    IdeGYMTimeoutError,
    raise_for_error_response,
)
from idegym.client.operations.project import ProjectOperations
from idegym.client.operations.utils import HTTPUtils, PollingConfig
from idegym.utils.logging import get_logger

logger = get_logger(__name__)

# The orchestrator's start timeout starts after its database work and the deploy, and ends with a
# diagnosis of the pod. The client waits this much longer so that diagnosis, not a bare
# client-side timeout, reaches the caller.
_START_DEADLINE_GRACE_MIN_SECONDS = 60.0
_START_DEADLINE_GRACE_FRACTION = 0.1


def _client_start_deadline(server_start_wait_timeout_in_seconds: float) -> float:
    """How long the client waits for a start that the server was given ``server_start_wait_timeout_in_seconds`` for."""
    grace = max(
        _START_DEADLINE_GRACE_MIN_SECONDS, _START_DEADLINE_GRACE_FRACTION * server_start_wait_timeout_in_seconds
    )
    return server_start_wait_timeout_in_seconds + grace


class ServerOperations:
    def __init__(self, utils: HTTPUtils, project: ProjectOperations) -> None:
        self._utils = utils
        self._project = project

    async def start_server(
        self,
        image_tag: OCIImageName,
        server_name: KubernetesObjectName = "default-idegym-server",
        client_id: Optional[UUID] = None,
        namespace: Optional[str] = None,
        runtime_class_name: Optional[str] = None,
        run_as_root: bool = False,
        service_port: int = 80,
        container_port: int = 8000,
        resources: Optional[KubernetesResources] = None,
        node_selector: Optional[KubernetesNodeSelector] = None,
        volumes: Optional[list[KubernetesVolume]] = None,
        volume_mounts: Optional[list[KubernetesVolumeMount]] = None,
        env_from: Optional[list[KubernetesEnvFromSource]] = None,
        service_account_name: Optional[str] = None,
        pod_overrides: Optional[KubernetesPodOverrides] = None,
        server_start_wait_timeout_in_seconds: int = 300,
        retry_delay_in_seconds: int = 15,
        polling_config: PollingConfig = PollingConfig(),
        reuse_strategy: ServerReuseStrategy = ServerReuseStrategy.RESET,
        server_kind: ServerKind = ServerKind.IDEGYM,
        snapshot: Optional[SnapshotRef] = None,
        max_restarts: int = 0,
        labels: Optional[KubernetesLabels] = None,
        annotations: Optional[KubernetesAnnotations] = None,
        idempotency_key: Optional[str] = None,
    ) -> StartServerResponse | ErrorResponse:
        client_id = self._utils.validate_client_id(client_id)
        namespace = self._utils.validate_namespace(namespace)

        # One client deadline covers the POST, the polling and the 429 retries.
        client_deadline = _client_start_deadline(server_start_wait_timeout_in_seconds)
        start_time = time.time()
        attempts = 0
        rate_limited: Optional[ErrorResponse] = None
        # A failed start stays recorded under its key, so each 429 re-attempt needs a new one, while a
        # re-POST after a lost connection reuses the key and finds the operation the first POST created.
        idempotency_key = idempotency_key or uuid4().hex

        while True:
            elapsed_time = time.time() - start_time
            if elapsed_time >= client_deadline:
                if rate_limited is not None:
                    raise self._still_rate_limited(rate_limited, attempts, client_deadline)
                raise IdeGYMTimeoutError(
                    f"Server start timed out after {client_deadline:g} seconds "
                    f"(the server was given {server_start_wait_timeout_in_seconds})"
                )

            remaining_time = math.ceil(client_deadline - elapsed_time)

            request = StartServerRequest(
                client_id=client_id,
                namespace=namespace,
                image_tag=image_tag,
                server_name=server_name,
                runtime_class_name=runtime_class_name,
                run_as_root=run_as_root,
                service_port=service_port,
                container_port=container_port,
                resources=resources,
                node_selector=node_selector,
                volumes=volumes or [],
                volume_mounts=volume_mounts or [],
                env_from=env_from or [],
                service_account_name=service_account_name,
                pod_overrides=pod_overrides or KubernetesPodOverrides(),
                server_start_wait_timeout_in_seconds=server_start_wait_timeout_in_seconds,
                reuse_strategy=reuse_strategy,
                server_kind=server_kind,
                snapshot=snapshot,
                max_restarts=max_restarts,
                labels=labels or {},
                annotations=annotations or {},
                idempotency_key=idempotency_key if attempts == 0 else self._re_attempt_key(idempotency_key, attempts),
            )
            try:
                response_raw = await self._utils.make_request(
                    "POST", "/api/idegym-servers", request, request_timeout=remaining_time
                )
            except IdeGYMConnectionError as e:
                if time.time() - start_time + retry_delay_in_seconds >= client_deadline:
                    raise
                logger.warning(
                    f"Connection error while starting the server ({e}). Retrying in {retry_delay_in_seconds} seconds..."
                )
                await sleep(retry_delay_in_seconds)
                continue
            response: StartServerResponse | ErrorResponse = self._utils.parse_response(
                response_raw=response_raw, model_class=StartServerResponse
            )

            response = await self._utils.wait_for_async_operation_to_end(
                operation_id=response.operation_id,
                success_response_model=StartServerResponse,
                error_response_model=ErrorResponse,
                polling_config=PollingConfig(
                    initial_delay_in_sec=polling_config.initial_delay_in_sec,
                    wait_timeout_in_sec=remaining_time,
                    poll_interval_in_sec=polling_config.poll_interval_in_sec,
                    factor_for_exponential_wait=polling_config.factor_for_exponential_wait,
                    max_delay_for_exponential_wait_in_sec=polling_config.max_delay_for_exponential_wait_in_sec,
                ),
            )

            if isinstance(response, StartServerResponse):
                if response.need_to_reset:
                    reset_result = await self._project.reset_project(server_id=response.server_id, client_id=client_id)
                    if reset_result.status != Status.SUCCESS:
                        return ErrorResponse(
                            status_code=HTTPStatus.INTERNAL_SERVER_ERROR.value,
                            body=f"Failed to reset project: {reset_result.model_dump()}",
                        )
                    response.need_to_reset = False
                return response

            if isinstance(response, ErrorResponse):
                if response.status_code == HTTPStatus.TOO_MANY_REQUESTS.value:
                    attempts += 1
                    rate_limited = response
                    if time.time() - start_time + retry_delay_in_seconds >= client_deadline:
                        raise self._still_rate_limited(response, attempts, client_deadline)

                    logger.warning(
                        f"Received 429 Too Many Requests error (attempt {attempts}). "
                        f"Retrying in {retry_delay_in_seconds} seconds..."
                    )
                    await sleep(retry_delay_in_seconds)
                else:
                    return response

    @staticmethod
    def _re_attempt_key(idempotency_key: str, attempts: int) -> str:
        # A digest keeps the key within the request's length limit and clear of keys the caller chose itself.
        return hashlib.sha256(f"{idempotency_key}\0{attempts}".encode()).hexdigest()

    @staticmethod
    def _still_rate_limited(response: ErrorResponse, attempts: int, timeout_in_seconds: float) -> IdeGYMBusyError:
        # Ran out of time while still refused for quota: report it as busy, not as a timeout, so
        # an `except IdeGYMBusyError` back-off handler sees it.
        return IdeGYMBusyError(
            f"Server start still rate-limited after {attempts} attempt(s) in {timeout_in_seconds:g} seconds: "
            f"{response.model_dump()}",
            status_code=response.status_code,
            body=response.body,
        )

    async def stop_server(
        self,
        server_id: int,
        client_id: Optional[UUID] = None,
        namespace: Optional[str] = None,
        polling_config: PollingConfig = PollingConfig(),
    ) -> ServerActionResponse:
        """Stop a server and delete its Kubernetes resources.

        Raises an :class:`~idegym.client.exceptions.IdeGYMHTTPError` if the delete fails, rather
        than returning the failure — a caller that did not check used to record a live pod as
        stopped and leak it.
        """
        client_id = self._utils.validate_client_id(client_id)
        namespace = self._utils.validate_namespace(namespace)
        request = StopServerRequest(client_id=client_id, namespace=namespace, server_id=server_id)
        response_raw = await self._utils.make_request("DELETE", "/api/idegym-servers", request)
        response: ServerActionResponse = self._utils.parse_response(
            response_raw=response_raw, model_class=ServerActionResponse
        )
        result = await self._utils.wait_for_async_operation_to_end(
            operation_id=response.operation_id,
            success_response_model=ServerActionResponse,
            error_response_model=ErrorResponse,
            polling_config=polling_config,
        )
        return raise_for_error_response(result, f"Stopping server {server_id}")

    async def restart_server(
        self,
        server_id: int,
        client_id: Optional[UUID] = None,
        namespace: Optional[str] = None,
        server_start_wait_timeout_in_seconds: int = 300,
        polling_config: PollingConfig = PollingConfig(),
    ) -> ServerActionResponse:
        client_id = self._utils.validate_client_id(client_id)
        namespace = self._utils.validate_namespace(namespace)
        request = RestartServerRequest(
            client_id=client_id,
            namespace=namespace,
            server_id=server_id,
            server_start_wait_timeout_in_seconds=server_start_wait_timeout_in_seconds,
        )
        # As in start_server, the client waits a grace period longer than the server's timeout.
        client_deadline = (
            math.ceil(_client_start_deadline(server_start_wait_timeout_in_seconds))
            if server_start_wait_timeout_in_seconds
            else polling_config.wait_timeout_in_sec
        )
        response_raw = await self._utils.make_request(
            "POST", "/api/idegym-servers/restart", request, request_timeout=client_deadline
        )
        response: ServerActionResponse = self._utils.parse_response(
            response_raw=response_raw, model_class=ServerActionResponse
        )
        result = await self._utils.wait_for_async_operation_to_end(
            operation_id=response.operation_id,
            success_response_model=ServerActionResponse,
            error_response_model=ErrorResponse,
            polling_config=PollingConfig(
                initial_delay_in_sec=polling_config.initial_delay_in_sec,
                wait_timeout_in_sec=client_deadline,
                poll_interval_in_sec=polling_config.poll_interval_in_sec,
                factor_for_exponential_wait=polling_config.factor_for_exponential_wait,
                max_delay_for_exponential_wait_in_sec=polling_config.max_delay_for_exponential_wait_in_sec,
            ),
        )
        return raise_for_error_response(result, f"Restarting server {server_id}")

    async def finish_server(
        self, server_id: int, client_id: Optional[UUID] = None, namespace: Optional[str] = None
    ) -> ServerActionResponse:
        client_id = self._utils.validate_client_id(client_id)
        namespace = self._utils.validate_namespace(namespace)
        request = FinishServerRequest(client_id=client_id, namespace=namespace, server_id=server_id)
        response_raw = await self._utils.make_request("POST", "/api/idegym-servers/finish", request)
        return ServerActionResponse.model_validate(response_raw)

    async def list_capabilities(self, server_id: int, client_id: Optional[UUID] = None) -> CapabilitiesResponse:
        client_id = self._utils.validate_client_id(client_id)
        response_raw = await self._utils.make_request(
            "GET",
            f"/api/idegym-servers/{server_id}/capabilities?client_id={client_id}",
        )
        return CapabilitiesResponse.model_validate(response_raw)

    async def list_servers(
        self, client_id: Optional[UUID] = None, include_terminal: bool = False
    ) -> ListServersResponse:
        """List the servers this client owns, newest first."""
        client_id = self._utils.validate_client_id(client_id)
        response_raw = await self._utils.make_request(
            "GET",
            "/api/idegym-servers",
            params={"client_id": str(client_id), "include_terminal": include_terminal},
        )
        return ListServersResponse.model_validate(response_raw)

    async def keepalive_server(
        self,
        server_id: int,
        minutes: float = 15.0,
        client_id: Optional[UUID] = None,
        namespace: Optional[str] = None,
    ) -> KeepaliveServerResponse:
        """Hold the server against the inactivity reaper for the next ``minutes``."""
        client_id = self._utils.validate_client_id(client_id)
        namespace = self._utils.validate_namespace(namespace)
        request = KeepaliveServerRequest(client_id=client_id, namespace=namespace, server_id=server_id, minutes=minutes)
        response_raw = await self._utils.make_request("POST", "/api/idegym-servers/keepalive", request)
        return KeepaliveServerResponse.model_validate(response_raw)

    async def get_server_status(self, server_id: int, client_id: Optional[UUID] = None) -> ServerStatusResponse:
        """Report the server's availability, pod phase and idle time without touching it."""
        client_id = self._utils.validate_client_id(client_id)
        response_raw = await self._utils.make_request(
            "GET",
            f"/api/idegym-servers/{server_id}/status",
            params={"client_id": str(client_id)},
        )
        return ServerStatusResponse.model_validate(response_raw)

    async def snapshot_server(
        self,
        server_id: int,
        client_id: Optional[UUID] = None,
        namespace: Optional[str] = None,
        polling_config: PollingConfig = PollingConfig(),
    ) -> CreateSnapshotResponse:
        """Snapshot the server's pod, raising an ``IdeGYMHTTPError`` if the snapshot fails."""
        client_id = self._utils.validate_client_id(client_id)
        namespace = self._utils.validate_namespace(namespace)
        request = CreateSnapshotRequest(client_id=client_id, namespace=namespace, server_id=server_id)
        response_raw = await self._utils.make_request("POST", "/api/idegym-servers/snapshot", request)
        response: CreateSnapshotResponse = self._utils.parse_response(
            response_raw=response_raw, model_class=CreateSnapshotResponse
        )
        result = await self._utils.wait_for_async_operation_to_end(
            operation_id=response.operation_id,
            success_response_model=CreateSnapshotResponse,
            error_response_model=ErrorResponse,
            polling_config=polling_config,
        )
        return raise_for_error_response(result, f"Snapshotting server {server_id}")

    async def prepare_snapshots(
        self,
        requests: list[StartServerRequest],
        poll_interval: int = 10,
        wait_timeout: Optional[int] = None,
    ) -> PrepareSnapshotsStatusResponse:
        """Submit a batch of start-server requests for snapshot preparation and poll until all complete."""
        import asyncio

        request = PrepareSnapshotsRequest(requests=requests)
        response_raw = await self._utils.make_request("POST", "/api/snapshots/prepare", request)
        response = PrepareSnapshotsResponse.model_validate(response_raw)
        request_id = response.request_id

        logger.info(f"Started prepare snapshots batch request {request_id} for {len(requests)} snapshot(s)")

        async def _poll() -> PrepareSnapshotsStatusResponse:
            while True:
                status_raw = await self._utils.make_request("GET", f"/api/snapshots/prepare/{request_id}")
                result = PrepareSnapshotsStatusResponse.model_validate(status_raw)
                if result.status == "READY":
                    logger.info(
                        f"Prepare request {request_id} ready: {result.succeeded} succeeded, {result.failed} failed"
                    )
                    return result
                logger.info(
                    f"Prepare request {request_id} in progress: "
                    f"{result.succeeded + result.failed}/{result.total_requested} done"
                )
                await sleep(poll_interval)

        if wait_timeout:
            async with asyncio.timeout(wait_timeout):
                return await _poll()
        return await _poll()

    async def snapshot_exists(
        self,
        image_tag: OCIImageName,
        server_name: KubernetesObjectName = "default-idegym-server",
        namespace: Optional[str] = None,
        runtime_class_name: Optional[str] = None,
        run_as_root: bool = False,
        server_kind: ServerKind = ServerKind.IDEGYM,
    ) -> SnapshotExistsResponse:
        """Check whether a snapshot exists for the given server configuration."""
        namespace = self._utils.validate_namespace(namespace)
        request = SnapshotExistsRequest(
            namespace=namespace,
            image_tag=image_tag,
            server_name=server_name,
            runtime_class_name=runtime_class_name,
            run_as_root=run_as_root,
            server_kind=server_kind,
        )
        response_raw = await self._utils.make_request(
            "GET", "/api/snapshots/exists", params=request.model_dump(mode="json", exclude_none=True)
        )
        return SnapshotExistsResponse.model_validate(response_raw)
