"""Classification, retry policy, and user remediation for every CodeGuardian error code.

The taxonomy is the vocabulary every component uses to describe failure.
Instead of each subsystem inventing its own strings, raise sites pick a
member of ``ErrorCode``, and the orchestrator, the CLI, and the MCP server
consult the same classification to decide whether to retry, escalate, or
map to an exit code.

Three invariants are enforced by the test suite:

1. Every member of ``ErrorCode`` appears exactly once in ``CATEGORY_MAP``,
   and every value in that map is a member of ``ErrorCategory``.
2. Every member of ``ErrorCategory`` appears exactly once in
   ``RETRY_POLICY``, and every value is a ``RetryPolicy``.
3. Every member of ``ErrorCode`` appears in ``DEFAULT_REMEDIATION`` with
   a non-empty user remediation guidance string.

``codes.py`` and the ``ErrorCode`` enum below are also kept in exact
bijection: every module-level uppercase constant in ``codes.py`` is an
enum member, and every enum member has a matching constant. Adding a new
code means adding it to both files; the test catches any drift.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any

from . import codes

__all__ = [
    "Backoff",
    "CodeGuardianError",
    "ErrorCategory",
    "ErrorCode",
    "RetryPolicy",
    "UnknownCodeError",
    "category_of",
    "is_recoverable",
    "retry_policy_of",
    "suggested_action_of",
]


class Backoff(str, Enum):
    """Retry delay strategy attached to a category's retry policy.

    The concrete delay values (base seconds, jitter, cap) are the
    responsibility of the retry engine in ``errors/retry.py``. This enum
    only names the strategy so the taxonomy stays decoupled from any
    specific timing implementation.
    """

    NONE = "none"
    FIXED = "fixed"
    EXPONENTIAL = "exponential"


class ErrorCategory(str, Enum):
    """The seven failure categories CodeGuardian recognizes.

    Categories are the unit of retry policy. Codes are classified into a
    category by the failure's cause, not by its prefix. ``MODEL_AUTH_FAILED``
    and ``REPO_AUTH_FAILED`` are both auth errors despite the different
    prefixes, because the correct response to each is the same.
    """

    USER = "user"
    SYSTEM = "system"
    MODEL = "model"
    SANDBOX = "sandbox"
    PLUGIN = "plugin"
    NETWORK = "network"
    AUTH = "auth"


class ErrorCode(str, Enum):
    """Every error code CodeGuardian can raise.

    The member name and value are identical strings, both taken from
    ``codes.py``. Inheriting from ``str`` means the enum is directly
    serializable to JSON and comparable to its string value, which is
    what the audit log and the MCP error envelope require.

    Using an enum instead of raw strings gives raise sites IDE
    autocomplete, turns a typo into an immediate import-time failure
    rather than a silent miss, and lets mypy verify coverage.
    """

    REPO_CLONE_FAILED = codes.REPO_CLONE_FAILED
    REPO_AUTH_FAILED = codes.REPO_AUTH_FAILED
    REPO_NOT_FOUND = codes.REPO_NOT_FOUND
    PATTERN_INVALID = codes.PATTERN_INVALID
    DIFF_COMPUTE_FAILED = codes.DIFF_COMPUTE_FAILED
    METADATA_UNAVAILABLE = codes.METADATA_UNAVAILABLE
    FILE_NOT_FOUND = codes.FILE_NOT_FOUND
    FILE_TOO_LARGE = codes.FILE_TOO_LARGE
    FILE_BINARY = codes.FILE_BINARY
    FILE_PERMISSION_DENIED = codes.FILE_PERMISSION_DENIED

    APPLY_CONFLICT = codes.APPLY_CONFLICT
    APPLY_AUTH_FAILED = codes.APPLY_AUTH_FAILED
    APPLY_PARTIAL = codes.APPLY_PARTIAL
    ROLLBACK_FAILED = codes.ROLLBACK_FAILED
    ROLLBACK_REF_NOT_FOUND = codes.ROLLBACK_REF_NOT_FOUND

    MODEL_UNAVAILABLE = codes.MODEL_UNAVAILABLE
    MODEL_RATE_LIMITED = codes.MODEL_RATE_LIMITED
    MODEL_CONTEXT_EXCEEDED = codes.MODEL_CONTEXT_EXCEEDED
    MODEL_AUTH_FAILED = codes.MODEL_AUTH_FAILED
    MODEL_UNKNOWN = codes.MODEL_UNKNOWN
    PROVIDER_UNAVAILABLE = codes.PROVIDER_UNAVAILABLE

    SANDBOX_CREATE_FAILED = codes.SANDBOX_CREATE_FAILED
    SANDBOX_IMAGE_UNAVAILABLE = codes.SANDBOX_IMAGE_UNAVAILABLE
    SANDBOX_QUOTA_EXCEEDED = codes.SANDBOX_QUOTA_EXCEEDED
    SANDBOX_TIMEOUT = codes.SANDBOX_TIMEOUT
    SANDBOX_OOM = codes.SANDBOX_OOM
    SANDBOX_EXEC_FAILED = codes.SANDBOX_EXEC_FAILED
    SANDBOX_NOT_FOUND = codes.SANDBOX_NOT_FOUND

    MCP_SERVER_UNAVAILABLE = codes.MCP_SERVER_UNAVAILABLE
    MCP_PROTOCOL_ERROR = codes.MCP_PROTOCOL_ERROR
    MCP_TOOL_NOT_FOUND = codes.MCP_TOOL_NOT_FOUND
    MCP_TOOL_TIMEOUT = codes.MCP_TOOL_TIMEOUT
    MCP_TOOL_ERROR = codes.MCP_TOOL_ERROR

    PLUGIN_LOAD_FAILED = codes.PLUGIN_LOAD_FAILED
    PLUGIN_MANIFEST_INVALID = codes.PLUGIN_MANIFEST_INVALID
    PLUGIN_PERMISSION_DENIED = codes.PLUGIN_PERMISSION_DENIED
    PLUGIN_DISABLED = codes.PLUGIN_DISABLED
    PLUGIN_TIMEOUT = codes.PLUGIN_TIMEOUT

    GRAMMAR_LIBRARY_NOT_FOUND = codes.GRAMMAR_LIBRARY_NOT_FOUND
    GRAMMAR_SYMBOL_NOT_FOUND = codes.GRAMMAR_SYMBOL_NOT_FOUND
    GRAMMAR_ABI_INCOMPATIBLE = codes.GRAMMAR_ABI_INCOMPATIBLE
    GRAMMAR_ALREADY_LOADED = codes.GRAMMAR_ALREADY_LOADED

    NET_TIMEOUT = codes.NET_TIMEOUT
    NET_UNREACHABLE = codes.NET_UNREACHABLE
    NET_DNS_FAILED = codes.NET_DNS_FAILED

    CONFIG_INVALID = codes.CONFIG_INVALID
    CONFIG_PARSE_ERROR = codes.CONFIG_PARSE_ERROR
    SECRET_KEYCHAIN_ERROR = codes.SECRET_KEYCHAIN_ERROR

    STORAGE_MIGRATION_FAILED = codes.STORAGE_MIGRATION_FAILED
    STORAGE_SCHEMA_INVALID = codes.STORAGE_SCHEMA_INVALID
    STORAGE_GRAPH_CORRUPTED = codes.STORAGE_GRAPH_CORRUPTED

    SYS_INTERNAL = codes.SYS_INTERNAL
    SYS_NOT_IMPLEMENTED = codes.SYS_NOT_IMPLEMENTED
    SYS_INVARIANT_VIOLATED = codes.SYS_INVARIANT_VIOLATED


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """The retry behavior attached to an error category.

    ``retryable`` is redundant with ``max_retries > 0`` by design. It is
    explicit so that callers reading the code do not have to infer the
    boolean from the count. The two fields must agree; the test suite
    enforces the invariant.

    ``max_retries`` counts retries after the first attempt, not total
    attempts. A policy of ``max_retries=3`` means one initial attempt
    followed by up to three retries, for four attempts total.
    """

    retryable: bool
    max_retries: int
    backoff: Backoff


class UnknownCodeError(KeyError):
    """Raised when a code is not present in the taxonomy.

    This indicates a defect in CodeGuardian itself: a raise site used a
    code that exists in neither ``codes.py`` nor the ``ErrorCode`` enum,
    or the taxonomy was edited without updating both. It is deliberately
    a ``KeyError`` rather than a ``CodeGuardianError`` so it cannot be
    caught by the same handlers that swallow real run errors. A broken
    taxonomy should stop the process, not be retried.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _resolve_code(code: ErrorCode | str) -> ErrorCode:
    """Convert a code or its string value into an ``ErrorCode`` member.

    Accepting both forms at the public lookup boundary lets raise sites
    pass either the enum member or the raw string they already have in
    hand without a wrapping call. Anything that is neither raises
    ``UnknownCodeError``.
    """
    if isinstance(code, ErrorCode):
        return code
    try:
        return ErrorCode(code)
    except ValueError as exc:
        raise UnknownCodeError(str(code)) from exc


