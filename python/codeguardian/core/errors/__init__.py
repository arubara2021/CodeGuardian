"""Typed errors, retry classification, translation, and redaction.

Callers import the public surface from this package rather than from the
individual modules, so the internal file layout is free to change without
touching call sites. The package has five responsibilities, each in its
own module: raw string codes, category classification and the typed
exception, translation from standard library exceptions, the retry
engine, and the redaction walker.
"""

from .redaction import DEFAULT_MARKER, redact
from .retry import compute_delay, retry_async, retry_sync
from .taxonomy import (
    DEFAULT_REMEDIATION,
    Backoff,
    CodeGuardianError,
    ErrorCategory,
    ErrorCode,
    RetryPolicy,
    UnknownCodeError,
    category_of,
    is_recoverable,
    retry_policy_of,
    suggested_action_of,
)
from .translation import translate, typed

__all__ = [
    "DEFAULT_MARKER",
    "DEFAULT_REMEDIATION",
    "Backoff",
    "CodeGuardianError",
    "ErrorCategory",
    "ErrorCode",
    "RetryPolicy",
    "UnknownCodeError",
    "category_of",
    "compute_delay",
    "is_recoverable",
    "redact",
    "retry_async",
    "retry_policy_of",
    "retry_sync",
    "suggested_action_of",
    "translate",
    "typed",
]
