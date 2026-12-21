from asyncio import CancelledError
from os import environ as env
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from idegym.api.capabilities import CapabilitiesResponse
from idegym.api.config import Config, NodePoolConfig, OTELConfig, PodSnapshotConfig, SchedulingConfig
from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.api.orchestrator.operations import AsyncOperationStatus, AsyncOperationType
from idegym.api.orchestrator.servers import (
    FinishServerRequest,
    KeepaliveServerRequest,
    KeepaliveServerResponse,
    ListServersResponse,
    RestartServerRequest,
    ServerActionResponse,
    ServerKind,
    ServerReuseStrategy,
    ServerStatusResponse,
    ServerSummary,
    StartServerRequest,
    StartServerResponse,
    StopServerRequest,
)
from idegym.backend.utils.kubernetes_client import (
    clean_up_server,
    deploy_server,
    pod_phase_and_readiness,
    restart_pods,
    wait_for_pods_ready,
)
from idegym.orchestrator.database.claims import LeaseLostError
from idegym.orchestrator.database.helpers import (
    check_resources_and_save_server_in_db,
    create_async_operation,
    create_async_operation_once,
    extend_server_keepalive,
    find_matching_finished_server_in_db,
    get_owned_server,
    list_client_servers,
    settle_server_deletion,
    update_operation_status,
    update_operation_with_error,
    update_server_owner,
    update_server_status,
    validate_client,
    validate_server,
)
from idegym.orchestrator.database.models import AsyncOperation, IdeGYMServer, current_time_millis
from idegym.orchestrator.operation_queue import resumes, retry_later, submit_operation
from idegym.orchestrator.router.forwarding import build_server_host
from idegym.orchestrator.util.decorators import handle_async_task_exceptions, handle_server_exceptions
from idegym.orchestrator.util.errors import format_error
from idegym.orchestrator.util.resources import extract_resources_request
from idegym.utils.decorators import executes_operation_in_background
from idegym.utils.logging import get_logger

router = APIRouter()
logger = get_logger(__name__)


def build_otel_tracing_env(otel_config: OTELConfig) -> list[dict]:
    """Env vars that forward the orchestrator's tracing config to a spawned env-server pod.

    Returns an empty list when no endpoint is configured. Forwarding an empty
    ``IDEGYM_OTEL_TRACING_ENDPOINT`` makes the env-server's pydantic ``HttpUrl`` config reject
    the value and crash-loop the pod (exit 137); see ``TracingConfig`` in ``api/config.py``.
    """
    if not otel_config.tracing.enabled:
        return []
    return [
        {
            "name": "IDEGYM_OTEL_TRACING_ENDPOINT",
            "value": str(otel_config.tracing.endpoint),
        },
        {
            "name": "IDEGYM_OTEL_TRACING_AUTH_USERNAME",
            "valueFrom": {
                "secretKeyRef": {
                    "name": "tracing",
                    "key": "username",
                    "optional": True,
                }
            },
        },
        {
            "name": "IDEGYM_OTEL_TRACING_AUTH_PASSWORD",
            "valueFrom": {
                "secretKeyRef": {
                    "name": "tracing",
                    "key": "password",
                    "optional": True,
                }
            },
        },
        {
            "name": "IDEGYM_OTEL_TRACING_TIMEOUT",
            "value": str(otel_config.tracing.timeout),
        },
    ]


@executes_operation_in_background
@router.post("/api/idegym-servers", status_code=status.HTTP_202_ACCEPTED)
@handle_server_exceptions(server_operation_description="starting IdeGYM server")
async def start_server(request: StartServerRequest, low_level_request: Request):
    return await start_server_with_config(
        request=request,
        config=low_level_request.app.state.config,
    )


