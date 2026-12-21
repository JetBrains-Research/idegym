from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

from idegym.api.image_build import ImageBuildSpec
from idegym.api.status import Status


@dataclass(frozen=True)
class BuildHandle:
    """Opaque, backend-specific identifier for an in-flight or finished build.

    `name` is the string the orchestrator persists as ``JobStatusRecord.job_name`` and
    returns to clients to query status later, so it must be unique and stable for the
    lifetime of the build. Backends may subclass to carry extra fields (project, region,
    namespace, ...) needed by `ImageBuilder.get_status`. The optional `context` names the
    backend and the location it holds the build at, so a reconciler that never saw the
    handle can query it after a restart. It is a `<backend>://<location>` string whose
    scheme is a `BuildBackend` value; the location layout is the backend's own.

    `warnings` carries caveats about *this* build that the orchestrator records on the job,
    so they outlive a build-time log line. The build-arg exposure of a credential a Kaniko
    build cannot mount is the motivating case. A warning names what it is about, never a value.

    `monitor_timeout` is how long to poll *this* build, which the backend knows because it
    granted it. `ImageBuilder.monitor_timeout` describes only the deployment default, so a
    build given a longer per-request timeout would otherwise be declared failed while
    still running.
    """

    name: str
    warnings: tuple[str, ...] = ()
    monitor_timeout: Optional[float] = None
    context: Optional[str] = None


class ImageBuilder(ABC):
    """Interface every image build backend implements.

    `submit_build` and `get_status` are deliberately split: Kaniko submits a Kubernetes
    Job and then polls it, while Cloud Build submits an asynchronous operation and polls a
    build resource. Both fit the submit-then-poll shape the orchestrator's monitoring loop
    expects.
    """

    # Default upper bound (seconds) the orchestrator waits for a build to finish before
    # giving up and recording FAILURE. Backends whose own timeout is configurable should
    # override `monitor_timeout` so the two stay consistent.
    DEFAULT_MONITOR_TIMEOUT: float = 2400.0

    def monitor_timeout(self) -> float:
        """How long the orchestrator should poll this builder before declaring failure.

        Must be at least as large as any backend-internal build timeout, otherwise the
        monitor would mark a still-running build as failed.
        """
        return self.DEFAULT_MONITOR_TIMEOUT

    def validate_spec(self, spec: ImageBuildSpec) -> None:
        """Raise ``UnsupportedBuildSpecError`` if this backend cannot build ``spec`` as given.

        Runs for every definition in a request before any of them is submitted, so a request one
        backend must refuse fails whole and leaves no build behind. ``submit_build`` repeats the
        check for callers that submit directly. Must not touch the network.
        """

    @abstractmethod
    async def submit_build(
        self,
        tag: str,
        spec: ImageBuildSpec,
        *,
        namespace: str,
        service_version: str,
    ) -> BuildHandle:
        """Start building `spec` and pushing it to `tag`; return a handle to track it."""
        ...

    @abstractmethod
    async def get_status(self, handle: BuildHandle) -> Status:
        """Return the current `Status` for a previously submitted build."""
        ...
