class IdeGYMException(Exception):
    pass


class InspectionsNotReadyException(IdeGYMException):
    pass


class ResourceDeletionFailedException(IdeGYMException):
    """Raised when one or more Kubernetes resources fail to be deleted."""


class MigrationError(IdeGYMException):
    """Raised when a database migration cannot be planned or executed.

    The message is operator-facing: it surfaces as a failed startup, CLI run, or rollback
    downgrade, and is what says what to do next.
    """


class UnsupportedBuildSpecError(IdeGYMException, ValueError):
    """Raised when the configured build backend cannot build an image definition as given.

    Raised before anything is submitted, so a refused request leaves no build behind. The message
    is caller-facing: it names what the backend cannot do and which backend, or which change to the
    definition, would make the build possible. A ``ValueError`` too, since it is a refusal of the
    input rather than a failure of the service.
    """