async def start_server_with_config(
    request: StartServerRequest,
    config: Config,
) -> StartServerResponse:
    logger.info(f"Received start request for {request.image_tag} for client ID {request.client_id}")
    deadline_ms = request.server_start_wait_timeout_in_seconds * 1000
    if request.idempotency_key is None:
        async_operation_id = await create_async_operation(
            async_operation_type=AsyncOperationType.START_SERVER,
            client_id=request.client_id,
            request=request,
            deadline_ms=deadline_ms,
        )
    else:
        async_operation_id, created = await create_async_operation_once(
            async_operation_type=AsyncOperationType.START_SERVER,
            client_id=request.client_id,
            request=request,
            idempotency_key=request.idempotency_key,
            deadline_ms=deadline_ms,
        )
        if not created:
            logger.info(
                f"Start request for client ID {request.client_id} repeats idempotency key "
                f"{request.idempotency_key!r}; returning operation {async_operation_id}"
            )
            return StartServerResponse(
                namespace=request.namespace,
                client_id=request.client_id,
                operation_id=async_operation_id,
            )
    submit_operation(
        async_operation_id,
        AsyncOperationType.START_SERVER,
        _task_start_server(
            config=config,
            request=request,
            async_operation_id=async_operation_id,
        ),
    )
    return StartServerResponse(
        namespace=request.namespace,
        client_id=request.client_id,
        operation_id=async_operation_id,
    )


@executes_operation_in_background
@router.delete("/api/idegym-servers", status_code=status.HTTP_202_ACCEPTED)
@handle_server_exceptions(server_operation_description="stopping IdeGYM server")
async def stop_server(request: StopServerRequest):
    return await stop_server_request(request)


async def stop_server_request(request: StopServerRequest) -> ServerActionResponse:
    logger.info(f"Received stop request for server ID {request.server_id} for client ID {request.client_id}")
    server = await validate_server(client_id=request.client_id, server_id=request.server_id)
    async_operation_id = await create_async_operation(
        async_operation_type=AsyncOperationType.STOP_SERVER,
        client_id=request.client_id,
        server_id=request.server_id,
        request=request,
    )
    submit_operation(
        async_operation_id,
        AsyncOperationType.STOP_SERVER,
        _task_stop_server(
            server_id=server.id,
            server_generated_name=server.generated_name,
            namespace=server.namespace,
            async_operation_id=async_operation_id,
        ),
    )
    return ServerActionResponse(
        server_name=server.generated_name,
        message=f"Stop initiated for {server.generated_name}",
        operation_id=async_operation_id,
    )


@router.post("/api/idegym-servers/finish")
@handle_server_exceptions("finishing IdeGYM server")
async def finish_server(request: FinishServerRequest):
    logger.info(f"Received finish request for server ID {request.client_id} for client ID {request.client_id}")
    server = await validate_server(client_id=request.client_id, server_id=request.server_id)
    await update_server_status(
        server_id=server.id,
        availability_status=AvailabilityStatus.FINISHED,
    )
    return ServerActionResponse(
        server_name=server.generated_name,
        message=f"Finished IdeGYM server {server.generated_name} (available for reuse)",
    )


@router.get("/api/idegym-servers/{server_id}/capabilities")
@handle_server_exceptions("fetching server capabilities")
async def get_server_capabilities(server_id: int, client_id: UUID, low_level_request: Request):
    server = await validate_server(client_id=client_id, server_id=server_id)
    host = build_server_host(server.generated_name, server.namespace)
    target_url = f"http://{host}:{server.service_port}/api/capabilities"
    response = await low_level_request.app.state.http_client.get(target_url)
    if response.status_code >= 400:
        raise HTTPException(status_code=response.status_code, detail=response.text)
    return CapabilitiesResponse.model_validate_json(response.text)


@router.get("/api/idegym-servers")
@handle_server_exceptions("listing IdeGYM servers")
async def list_servers(client_id: UUID, include_terminal: bool = False) -> ListServersResponse:
    """List the servers a client owns, so a leaked pod can be found without kubectl.

    Terminal servers are excluded unless asked for, since the common question is "what is still
    mine and running".
    """
    servers = await list_client_servers(client_id=client_id, include_terminal=include_terminal)
    return ListServersResponse(
        client_id=client_id,
        servers=[ServerSummary(**_server_summary_fields(server)) for server in servers],
    )


