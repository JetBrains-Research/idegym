import hashlib
import json
from typing import Optional
from uuid import UUID

from fastapi import HTTPException
from idegym.api.config import Config
from idegym.api.orchestrator.clients import AvailabilityStatus
from idegym.api.orchestrator.servers import StartServerRequest
from idegym.api.status import Status
from idegym.backend.utils.kubernetes_client import clean_up_server, deploy_server, wait_for_pods_ready
from idegym.orchestrator.database.helpers import (
    check_resources_and_save_server_in_db,
    create_snapshot,
    update_prepare_request_failed,
    update_prepare_request_succeeded,
    update_server_status,
    update_snapshot_job_status,
    validate_client,
)
from idegym.orchestrator.pod_snapshot import PodSnapshotService, SnapshotFailedError, SnapshotTimeoutError
from idegym.orchestrator.util.resources import extract_resources_request
from idegym.utils.logging import get_logger
from idegym.utils.serializer import serialize_as_json_string

logger = get_logger(__name__)

_HASH_FIELDS = ("namespace", "image_tag", "server_name", "runtime_class_name", "run_as_root", "server_kind")


def compute_snapshot_request_hash(**fields) -> str:
    """Compute a stable SHA-256 hash from the fields that identify a unique server snapshot configuration."""
    key = {k: str(v) if v is not None else None for k, v in fields.items()}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def compute_hash_for_start_request(request: StartServerRequest) -> str:
    return compute_snapshot_request_hash(**{f: getattr(request, f) for f in _HASH_FIELDS})


