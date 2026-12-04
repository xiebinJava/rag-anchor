"""Domain exceptions mapped to stable HTTP business codes."""

from __future__ import annotations


class DatabaseUnavailableError(RuntimeError):
    """Raised when the database cannot be reached."""


class IndexNotReadyError(RuntimeError):
    """Raised when the knowledge base has no publishable active index."""


class IndexUnavailableError(RuntimeError):
    """Raised when the active index pointer fails integrity checks."""


class ResourceNotFoundError(RuntimeError):
    """Raised when a required configured resource is missing."""


class UnauthorizedError(Exception):
    """Caller is not authenticated for a protected route."""


class ConflictError(Exception):
    """Request conflicts with current resource state."""


class ForbiddenError(Exception):
    """Caller is authenticated but not allowed to perform the action."""


class RateLimitExceededError(Exception):
    """Caller exceeded the configured query rate limit."""