def _server_summary_fields(server) -> dict[str, Any]:
    """Map a server record onto the ``ServerSummary`` fields, which the status response extends."""
    return {
        "server_id": server.id,
        "server_name": server.server_name,
        "generated_name": server.generated_name,
        "namespace": server.namespace,
        "availability": server.availability,
        "usable": AvailabilityStatus(server.availability).is_usable,
        "image_tag": server.image_tag,
        "created_at": server.created_at,
        "last_activity_at": server.last_heartbeat_time,
        "keepalive_until": server.keepalive_until,
        "details": server.details,
    }


@router.post("/api/idegym-servers/keepalive")
@handle_server_exceptions("keeping an IdeGYM server alive")
async def keepalive_server(request: KeepaliveServerRequest) -> KeepaliveServerResponse:
    """Hold a server against the watcher's inactivity reaper for the requested window.

    The reaper works off the last time a request finished, which is a poor proxy for "somebody
    is using this": a sandbox can be legitimately idle while an agent thinks or a build runs.
    Only the holder knows, so this is how it says so.
    """
    until = current_time_millis() + int(request.minutes * 60_000)
    server = await extend_server_keepalive(client_id=request.client_id, server_id=request.server_id, until=until)
    # A terminal server comes back untouched: the hold was refused. Key on availability, not on
    # `keepalive_until`, which a server that died while held still carries. A keepalive loop
    # overtaken by the reaper gets a 410, not a 500.
    if AvailabilityStatus(server.availability).is_terminal:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail=f"IdeGYM server with ID {server.id} is {server.availability} and cannot be held alive",
        )
    logger.info(
        "Extended server keepalive",
        server_id=server.id,
        keepalive_until=server.keepalive_until,
        minutes=request.minutes,
    )
    return KeepaliveServerResponse(
        server_id=server.id,
        keepalive_until=server.keepalive_until,
        minutes=max(server.keepalive_until - current_time_millis(), 0) / 60_000,
    )


@router.get("/api/idegym-servers/{server_id}/status")
@handle_server_exceptions("fetching server status")
async def get_server_status(server_id: int, client_id: UUID) -> ServerStatusResponse:
    """Report whether a server is usable, without touching it.

    It does not update the server's activity timestamp, so polling cannot keep a server from being
    reaped. The database record is the answer and the pod view is best effort: Kubernetes is not
    asked about a terminal server, and a Kubernetes failure leaves the pod fields null rather than
    hiding the recorded status behind a 500.
    """
    server = await get_owned_server(client_id=client_id, server_id=server_id)
    pod_phase, pod_ready = None, None
    if not AvailabilityStatus(server.availability).is_terminal:
        try:
            pod_phase, pod_ready = await pod_phase_and_readiness(f"app={server.generated_name}", server.namespace)
        except Exception as error:  # noqa: BLE001  # the pod view is optional; the DB record still answers
            logger.warning(
                "Could not read the server pod for its status",
                server=server.generated_name,
                server_id=server.id,
                namespace=server.namespace,
                error=str(error),
            )
    now = current_time_millis()
    return ServerStatusResponse(
        **_server_summary_fields(server),
        idle_seconds=max(now - server.last_heartbeat_time, 0) / 1000,
        pod_phase=pod_phase,
        pod_ready=pod_ready,
    )


@executes_operation_in_background
@router.post("/api/idegym-servers/restart", status_code=status.HTTP_202_ACCEPTED)
@handle_server_exceptions("restarting IdeGYM server")
async def restart_server(request: RestartServerRequest, low_level_request: Request):
    return await restart_server_with_config(
        request=request,
        config=low_level_request.app.state.config,
    )


async def restart_server_with_config(
    request: RestartServerRequest,
    config: Config,
) -> ServerActionResponse:
    server = await validate_server(client_id=request.client_id, server_id=request.server_id)
    async_operation_id = await create_async_operation(
        async_operation_type=AsyncOperationType.RESTART_SERVER,
        client_id=request.client_id,
        server_id=request.server_id,
        request=request,
        deadline_ms=request.server_start_wait_timeout_in_seconds * 1000,
    )
    submit_operation(
        async_operation_id,
        AsyncOperationType.RESTART_SERVER,
        _task_restart_server(
            server_id=server.id,
            server_generated_name=server.generated_name,
            namespace=server.namespace,
            server_start_wait_timeout_in_seconds=request.server_start_wait_timeout_in_seconds,
            async_operation_id=async_operation_id,
            scheduling=config.orchestrator.scheduling,
        ),
    )
    return ServerActionResponse(
        server_name=server.generated_name,
        message=f"Restart initiated for {server.generated_name}",
        operation_id=async_operation_id,
    )