async def run_snapshot_pipeline_job(
    job_id: str,
    request: StartServerRequest,
    config: Config,
    prepare_request_id: Optional[UUID] = None,
) -> None:
    """
    Full pipeline: start server → trigger snapshot → stop server → record result.

    Updates the snapshot_jobs record throughout. On failure, sets status=FAILURE with details.
    """
    server_id = None
    server_generated_name = None

    try:
        cpu_request, ram_request = extract_resources_request(config, request)
        client = await validate_client(request.client_id)

        server = await check_resources_and_save_server_in_db(
            client_id=request.client_id,
            client_name=client.name,
            server_name=request.server_name,
            namespace=request.namespace,
            cpu_request=cpu_request,
            ram_request=ram_request,
            image_tag=request.image_tag,
            container_runtime=request.runtime_class_name,
            server_kind=request.server_kind,
            service_port=request.service_port,
            run_as_root=request.run_as_root,
        )

        server_id = server.id
        server_generated_name = server.generated_name

        node_pool = config.orchestrator.node_pool
        pod_snapshot = config.orchestrator.pod_snapshot

        if not pod_snapshot.enabled:
            raise RuntimeError("Pod snapshots are not enabled in the current configuration")

        resources = request.resources.model_dump(by_alias=True, exclude_none=True) if request.resources else None

        # Snapshot preparation always runs under the snapshot ServiceAccount (which carries the
        # snapshot permissions); a caller-supplied service_account_name is intentionally ignored here.
        await deploy_server(
            image_tag=request.image_tag,
            server_name=server_generated_name,
            namespace=request.namespace,
            service_port=request.service_port,
            container_port=request.container_port,
            service_account_name=pod_snapshot.service_account_name if pod_snapshot.enabled else None,
            runtime_class_name=request.runtime_class_name,
            run_as_root=request.run_as_root,
            node_selector=request.node_selector,
            node_pool_taint_key=node_pool.taint_key if node_pool.enabled else None,
            node_pool_preference_weight=node_pool.preference_weight,
            resources=resources,
            environment_variables=(),
            volumes=[volume.model_dump(by_alias=True, exclude_none=True) for volume in request.volumes],
            volume_mounts=[mount.model_dump(by_alias=True, exclude_none=True) for mount in request.volume_mounts],
            env_from=[source.model_dump(by_alias=True, exclude_none=True) for source in request.env_from],
            pod_overrides=request.pod_overrides.model_dump(by_alias=True, exclude_none=True),
            server_kind=request.server_kind,
            # Who asked, not what is in the environment: on the prep pod, but kept out of _HASH_FIELDS.
            extra_labels=request.labels,
            extra_annotations=request.annotations,
        )

        await wait_for_pods_ready(
            label_selector=f"app={server_generated_name}",
            namespace=request.namespace,
            wait_timeout=request.server_start_wait_timeout_in_seconds,
            scheduling=config.orchestrator.scheduling,
        )

        await update_server_status(server_id=server_id, availability_status=AvailabilityStatus.ALIVE)

        snapshot_service = PodSnapshotService(config=pod_snapshot, namespace=request.namespace)
        pod_snapshot_name = await snapshot_service.snapshot_server(server_name=server_generated_name)

        await _cleanup_server(
            server_id=server_id, server_generated_name=server_generated_name, namespace=request.namespace
        )

        request_hash = compute_hash_for_start_request(request)
        snapshot = await create_snapshot(
            snapshot_name=server.snapshot_name,
            request_hash=request_hash,
            namespace=request.namespace,
            image_tag=str(request.image_tag),
            server_name=str(request.server_name),
            runtime_class_name=request.runtime_class_name,
            run_as_root=request.run_as_root,
            server_kind=str(request.server_kind),
            pod_snapshot_name=pod_snapshot_name,
        )

        await update_snapshot_job_status(
            job_id=job_id,
            status=Status.SUCCESS,
            snapshot_id=snapshot.id,
        )

        if prepare_request_id:
            await update_prepare_request_succeeded(request_id=prepare_request_id)

        logger.info(
            f"Snapshot pipeline job {job_id} completed for server {server_id} (snapshot_name={server.snapshot_name})"
        )

    except (SnapshotFailedError, SnapshotTimeoutError) as e:
        detail = str(e)
        logger.exception(f"Snapshot pipeline job {job_id} failed: {detail}")

        if server_id and server_generated_name:
            await _cleanup_server(
                server_id=server_id,
                server_generated_name=server_generated_name,
                namespace=request.namespace,
                failed=True,
            )

        await update_snapshot_job_status(
            job_id=job_id,
            status=Status.FAILURE,
            details=detail,
        )

        if prepare_request_id:
            await update_prepare_request_failed(request_id=prepare_request_id)
    except Exception as e:
        if isinstance(e, HTTPException):
            http_detail = e.detail
            if isinstance(http_detail, str):
                detail = http_detail
            else:
                try:
                    detail = json.dumps(http_detail, default=str)
                except (TypeError, ValueError):
                    detail = str(http_detail)
        else:
            detail = str(e)
        logger.exception(f"Snapshot pipeline job {job_id} failed")

        if server_id and server_generated_name:
            await _cleanup_server(
                server_id=server_id,
                server_generated_name=server_generated_name,
                namespace=request.namespace,
                failed=True,
            )

        await update_snapshot_job_status(
            job_id=job_id,
            status=Status.FAILURE,
            details=detail,
        )

        if prepare_request_id:
            await update_prepare_request_failed(request_id=prepare_request_id)


async def _cleanup_server(server_id: int, server_generated_name: str, namespace: str, failed: bool = False) -> None:
    availability = AvailabilityStatus.FAILED_TO_START if failed else AvailabilityStatus.STOPPED
    try:
        await clean_up_server(name=server_generated_name, namespace=namespace)
    except Exception:
        logger.exception(f"Failed to clean up server {server_generated_name} after snapshot pipeline job")
        # The Deployment may still be running, so keep the quota held until the watcher settles it.
        availability = AvailabilityStatus.DELETION_FAILED
    try:
        await update_server_status(server_id=server_id, availability_status=availability)
    except Exception:
        logger.exception(f"Failed to update status for server {server_generated_name} after snapshot pipeline job")


def serialize_start_request(request: StartServerRequest) -> str:
    return serialize_as_json_string(request)
