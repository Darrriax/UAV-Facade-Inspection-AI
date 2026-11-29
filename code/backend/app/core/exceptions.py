"""Domain errors raised by the service layer.

Services raise these instead of ``fastapi.HTTPException`` so that business rules
stay framework-agnostic and reusable from Celery tasks. ``app.api.errors`` maps
them onto HTTP responses at the edge.
"""

from __future__ import annotations


class DomainError(Exception):
    """Base class for expected business-rule violations."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotFoundError(DomainError):
    """The requested entity does not exist, or is not visible to the caller."""


class ConflictError(DomainError):
    """The request collides with existing state (e.g. duplicate email)."""


class ValidationError(DomainError):
    """The request is well-formed but semantically invalid."""


class FieldValidationError(DomainError):
    """A business rule about one request field, reported like a schema error.

    Rendered as a FastAPI-style 422 item (``type``, ``loc``, ``msg``), so the
    client translates it by ``type`` exactly as it does Pydantic's own errors.
    """

    def __init__(self, field: str, error_type: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.error_type = error_type


class AuthenticationError(DomainError):
    """Credentials are missing, malformed or expired -> 401."""


class PermissionDeniedError(DomainError):
    """The caller is authenticated but not allowed to perform the operation."""


class StorageError(DomainError):
    """The object store is unreachable or rejected the operation."""


class ReportRenderError(DomainError):
    """The PDF renderer (headless Chromium) is missing or failed to start.

    A deployment problem rather than a bad request, and not the same as an
    unreachable object store - so it gets its own message and its own 503.
    """