CATEGORY_MAP: Mapping[ErrorCode, ErrorCategory] = MappingProxyType(
    {
        ErrorCode.REPO_CLONE_FAILED: ErrorCategory.NETWORK,
        ErrorCode.REPO_AUTH_FAILED: ErrorCategory.AUTH,
        ErrorCode.REPO_NOT_FOUND: ErrorCategory.USER,
        ErrorCode.PATTERN_INVALID: ErrorCategory.USER,
        ErrorCode.DIFF_COMPUTE_FAILED: ErrorCategory.SYSTEM,
        ErrorCode.METADATA_UNAVAILABLE: ErrorCategory.SYSTEM,
        ErrorCode.FILE_NOT_FOUND: ErrorCategory.USER,
        ErrorCode.FILE_TOO_LARGE: ErrorCategory.USER,
        ErrorCode.FILE_BINARY: ErrorCategory.USER,
        ErrorCode.FILE_PERMISSION_DENIED: ErrorCategory.USER,
        ErrorCode.APPLY_CONFLICT: ErrorCategory.SYSTEM,
        ErrorCode.APPLY_AUTH_FAILED: ErrorCategory.AUTH,
        ErrorCode.APPLY_PARTIAL: ErrorCategory.SYSTEM,
        ErrorCode.ROLLBACK_FAILED: ErrorCategory.SYSTEM,
        ErrorCode.ROLLBACK_REF_NOT_FOUND: ErrorCategory.USER,
        ErrorCode.MODEL_UNAVAILABLE: ErrorCategory.NETWORK,
        ErrorCode.MODEL_RATE_LIMITED: ErrorCategory.MODEL,
        ErrorCode.MODEL_CONTEXT_EXCEEDED: ErrorCategory.MODEL,
        ErrorCode.MODEL_AUTH_FAILED: ErrorCategory.AUTH,
        ErrorCode.MODEL_UNKNOWN: ErrorCategory.USER,
        ErrorCode.PROVIDER_UNAVAILABLE: ErrorCategory.NETWORK,
        ErrorCode.SANDBOX_CREATE_FAILED: ErrorCategory.SANDBOX,
        ErrorCode.SANDBOX_IMAGE_UNAVAILABLE: ErrorCategory.SANDBOX,
        ErrorCode.SANDBOX_QUOTA_EXCEEDED: ErrorCategory.SANDBOX,
        ErrorCode.SANDBOX_TIMEOUT: ErrorCategory.SANDBOX,
        ErrorCode.SANDBOX_OOM: ErrorCategory.SANDBOX,
        ErrorCode.SANDBOX_EXEC_FAILED: ErrorCategory.SANDBOX,
        ErrorCode.SANDBOX_NOT_FOUND: ErrorCategory.SYSTEM,
        ErrorCode.MCP_SERVER_UNAVAILABLE: ErrorCategory.NETWORK,
        ErrorCode.MCP_PROTOCOL_ERROR: ErrorCategory.SYSTEM,
        ErrorCode.MCP_TOOL_NOT_FOUND: ErrorCategory.USER,
        ErrorCode.MCP_TOOL_TIMEOUT: ErrorCategory.NETWORK,
        ErrorCode.MCP_TOOL_ERROR: ErrorCategory.SYSTEM,
        ErrorCode.PLUGIN_LOAD_FAILED: ErrorCategory.PLUGIN,
        ErrorCode.PLUGIN_MANIFEST_INVALID: ErrorCategory.PLUGIN,
        ErrorCode.PLUGIN_PERMISSION_DENIED: ErrorCategory.PLUGIN,
        ErrorCode.PLUGIN_DISABLED: ErrorCategory.PLUGIN,
        ErrorCode.PLUGIN_TIMEOUT: ErrorCategory.PLUGIN,
        ErrorCode.GRAMMAR_LIBRARY_NOT_FOUND: ErrorCategory.PLUGIN,
        ErrorCode.GRAMMAR_SYMBOL_NOT_FOUND: ErrorCategory.PLUGIN,
        ErrorCode.GRAMMAR_ABI_INCOMPATIBLE: ErrorCategory.PLUGIN,
        ErrorCode.GRAMMAR_ALREADY_LOADED: ErrorCategory.PLUGIN,
        ErrorCode.NET_TIMEOUT: ErrorCategory.NETWORK,
        ErrorCode.NET_UNREACHABLE: ErrorCategory.NETWORK,
        ErrorCode.NET_DNS_FAILED: ErrorCategory.NETWORK,
        ErrorCode.CONFIG_INVALID: ErrorCategory.USER,
        ErrorCode.CONFIG_PARSE_ERROR: ErrorCategory.USER,
        ErrorCode.SECRET_KEYCHAIN_ERROR: ErrorCategory.USER,
        ErrorCode.STORAGE_MIGRATION_FAILED: ErrorCategory.SYSTEM,
        ErrorCode.STORAGE_SCHEMA_INVALID: ErrorCategory.SYSTEM,
        ErrorCode.STORAGE_GRAPH_CORRUPTED: ErrorCategory.SYSTEM,
        ErrorCode.SYS_INTERNAL: ErrorCategory.SYSTEM,
        ErrorCode.SYS_NOT_IMPLEMENTED: ErrorCategory.SYSTEM,
        ErrorCode.SYS_INVARIANT_VIOLATED: ErrorCategory.SYSTEM,
    }
)


