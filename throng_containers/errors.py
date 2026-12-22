from throng.errors import ThrongError


class ContainersError(ThrongError):
    """Base error for the containers plugin."""


class ContainerIsolateDestroyedError(ContainersError, RuntimeError):
    """Raised when work is requested from an isolate that has already been destroyed."""
