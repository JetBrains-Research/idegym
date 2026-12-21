import tempfile
from os import environ as env
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, status
from idegym.api.config import Config
from idegym.api.exceptions import UnsupportedBuildSpecError
from idegym.api.orchestrator.build import BuildFromYamlRequest, BuildFromYamlResponse
from idegym.api.orchestrator.jobs import JobStatusResponse
from idegym.backend.utils.image_builder import build_image_builder
from idegym.orchestrator.database.helpers import find_kaniko_job_status
from idegym.orchestrator.image_build_service import ImageBuildService
from idegym.orchestrator.util.decorators import handle_general_exceptions
from idegym.utils.logging import get_logger

router = APIRouter()
logger = get_logger(__name__)


@router.post("/api/build-push-images")
@handle_general_exceptions(error_message="Failed to start image building jobs from YAML")
async def build_and_push(request: BuildFromYamlRequest, low_level_request: Request):
    """Build Docker images from a YAML file using the configured build backend."""
    return await build_and_push_with_config(request=request, config=low_level_request.app.state.config)


async def build_and_push_with_config(request: BuildFromYamlRequest, config: Config) -> BuildFromYamlResponse:
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as yaml_file:
        yaml_file.write(request.yaml_content)
        yaml_path = yaml_file.name

    try:
        insecure_registry = env.get("KANIKO_INSECURE_REGISTRY", "false").lower() == "true"
        node_pool = config.orchestrator.node_pool
        builder = build_image_builder(
            config.orchestrator.build,
            insecure_registry=insecure_registry,
            node_pool_taint_key=node_pool.taint_key if node_pool.enabled else None,
            node_pool_preference_weight=node_pool.preference_weight,
        )
        build_service = ImageBuildService(
            builder=builder,
            namespace=request.namespace,
            allowed_registry_prefixes=config.orchestrator.build.allowed_registry_prefixes,
        )
        try:
            job_names = await build_service.build_and_push_images(path=Path(yaml_path))
        except UnsupportedBuildSpecError as e:
            # The caller's to fix, and the message says how. Raised before anything was submitted.
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e

        logger.info(f"Successfully started: {job_names}")
        return BuildFromYamlResponse(job_names=job_names)
    finally:
        Path(yaml_path).unlink(missing_ok=True)


@router.get("/api/jobs/status/{job_name}")
@handle_general_exceptions(error_message="Failed to get kaniko job status")
async def get_job_status_by_name(job_name: str):
    """Get job status and tag by job name."""
    job_status = await find_kaniko_job_status(job_name=job_name)
    if not job_status:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Kaniko job with name {job_name} not found")
    return JobStatusResponse.model_validate(job_status, from_attributes=True)
