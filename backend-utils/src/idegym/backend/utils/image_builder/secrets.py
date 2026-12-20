"""Secret Manager references for build secrets.

Only the Cloud Build backend accepts ``secrets``: it hands each resource name to BuildKit via
``available_secrets``, and neither IdeGYM nor the build request ever holds the value. Kaniko has no
secret mount, so it refuses them (see ``validate_kaniko_spec``) rather than fetching the value and
passing it as a build arg.
"""

DEFAULT_SECRET_VERSION = "latest"


def secret_version_name(resource: str) -> str:
    """Return ``resource`` pinned to a version, defaulting to ``latest``.

    ``secrets`` accepts an unpinned name as shorthand, but a Secret Manager read needs a version.
    """
    return resource if "/versions/" in resource else f"{resource}/versions/{DEFAULT_SECRET_VERSION}"
