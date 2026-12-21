"""Where a build credential can end up on the Kaniko path, from the request to the Job manifest.

Kaniko has no secret mount. Caller ``secrets`` are therefore refused before anything is created,
and the two credentials it still accepts — the project download token and plugin
``secret_build_args`` — reach the Job as one ``--build-arg`` each and nowhere else: not the container
env, not the Dockerfile ConfigMap, not the persisted job record, not a log line, not an error.

The credentials are generated, not literals: a console traceback quotes the source lines around each
frame, so a literal would show up in output that never rendered the value itself.
"""

from json import dumps
from secrets import token_hex
from types import SimpleNamespace

import pytest
import structlog
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from idegym.api.config import BuildConfig
from idegym.api.exceptions import UnsupportedBuildSpecError
from idegym.api.orchestrator.build import BuildFromYamlRequest
from idegym.backend.utils.image_builder import kaniko
from idegym.backend.utils.image_builder.kaniko import KanikoImageBuilder
from idegym.image.builder import Image
from idegym.orchestrator.image_build_service import ImageBuildService
from idegym.orchestrator.main import handle_request_validation_error
from idegym.orchestrator.router.build_images import build_and_push, build_and_push_with_config
from idegym.orchestrator.util import decorators
from structlog.testing import capture_logs


@pytest.fixture(autouse=True)
def _uncached_loggers(mocker):
    """Rebind the module loggers the tests read, so ``capture_logs`` sees them.

    ``configure_logging`` sets ``cache_logger_on_first_use``; once another test has run it, these
    module loggers are bound for good and ``capture_logs`` captures nothing from them.
    """
    for module in (kaniko, decorators):
        mocker.patch.object(module, "logger", structlog.get_logger(module.__name__))


pytestmark = pytest.mark.unit

_SECRET_RESOURCE = "projects/p/secrets/gh-token/versions/latest"


def _project_yaml(token: str, *, name: str = "private") -> str:
    return (
        f"  - name: {name}\n"
        "    base: debian:bookworm-slim\n"
        "    plugins:\n"
        "      - type: project\n"
        "        source: git\n"
        "        url: https://github.com/org/private.git\n"
        "        ref: abc1234\n"
        "        auth:\n"
        "          type: Bearer\n"
        f"          token: {token}\n"
    )


def _secrets_yaml(*, name: str = "with-secrets") -> str:
    return f"  - name: {name}\n    base: debian:bookworm-slim\n    secrets:\n      gh_token: {_SECRET_RESOURCE}\n"


def _kube(mocker):
    """Mock the Kubernetes clients; returns the batch and core APIs so a test can read the bodies."""
    batch = mocker.MagicMock()
    core = mocker.MagicMock()
    policy = mocker.MagicMock()
    batch.create_namespaced_job = mocker.AsyncMock(
        return_value=SimpleNamespace(
            api_version="batch/v1", kind="Job", metadata=SimpleNamespace(name="kaniko-1", uid="uid-1")
        )
    )
    core.create_namespaced_config_map = mocker.AsyncMock(return_value=None)
    policy.create_namespaced_pod_disruption_budget = mocker.AsyncMock(return_value=None)
    mocker.patch(
        "idegym.backend.utils.kubernetes_client.create_clients",
        new=mocker.AsyncMock(return_value=(mocker.MagicMock(), batch, core, policy, mocker.MagicMock())),
    )
    return batch, core


def _manifest(body) -> str:
    """Every value in the object, as text to search."""
    return dumps(body.to_dict(), default=str)


def _spec_from_yaml(images_yaml: str):
    return Image.load_all(f"images:\n{images_yaml}")[0].to_spec()


async def _submit(spec):
    return await KanikoImageBuilder().submit_build("reg/img:v", spec, namespace="idegym", service_version="1.2.3")


# --- the credentials Kaniko accepts: one build arg each, nowhere else ------------------


async def test_the_project_token_reaches_the_job_once_as_a_build_arg(mocker):
    token = token_hex(16)
    batch, core = _kube(mocker)

    await _submit(_spec_from_yaml(_project_yaml(token)))

    job = batch.create_namespaced_job.await_args.kwargs["body"]
    container = job.spec.template.spec.containers[0]
    assert f"--build-arg=IDEGYM_AUTH_TOKEN={token}" in container.args
    assert _manifest(job).count(token) == 1, "the token must not be copied into the container env"
    assert all(token not in (variable.value or "") for variable in container.env)
    assert token not in _manifest(core.create_namespaced_config_map.await_args.kwargs["body"])


async def test_a_plugin_secret_reaches_the_job_once_as_a_build_arg(mocker, monkeypatch):
    value = token_hex(16)
    monkeypatch.setenv("PLUGIN_TOKEN", value)
    batch, core = _kube(mocker)

    spec = _spec_from_yaml("  - name: plain\n    base: debian:bookworm-slim\n")
    await _submit(spec.model_copy(update={"secret_build_args": ["PLUGIN_TOKEN"]}))

    job = batch.create_namespaced_job.await_args.kwargs["body"]
    assert f"--build-arg=PLUGIN_TOKEN={value}" in job.spec.template.spec.containers[0].args
    assert _manifest(job).count(value) == 1
    assert value not in _manifest(core.create_namespaced_config_map.await_args.kwargs["body"])