async def _task_start_server(
    config: Config,
    request: StartServerRequest,
    async_operation_id: int,
    resume_server: Optional[IdeGYMServer] = None,
    resume_reused: bool = False,
):
    """Start a server for ``request``, or finish the start an earlier attempt linked ``resume_server`` to.

    ``resume_reused`` says whether that server was taken from the reuse pool, so the reuse step is
    repeated, or reserved and created by the earlier attempt, so the reservation is skipped and the
    server is deployed again.
    """
    client_name = None
    server_id = None
    server_generated_name = None
    server_server_name = None
    server_image_tag = None

    try:
        cpu_request, ram_request = extract_resources_request(config, request)

        existing_server = None
        client_name_from_request = None
        used_reset_reuse = False

        if resume_server is not None and resume_reused:
            existing_server = resume_server
        elif resume_server is None and request.reuse_strategy in (
            ServerReuseStrategy.RESTART,
            ServerReuseStrategy.RESET,
        ):
            enable_fifo = config.orchestrator.enable_fifo_server_reuse
            existing_server, client_name_from_request = await find_matching_finished_server_in_db(
                request=request, enable_fifo_check=enable_fifo
            )
        if request.reuse_strategy == ServerReuseStrategy.RESET and request.server_kind != ServerKind.OPENENV:
            used_reset_reuse = existing_server is not None

        # Delay marking IN_PROGRESS until after FIFO check so earlier SCHEDULED operations remain visible.
        await update_operation_status(
            async_operation_id=async_operation_id,
            async_operation_status=AsyncOperationStatus.IN_PROGRESS,
            orchestrator_pod=env.get("__POD_NAME"),
        )

        client_name = client_name_from_request

        if existing_server:
            # Linked before the restart: the pool already lost the server when it was matched, so an
            # attempt interrupted after this point must find it again rather than match another one.
            if resume_server is None:
                await update_server_owner(
                    server_id=existing_server.id, client_id=request.client_id, async_operation_id=async_operation_id
                )

            server_id = existing_server.id
            server_generated_name = existing_server.generated_name
            server_server_name = existing_server.server_name
            server_image_tag = existing_server.image_tag

            if request.reuse_strategy == ServerReuseStrategy.RESTART:
                await restart_pods(
                    name=existing_server.generated_name,
                    namespace=request.namespace,
                    wait_timeout=request.server_start_wait_timeout_in_seconds,
                    scheduling=config.orchestrator.scheduling,
                )

            # RESTART transitions to ALIVE below; RESET leaves the server in FINISHED for the client to reset.
        else:
            if resume_server is not None:
                # The quota and the row were reserved by the attempt that linked them to this operation.
                server = resume_server
            else:
                if client_name is None:
                    client = await validate_client(request.client_id)
                    client_name = client.name

                server = await check_resources_and_save_server_in_db(
                    client_id=request.client_id,
                    client_name=client_name,
                    server_name=request.server_name,
                    namespace=request.namespace,
                    cpu_request=cpu_request,
                    ram_request=ram_request,
                    image_tag=request.image_tag,
                    container_runtime=request.runtime_class_name,
                    server_kind=request.server_kind,
                    service_port=request.service_port,
                    run_as_root=request.run_as_root,
                    snapshot_id=request.snapshot.id if request.snapshot else None,
                    max_restarts=request.max_restarts,
                    async_operation_id=async_operation_id,
                )

            server_id = server.id
            server_generated_name = server.generated_name
            server_server_name = server.server_name
            server_image_tag = server.image_tag

            node_pool: NodePoolConfig = config.orchestrator.node_pool
            pod_snapshot: PodSnapshotConfig = config.orchestrator.pod_snapshot
            otel_config: OTELConfig = config.otel
            environment_variables = [
                {
                    "name": "__POD_UID",
                    "valueFrom": {
                        "fieldRef": {
                            "fieldPath": "metadata.uid",
                        },
                    },
                },
                {
                    "name": "__POD_NAME",
                    "valueFrom": {
                        "fieldRef": {
                            "fieldPath": "metadata.name",
                        },
                    },
                },
                {
                    "name": "__NAMESPACE",
                    "valueFrom": {
                        "fieldRef": {
                            "fieldPath": "metadata.namespace",
                        },
                    },
                },
                {
                    "name": "__NODE_NAME",
                    "valueFrom": {
                        "fieldRef": {
                            "fieldPath": "spec.nodeName",
                        },
                    },
                },
                {
                    "name": "IDEGYM_OTEL_ATTRIBUTES",
                    "value": "{ "
                    'k8s.pod.uid: "$(__POD_UID)", '
                    'k8s.pod.name: "$(__POD_NAME)", '
                    'k8s.namespace.name: "$(__NAMESPACE)", '
                    'k8s.node.name: "$(__NODE_NAME)" '
                    "}",
                },
            ]
            environment_variables.extend(build_otel_tracing_env(otel_config))

            # A caller-supplied ServiceAccount takes precedence over the snapshot one here.
            service_account_name = request.service_account_name or (
                pod_snapshot.service_account_name if pod_snapshot.enabled else None
            )

            resources = (
                request.resources.model_dump(
                    by_alias=True,
                    exclude_none=True,
                )
                if request.resources
                else None
            )

            await deploy_server(
                image_tag=request.image_tag,
                server_name=server_generated_name,
                namespace=request.namespace,
                service_port=request.service_port,
                container_port=request.container_port,
                service_account_name=service_account_name,
                runtime_class_name=request.runtime_class_name,
                run_as_root=request.run_as_root,
                node_selector=request.node_selector,
                node_pool_taint_key=node_pool.taint_key if node_pool.enabled else None,
                node_pool_preference_weight=node_pool.preference_weight,
                resources=resources,
                environment_variables=environment_variables,
                volumes=[volume.model_dump(by_alias=True, exclude_none=True) for volume in request.volumes],
                volume_mounts=[mount.model_dump(by_alias=True, exclude_none=True) for mount in request.volume_mounts],
                env_from=[source.model_dump(by_alias=True, exclude_none=True) for source in request.env_from],
                pod_overrides=request.pod_overrides.model_dump(by_alias=True, exclude_none=True),
                server_kind=request.server_kind,
                snapshot_id=request.snapshot.id if request.snapshot else None,
                snapshot_tag=request.snapshot.tag if request.snapshot else None,
                extra_labels=request.labels,
                extra_annotations=request.annotations,
            )

            await wait_for_pods_ready(
                label_selector=f"app={server_generated_name}",
                namespace=request.namespace,
                wait_timeout=request.server_start_wait_timeout_in_seconds,
                scheduling=config.orchestrator.scheduling,
            )

        if not used_reset_reuse:
            await update_server_status(server_id=server_id, availability_status=AvailabilityStatus.ALIVE)

        await update_operation_status(
            async_operation_id=async_operation_id,
            async_operation_status=AsyncOperationStatus.SUCCEEDED,
            result=StartServerResponse(
                namespace=request.namespace,
                client_id=request.client_id,
                server_id=server_id,
                server_name=server_server_name,
                image_tag=server_image_tag,
                reused=existing_server is not None,
                need_to_reset=used_reset_reuse,
            ),
        )

        logger.info(
            "Started IdeGYM server",
            server=server_generated_name,
            server_id=server_id,
            reused=existing_server is not None,
        )

    except CancelledError:
        logger.warning(
            f"Server creation task cancelled for client ID {request.client_id}, operation ID {async_operation_id}"
        )
        await update_operation_with_error(
            async_operation_id=async_operation_id,
            async_operation_status=AsyncOperationStatus.CANCELLED,
            status_code=499,  # non-standard: client closed the connection
            body=f"Server creation with operation ID {async_operation_id} was cancelled",
        )

    except HTTPException as he:
        logger.warning(
            f"HTTP error in background server creation task for client ID {request.client_id}: {he.status_code} {he.detail}"
        )
        await update_operation_with_error(
            async_operation_id=async_operation_id, status_code=he.status_code, body=he.detail
        )

    except LeaseLostError as error:
        # The Kubernetes objects and the server row now belong to the process that holds the operation.
        logger.warning(
            "Stopped a server start another process took over", operation_id=async_operation_id, error=str(error)
        )

    except Exception as e:
        # Before any cleanup: the retry deploys onto the server row and the objects this attempt made.
        if await retry_later(e):
            return

        message = f"Error creating IdeGYM server for client ID {request.client_id} with tag {request.image_tag}"
        logger.exception(message)

        # The first fenced write: a superseded attempt raises LeaseLostError here, before it can delete
        # the objects the new holder adopted.
        await update_operation_with_error(
            async_operation_id=async_operation_id,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            body=format_error(message=message, exception=e),
        )

        deleted = await clean_kubernetes(request.namespace, server_generated_name)

        # TODO: this update_server_status call may itself raise; investigate
        if server_id:
            await update_server_status(
                server_id=server_id,
                # A failed delete may leave the Deployment running, so keep the quota held.
                availability_status=AvailabilityStatus.FAILED_TO_START
                if deleted
                else AvailabilityStatus.DELETION_FAILED,
            )