RETRY_POLICY: Mapping[ErrorCategory, RetryPolicy] = MappingProxyType(
    {
        ErrorCategory.USER: RetryPolicy(
            retryable=False, max_retries=0, backoff=Backoff.NONE
        ),
        ErrorCategory.AUTH: RetryPolicy(
            retryable=False, max_retries=0, backoff=Backoff.NONE
        ),
        ErrorCategory.PLUGIN: RetryPolicy(
            retryable=False, max_retries=0, backoff=Backoff.NONE
        ),
        ErrorCategory.SYSTEM: RetryPolicy(
            retryable=True, max_retries=3, backoff=Backoff.EXPONENTIAL
        ),
        ErrorCategory.MODEL: RetryPolicy(
            retryable=True, max_retries=3, backoff=Backoff.EXPONENTIAL
        ),
        ErrorCategory.SANDBOX: RetryPolicy(
            retryable=True, max_retries=1, backoff=Backoff.FIXED
        ),
        ErrorCategory.NETWORK: RetryPolicy(
            retryable=True, max_retries=5, backoff=Backoff.EXPONENTIAL
        ),
    }
)


RETRY_POLICY_OVERRIDES: Mapping[ErrorCode, RetryPolicy] = MappingProxyType(
    {
        ErrorCode.MODEL_CONTEXT_EXCEEDED: RetryPolicy(
            retryable=False, max_retries=0, backoff=Backoff.NONE
        ),
        # Schema validation and graph corruption are deterministic: the
        # same bytes produce the same failure on every attempt. Retrying
        # a SYSTEM error is normally worthwhile, but not for these.
        ErrorCode.STORAGE_SCHEMA_INVALID: RetryPolicy(
            retryable=False, max_retries=0, backoff=Backoff.NONE
        ),
        ErrorCode.STORAGE_GRAPH_CORRUPTED: RetryPolicy(
            retryable=False, max_retries=0, backoff=Backoff.NONE
        ),
        # PLUGIN_TIMEOUT is already covered by the PLUGIN category default,
        # which is non-retryable. The explicit override pins that behavior:
        # retrying a hung plugin burns another full timeout and disables
        # the plugin anyway, so a retry never succeeds and only costs
        # wall-clock time.
        ErrorCode.PLUGIN_TIMEOUT: RetryPolicy(
            retryable=False, max_retries=0, backoff=Backoff.NONE
        ),
    }
)


