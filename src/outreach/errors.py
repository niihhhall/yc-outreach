"""Error taxonomy. `retryable` tells callers (CLI, Temporal in P2) whether a retry can help.

Non-retryable names match the Temporal non-retryable list in design.md.
"""

from __future__ import annotations


class OutreachError(Exception):
    """Base error for the pipeline."""

    retryable: bool = False


class ConfigError(OutreachError):
    """Invalid or missing configuration / env. Fatal at startup."""

    retryable = False


class AuthError(OutreachError):
    """Vendor rejected credentials (401/403)."""

    retryable = False


class GuardrailError(OutreachError):
    """A guardrail blocked an action. Carries every failed rule code."""

    retryable = False

    def __init__(self, reasons: tuple[str, ...] | list[str]) -> None:
        self.reasons: tuple[str, ...] = tuple(reasons)
        super().__init__("guardrail blocked: " + ", ".join(self.reasons))


class CheckpointError(OutreachError):
    """LinkedIn/X security page seen. Stop all social tasks; never retry."""

    retryable = False


class LLMParseError(OutreachError):
    """LLM output failed to parse twice. Route to the human queue."""

    retryable = False

    def __init__(self, role: str, model: str, errors: list[str], raw_excerpt: str) -> None:
        self.role = role
        self.model = model
        self.errors = errors
        self.raw_excerpt = raw_excerpt[:2000]
        super().__init__(f"LLM output for role {role} ({model}) did not parse: {errors[:3]}")


class LockHeldError(OutreachError):
    """Another run holds the run lock. Never broken automatically."""

    retryable = False


class StateError(OutreachError):
    """A small local state record (e.g. the inbox cursor) could not be read or written."""

    retryable = False


class NotFoundError(OutreachError):
    """Record does not exist."""

    retryable = False


class VendorError(OutreachError):
    """Vendor call failed. Retryability is decided per instance."""

    def __init__(self, vendor: str, status: int | None, message: str, *, retryable: bool) -> None:
        self.vendor = vendor
        self.status = status
        self.retryable = retryable
        super().__init__(f"{vendor} error (status={status}): {message}")
