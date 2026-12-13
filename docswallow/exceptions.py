"""DocSwallow service exceptions."""

from __future__ import annotations


class DocSwallowError(Exception):
    """Base exception for DocSwallow service errors."""


class ValidationError(DocSwallowError):
    """Raised when an upload or input fails validation."""


class StorageError(DocSwallowError):
    """Raised when document storage operations fail."""


class IngestionError(DocSwallowError):
    """Raised when document ingestion/processing fails."""


class NotFoundError(DocSwallowError):
    """Raised when a requested object does not exist."""


class AuthorizationError(DocSwallowError):
    """Raised when an actor is not authorized for an action."""