DEFAULT_REMEDIATION: Mapping[ErrorCode, str] = MappingProxyType(
    {
        ErrorCode.REPO_CLONE_FAILED: (
            "Verify the repository URL and network connectivity, then retry the run."
        ),
        ErrorCode.REPO_AUTH_FAILED: (
            "Check your Git credentials or personal access token and ensure read access to the repository."
        ),
        ErrorCode.REPO_NOT_FOUND: (
            "Confirm the repository URL or local directory path exists and is spelled correctly."
        ),
        ErrorCode.PATTERN_INVALID: (
            "Fix the query or AST pattern syntax and re-run the command."
        ),
        ErrorCode.DIFF_COMPUTE_FAILED: (
            "Verify the working tree is clean and valid UTF-8, then retry diff generation."
        ),
        ErrorCode.METADATA_UNAVAILABLE: (
            "Ensure the target repository has valid Git history and metadata, then retry."
        ),
        ErrorCode.FILE_NOT_FOUND: (
            "Verify the target file path exists inside the repository root and retry."
        ),
        ErrorCode.FILE_TOO_LARGE: (
            "Narrow the target scope or exclude oversized files before re-running."
        ),
        ErrorCode.FILE_BINARY: (
            "Target a UTF-8 text source file instead of a binary asset."
        ),
        ErrorCode.FILE_PERMISSION_DENIED: (
            "Check file and directory permissions so CodeGuardian can read or write the path."
        ),
        ErrorCode.APPLY_CONFLICT: (
            "Rebase or refresh the working tree against the target branch and retry applying the patch."
        ),
        ErrorCode.APPLY_AUTH_FAILED: (
            "Verify write permissions and repository authentication credentials before applying changes."
        ),
        ErrorCode.APPLY_PARTIAL: (
            "Inspect the working tree and use the recorded rollback reference to restore or retry apply."
        ),
        ErrorCode.ROLLBACK_FAILED: (
            "Inspect git status and manually restore from the backup branch or rollback reference."
        ),
        ErrorCode.ROLLBACK_REF_NOT_FOUND: (
            "Provide a valid rollback reference or commit hash from an earlier run."
        ),
        ErrorCode.MODEL_UNAVAILABLE: (
            "Check model provider status and network connectivity, or switch to a fallback model."
        ),
        ErrorCode.MODEL_RATE_LIMITED: (
            "Wait for the provider rate-limit window to reset or lower request concurrency."
        ),
        ErrorCode.MODEL_CONTEXT_EXCEEDED: (
            "Narrow the target file or symbol scope so the context pack fits within the model context window."
        ),
        ErrorCode.MODEL_AUTH_FAILED: (
            "Verify the provider API key in your environment or keychain (`codeguardian config`)."
        ),
        ErrorCode.MODEL_UNKNOWN: (
            "Select a supported model ID configured in your CodeGuardian model registry."
        ),
        ErrorCode.PROVIDER_UNAVAILABLE: (
            "Check the configured model gateway endpoint and credentials, or select another provider."
        ),
        ErrorCode.SANDBOX_CREATE_FAILED: (
            "Verify the configured sandbox runtime (Docker, Bubblewrap, Firecracker, or Seatbelt) is installed and running."
        ),
        ErrorCode.SANDBOX_IMAGE_UNAVAILABLE: (
            "Pull or build the required sandbox container image and retry verification."
        ),
        ErrorCode.SANDBOX_QUOTA_EXCEEDED: (
            "Increase sandbox CPU, memory, or disk quotas in configuration, or reduce test workload."
        ),
        ErrorCode.SANDBOX_TIMEOUT: (
            "Increase the sandbox execution timeout or optimize slow tests before retrying."
        ),
        ErrorCode.SANDBOX_OOM: (
            "Increase the sandbox memory limit in configuration or run a smaller test subset."
        ),
        ErrorCode.SANDBOX_EXEC_FAILED: (
            "Inspect the sandbox command output and fix failing build or test prerequisites."
        ),
        ErrorCode.SANDBOX_NOT_FOUND: (
            "Retry the run so the orchestrator provisions a fresh sandbox instance."
        ),
        ErrorCode.MCP_SERVER_UNAVAILABLE: (
            "Verify the external MCP server process or endpoint is running and reachable."
        ),
        ErrorCode.MCP_PROTOCOL_ERROR: (
            "Ensure the MCP server speaks a compatible protocol version and restart the server."
        ),
        ErrorCode.MCP_TOOL_NOT_FOUND: (
            "Check the MCP server's registered tools and update the tool name in your configuration."
        ),
        ErrorCode.MCP_TOOL_TIMEOUT: (
            "Increase the MCP tool timeout or check the external server for blocking operations."
        ),
        ErrorCode.MCP_TOOL_ERROR: (
            "Inspect the MCP server logs for tool execution errors and retry."
        ),
        ErrorCode.PLUGIN_LOAD_FAILED: (
            "Verify the plugin package installation and dependencies, or disable the broken plugin."
        ),
        ErrorCode.PLUGIN_MANIFEST_INVALID: (
            "Fix the plugin manifest fields to conform to `schemas/plugin-manifest.json`."
        ),
        ErrorCode.PLUGIN_PERMISSION_DENIED: (
            "Grant the required capabilities in plugin permissions or remove the restricted action."
        ),
        ErrorCode.PLUGIN_DISABLED: (
            "Re-enable the plugin in configuration if needed, or remove references to it."
        ),
        ErrorCode.PLUGIN_TIMEOUT: (
            "Increase the plugin timeout limit or optimize the plugin hook before re-enabling it."
        ),
        ErrorCode.GRAMMAR_LIBRARY_NOT_FOUND: (
            "Verify the compiled tree-sitter shared library path shipped by the language plugin."
        ),
        ErrorCode.GRAMMAR_SYMBOL_NOT_FOUND: (
            "Ensure the tree-sitter shared library exports the expected `tree_sitter_<lang>` symbol."
        ),
        ErrorCode.GRAMMAR_ABI_INCOMPATIBLE: (
            "Recompile the tree-sitter grammar against a supported ABI version for the kernel."
        ),
        ErrorCode.GRAMMAR_ALREADY_LOADED: (
            "Remove duplicate grammar registration or use a distinct language identifier."
        ),
        ErrorCode.NET_TIMEOUT: (
            "Check network latency and increase request timeouts if the remote endpoint is slow."
        ),
        ErrorCode.NET_UNREACHABLE: (
            "Verify internet or VPN connectivity and confirm the remote host is reachable."
        ),
        ErrorCode.NET_DNS_FAILED: (
            "Check DNS resolution and verify the hostname in your repository or provider URL."
        ),
        ErrorCode.CONFIG_INVALID: (
            "Correct the invalid configuration keys or values and validate with `codeguardian config`."
        ),
        ErrorCode.CONFIG_PARSE_ERROR: (
            "Fix the TOML/JSON syntax error in your configuration file and retry."
        ),
        ErrorCode.SECRET_KEYCHAIN_ERROR: (
            "Unlock or start the OS keyring service, or supply credentials via environment variables."
        ),
        ErrorCode.STORAGE_MIGRATION_FAILED: (
            "Ensure no other process holds an exclusive SQLite lock and re-run database migrations."
        ),
        ErrorCode.STORAGE_SCHEMA_INVALID: (
            "Inspect the malformed artifact against its JSON schema and regenerate the run output."
        ),
        ErrorCode.STORAGE_GRAPH_CORRUPTED: (
            "Delete the corrupted `.cpg` file and re-run `codeguardian recon` to rebuild the graph."
        ),
        ErrorCode.SYS_INTERNAL: (
            "Retry the operation; if the failure persists, inspect the audit log and file a bug report."
        ),
        ErrorCode.SYS_NOT_IMPLEMENTED: (
            "Use a supported mode or backend for this version of CodeGuardian."
        ),
        ErrorCode.SYS_INVARIANT_VIOLATED: (
            "Check the run state and input arguments; if triggered internally, report the traceback."
        ),
    }
)