async def clean_kubernetes(namespace: str, server_generated_name: Optional[str]) -> bool:
    try:
        await clean_up_server(name=server_generated_name, namespace=namespace)
        logger.info(
            f"Deleted k8s resources for IdeGYM server {server_generated_name} in namespace {namespace} after startup failure"
        )
        return True
    except Exception as k8s_e:  # noqa: BLE001  # best-effort k8s cleanup after startup failure
        logger.warning(
            f"Failed to delete k8s resources for {server_generated_name} during cleanup after startup failure: {k8s_e}"
        )
        return False


@handle_async_task_exceptions(
    operation_description="stopping IdeGYM server in coroutine",
    error_availability_status=AvailabilityStatus.DELETION_FAILED,
)
async def _task_stop_server(
    server_id: int,
    server_generated_name: str,
    namespace: str,
    async_operation_id: int,
):
    try:
        await update_operation_status(
            async_operation_id=async_operation_id,
            async_operation_status=AsyncOperationStatus.IN_PROGRESS,
            orchestrator_pod=env.get("__POD_NAME"),
        )
    except LeaseLostError:
        raise
    except Exception:
        logger.warning(
            f"Could not mark operation {async_operation_id} IN_PROGRESS; deleting {server_generated_name} anyway",
            exc_info=True,
        )
    # DELETION_FAILED takes the row out of the reuse pool before the delete starts and keeps its quota, so
    # a concurrent finish and reuse cannot claim a server that is being deleted. STOPPED is written only
    # after the delete succeeds, and only from DELETION_FAILED, so it can never overwrite a claimed row;
    # a failed delete leaves the row DELETION_FAILED for the watcher to settle.
    await update_server_status(
        server_id=server_id,
        availability_status=AvailabilityStatus.DELETION_FAILED,
    )
    await clean_up_server(
        name=server_generated_name,
        namespace=namespace,
    )
    await settle_server_deletion(server_id=server_id)
    await update_operation_status(
        async_operation_id=async_operation_id,
        async_operation_status=AsyncOperationStatus.SUCCEEDED,
        result=ServerActionResponse(
            server_name=server_generated_name,
            message=f"Successfully stopped IdeGYM server {server_generated_name}",
        ),
    )


