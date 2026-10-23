"""Map pipeline exceptions to Temporal ApplicationError (type = exception class name).

Messages carry class names, reason codes, vendor names and status codes only: never vendor
bodies, emails or names (activity failures are stored in workflow history).
"""

from __future__ import annotations

from temporalio.exceptions import ApplicationError

from outreach.errors import (
    AuthError,
    CheckpointError,
    ConfigError,
    GuardrailError,
    LLMParseError,
    LockHeldError,
    NotFoundError,
    OutreachError,
    StateError,
    VendorError,
)


def to_application_error(exc: OutreachError) -> ApplicationError:
    name = type(exc).__name__
    message = name
    non_retryable = not exc.retryable
    if isinstance(exc, GuardrailError):
        message = "guardrail blocked: " + ", ".join(exc.reasons)
        non_retryable = True
    elif isinstance(exc, AuthError | CheckpointError | NotFoundError | StateError):
        non_retryable = True
    elif isinstance(exc, ConfigError):
        message = str(exc)  # names only, never values (EnvSettings.require)
        non_retryable = True
    elif isinstance(exc, LLMParseError):
        message = f"LLMParseError role={exc.role}"
        non_retryable = True
    elif isinstance(exc, VendorError):
        message = f"{exc.vendor} status={exc.status}"
        non_retryable = not exc.retryable
    elif isinstance(exc, LockHeldError):
        non_retryable = False  # another send run holds the lock: a later attempt can pass
    return ApplicationError(message, type=name, non_retryable=non_retryable)