# Non-retryable user/auth errors that can still be resolved by user action
# (such as providing credentials, fixing config, or narrowing scope) and
# resuming/retrying the run, as opposed to fatal internal/invariant bugs.
_NON_RECOVERABLE_CODES: frozenset[ErrorCode] = frozenset(
    {
        ErrorCode.SYS_INTERNAL,
        ErrorCode.SYS_NOT_IMPLEMENTED,
        ErrorCode.SYS_INVARIANT_VIOLATED,
        ErrorCode.STORAGE_GRAPH_CORRUPTED,
        ErrorCode.STORAGE_SCHEMA_INVALID,
    }
)


def category_of(code: ErrorCode | str) -> ErrorCategory:
    """Return the category that the given code belongs to.

    Args:
        code: An ``ErrorCode`` member or its string value.

    Returns:
        The ``ErrorCategory`` for the code.

    Raises:
        UnknownCodeError: If the code is not present in the taxonomy.
    """
    resolved = _resolve_code(code)
    category = CATEGORY_MAP.get(resolved)
    if category is None:
        raise UnknownCodeError(resolved.value)
    return category


def retry_policy_of(code: ErrorCode | str) -> RetryPolicy:
    """Return the retry policy that applies to the given code.

    The lookup first checks per-code overrides, then falls back to the
    category default. Callers use this function rather than reading
    ``RETRY_POLICY`` directly so that overrides are always honored.

    Args:
        code: An ``ErrorCode`` member or its string value.

    Returns:
        The effective ``RetryPolicy`` for the code.

    Raises:
        UnknownCodeError: If the code is not present in the taxonomy.
    """
    resolved = _resolve_code(code)
    override = RETRY_POLICY_OVERRIDES.get(resolved)
    if override is not None:
        return override
    return RETRY_POLICY[category_of(resolved)]