@handle_async_task_exceptions(
    operation_description="restarting IdeGYM server in coroutine",
    error_availability_status=AvailabilityStatus.RESTART_FAILED,
)
async def _task_restart_server(
    server_id: int,
    server_generated_name: str,
    namespace: str,
    server_start_wait_timeout_in_seconds: int,
    async_operation_id: int,
    scheduling: SchedulingConfig,
):
    await update_operation_status(
        async_operation_id=async_operation_id,
        async_operation_status=AsyncOperationStatus.IN_PROGRESS,
        orchestrator_pod=env.get("__POD_NAME"),
    )
    await restart_pods(
        name=server_generated_name,
        namespace=namespace,
        wait_timeout=server_start_wait_timeout_in_seconds,
        scheduling=scheduling,
    )
    await update_server_status(
        server_id=server_id,
        availability_status=AvailabilityStatus.ALIVE,
    )
    await update_operation_status(
        async_operation_id=async_operation_id,
        async_operation_status=AsyncOperationStatus.SUCCEEDED,
        result=ServerActionResponse(
            server_name=server_generated_name,
            message=f"Successfully restarted IdeGYM server {server_generated_name}",
        ),
    )


async def _abandon_start_server(operation: AsyncOperation) -> None:
    """Undo a start that is failed instead of resumed, as the start's own failure handling does."""
    if operation.server_id is None:
        return
    server = await get_owned_server(client_id=operation.client_id, server_id=operation.server_id)
    if AvailabilityStatus(server.availability).is_terminal:
        return
    deleted = await clean_kubernetes(server.namespace, server.generated_name)
    await update_server_status(
        server_id=server.id,
        availability_status=AvailabilityStatus.FAILED_TO_START if deleted else AvailabilityStatus.DELETION_FAILED,
    )