async def test_the_exposure_is_recorded_by_name_and_never_by_value(mocker, monkeypatch):
    token, plugin_value = token_hex(16), token_hex(16)
    monkeypatch.setenv("PLUGIN_TOKEN", plugin_value)
    _kube(mocker)
    spec = _spec_from_yaml(_project_yaml(token))
    spec = spec.model_copy(update={"secret_build_args": ["PLUGIN_TOKEN", "UNSET_TOKEN"]})

    with capture_logs() as logs:
        handle = await _submit(spec)

    assert len(handle.warnings) == 1
    warning = handle.warnings[0]
    assert "IDEGYM_AUTH_TOKEN" in warning
    assert "PLUGIN_TOKEN" in warning
    assert "UNSET_TOKEN" not in warning, "a name with no value in the environment is not passed at all"
    assert "cloudbuild_gke" in warning
    assert logs, "the warning must also be logged"
    for value in (token, plugin_value):
        assert value not in warning
        assert value not in repr(logs)


def test_the_spec_never_serializes_the_project_token():
    token = token_hex(16)
    spec = _spec_from_yaml(_project_yaml(token))
    assert spec.request.auth.token == token
    assert token not in spec.model_dump_json()
    assert token not in spec.dockerfile_content


# --- secrets: refused before anything is created ----------------------------------------


async def test_a_request_with_one_secret_bearing_image_creates_no_job_at_all(mocker, tmp_path):
    """The refusal covers the whole request: the valid image ahead of it is not left building."""
    batch, _ = _kube(mocker)
    saved = mocker.patch("idegym.orchestrator.image_build_service.save_job_status", new=mocker.AsyncMock())
    path = tmp_path / "images.yaml"
    path.write_text("images:\n  - name: fine\n    base: debian:bookworm-slim\n" + _secrets_yaml())

    with pytest.raises(UnsupportedBuildSpecError, match="cloudbuild_gke"):
        await ImageBuildService(builder=KanikoImageBuilder()).build_and_push_images(path=path)

    batch.create_namespaced_job.assert_not_awaited()
    saved.assert_not_awaited()


def _config(backend: BuildConfig) -> SimpleNamespace:
    node_pool = SimpleNamespace(enabled=False, taint_key=None, preference_weight=100)
    return SimpleNamespace(orchestrator=SimpleNamespace(build=backend, node_pool=node_pool))


async def test_the_endpoint_refuses_kaniko_secrets_as_a_bad_request(mocker):
    batch, _ = _kube(mocker)
    request = BuildFromYamlRequest(yaml_content="images:\n" + _secrets_yaml())

    with pytest.raises(HTTPException) as error:
        await build_and_push_with_config(request=request, config=_config(BuildConfig()))

    assert error.value.status_code == 400
    assert "IDEGYM_BUILD_BACKEND=cloudbuild_gke" in error.value.detail
    batch.create_namespaced_job.assert_not_awaited()


# --- the request body: kept out of error logs and responses --------------------------


async def test_a_failed_build_request_does_not_echo_its_yaml(mocker):
    """The YAML may carry a project token inline; the generic 500 path logs and returns its kwargs."""
    token = token_hex(16)
    mocker.patch(
        "idegym.orchestrator.router.build_images.build_and_push_with_config",
        new=mocker.AsyncMock(side_effect=RuntimeError("cluster unreachable")),
    )
    request = BuildFromYamlRequest(namespace="builds", yaml_content="images:\n" + _project_yaml(token))
    low_level_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(config=None)))

    with capture_logs() as logs, pytest.raises(HTTPException) as error:
        await build_and_push(request=request, low_level_request=low_level_request)

    assert error.value.status_code == 500
    assert "builds" in error.value.detail, "the rest of the request is still reported"
    assert "cluster unreachable" in error.value.detail
    assert token not in error.value.detail
    assert logs
    assert token not in repr(logs)


async def test_an_invalid_definition_does_not_echo_its_token(mocker, tmp_path):
    """A pydantic ValidationError quotes the whole definition, token included."""
    token = token_hex(16)
    path = tmp_path / "images.yaml"
    path.write_text(
        "images:\n"
        + _project_yaml(token).rstrip("\n")
        + "\n    tag: registry.example/team/img:1\n    registry: registry.example/other\n"
    )
    service = ImageBuildService(builder=mocker.MagicMock())

    with pytest.raises(ValueError, match="Invalid image definition") as error:
        await service.build_and_push_images(path=path)

    assert token not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__


def test_a_request_validation_error_does_not_echo_the_yaml():
    """FastAPI's default 422 returns each error's ``input``, which for a build request is the YAML."""
    token = token_hex(16)
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, handle_request_validation_error)

    @app.post("/build")
    async def build(request: BuildFromYamlRequest):
        return {}

    response = TestClient(app).post("/build", json={"yaml_content": f"token: {token}\nbad: [unclosed"})

    assert response.status_code == 422
    assert "Yaml content is not valid" in response.text
    assert token not in response.text