def suggested_action_of(code: ErrorCode | str) -> str:
    """Return the default user remediation guidance for ``code``."""
    resolved = _resolve_code(code)
    action = DEFAULT_REMEDIATION.get(resolved)
    if action is None:
        raise UnknownCodeError(resolved.value)
    return action


def is_recoverable(code: ErrorCode | str) -> bool:
    """Return True when a run failing with ``code`` can recover via retry or user remediation."""
    resolved = _resolve_code(code)
    if resolved in _NON_RECOVERABLE_CODES:
        return False
    policy = retry_policy_of(resolved)
    if policy.retryable:
        return True
    return category_of(resolved) in (
        ErrorCategory.USER,
        ErrorCategory.AUTH,
        ErrorCategory.PLUGIN,
        ErrorCategory.MODEL,
        ErrorCategory.SANDBOX,
        ErrorCategory.NETWORK,
    )


class CodeGuardianError(Exception):
    """Base typed exception raised by every CodeGuardian component.

    Every raise site in the codebase uses this class or a subclass. The
    orchestrator, the CLI, and the MCP server inspect the ``code``,
    ``category``, ``retry_policy``, ``suggested_action``, and
    ``recoverable`` attributes to decide whether to retry, to escalate
    to the user, or to map to an exit code.

    The ``details`` argument is copied at construction time so that a
    caller mutating its own dictionary after raising does not change the
    error that was recorded. The ``evidence`` argument is a short,
    human-readable string that points at the artifact that proves the
    failure.
    """

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        details: dict[str, Any] | None = None,
        evidence: str | None = None,
        *,
        suggested_action: str | None = None,
        recoverable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details) if details is not None else {}
        self.evidence = evidence
        self.category = category_of(code)
        self.retry_policy = retry_policy_of(code)
        self.suggested_action = (
            suggested_action.strip()
            if suggested_action is not None and suggested_action.strip()
            else suggested_action_of(code)
        )
        self.recoverable = (
            is_recoverable(code) if recoverable is None else bool(recoverable)
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this error into a JSON-compatible envelope."""
        return {
            "code": self.code.value,
            "category": self.category.value,
            "message": self.message,
            "details": dict(self.details),
            "evidence": self.evidence,
            "suggested_action": self.suggested_action,
            "recoverable": self.recoverable,
        }

    def __str__(self) -> str:
        base = f"[{self.code.value}] {self.message}"
        if self.evidence:
            return f"{base} (evidence: {self.evidence})"
        return base