@resumes(AsyncOperationType.START_SERVER, on_abandon=_abandon_start_server)
async def _resume_start_server(operation: AsyncOperation, config: Config) -> None:
    request = StartServerRequest.model_validate_json(operation.request)
    request = request.model_copy(
        update={"server_start_wait_timeout_in_seconds": _wait_within_deadline(request, operation)}
    )
    if operation.server_id is None:
        # Nothing was reserved, or the reservation rolled back with its link: start from the top.
        await _task_start_server(config=config, request=request, async_operation_id=operation.id)
        return

    server = await get_owned_server(client_id=operation.client_id, server_id=operation.server_id)
    if AvailabilityStatus(server.availability).is_terminal:
        detail = f"IdeGYM server {server.generated_name} that operation {operation.id} started is {server.availability}"
        await update_operation_with_error(
            async_operation_id=operation.id,
            status_code=status.HTTP_410_GONE,
            body=f"{detail}: {server.details}" if server.details else detail,
        )
        return

    await _task_start_server(
        config=config,
        request=request,
        async_operation_id=operation.id,
        resume_server=server,
        # A reused server was in the pool before the operation was scheduled; a reserved one was created after.
        resume_reused=server.created_at < operation.scheduled_at,
    )


async def _abandon_stop_server(operation: AsyncOperation) -> None:
    await update_server_status(server_id=operation.server_id, availability_status=AvailabilityStatus.DELETION_FAILED)


@resumes(AsyncOperationType.STOP_SERVER, on_abandon=_abandon_stop_server)
async def _resume_stop_server(operation: AsyncOperation, config: Config) -> None:
    server = await get_owned_server(client_id=operation.client_id, server_id=operation.server_id)
    await _task_stop_server(
        server_id=server.id,
        server_generated_name=server.generated_name,
        namespace=server.namespace,
        async_operation_id=operation.id,
    )


async def _abandon_restart_server(operation: AsyncOperation) -> None:
    await update_server_status(server_id=operation.server_id, availability_status=AvailabilityStatus.RESTART_FAILED)


@resumes(AsyncOperationType.RESTART_SERVER, on_abandon=_abandon_restart_server)
async def _resume_restart_server(operation: AsyncOperation, config: Config) -> None:
    request = RestartServerRequest.model_validate_json(operation.request)
    server = await get_owned_server(client_id=operation.client_id, server_id=operation.server_id)
    await _task_restart_server(
        server_id=server.id,
        server_generated_name=server.generated_name,
        namespace=server.namespace,
        server_start_wait_timeout_in_seconds=_wait_within_deadline(request, operation),
        async_operation_id=operation.id,
        scheduling=config.orchestrator.scheduling,
    )


def _wait_within_deadline(request: StartServerRequest | RestartServerRequest, operation: AsyncOperation) -> int:
    """The request's readiness wait, cut to what is left of the operation's deadline."""
    if operation.deadline_at is None:
        return request.server_start_wait_timeout_in_seconds
    remaining = max((operation.deadline_at - current_time_millis()) // 1000, 1)
    return min(request.server_start_wait_timeout_in_seconds, remaining)
