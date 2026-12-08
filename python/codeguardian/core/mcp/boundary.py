"""The only module in the repository that imports the MCP SDK.

Every other module in this package sees CodeGuardian types. That is the
whole point: the SDK renamed its server class, swapped its HTTP client,
moved protocol fields to snake_case, and removed a transport alias in one
major version. A thin adapter spread across the codebase would take every
one of those changes as a code edit. Here they are absorbed once.

Two SDK generations are supported. The installed distribution is read at
runtime, the v2 import surface is tried first, and the v1 surface is the
fallback. Differences that matter to callers are normalized:

* the streamable-HTTP transport yields three values in v1 and two in v2;
  ``open_transport`` always yields ``(read, write)``.
* protocol fields are camelCase in v1 and snake_case in v2;
  ``tool_fields`` returns one shape.
* the error class is ``McpError`` in v1 and ``MCPError`` in v2;
  ``sdk_error_type`` returns whichever exists.

A test asserts that no other module in the tree imports ``mcp``.
"""

from __future__ import annotations

import importlib
import importlib.metadata
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from codeguardian.core.errors import CodeGuardianError, ErrorCode

from .types import ToolIdentity

__all__ = [
    "SdkSurface",
    "normalize_result",
    "open_transport",
    "register_tool",
    "run_server",
    "sdk_error_type",
    "sdk_surface",
    "supported_major_versions",
    "tool_fields",
    "translate_sdk_error",
]

_SUPPORTED_MAJORS = frozenset({1, 2})


def supported_major_versions() -> frozenset[int]:
    """Return the SDK major versions this boundary can drive."""
    return _SUPPORTED_MAJORS


@dataclass(frozen=True, slots=True)
class SdkSurface:
    """The resolved SDK callables, version-normalized.

    Attributes:
        major: The installed SDK major version.
        version: The full installed version string.
        client_session: The low-level session class.
        stdio_parameters: The stdio parameter factory.
        server_class: The high-level server class, whatever it is named.
    """

    major: int
    version: str
    client_session: Any
    stdio_parameters: Any
    server_class: Any


_SURFACE: SdkSurface | None = None


def _installed_version() -> str:
    """Return the installed ``mcp`` distribution version."""
    try:
        return importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError as exc:
        raise CodeGuardianError(
            ErrorCode.SYS_NOT_IMPLEMENTED,
            "the 'mcp' package is not installed; run: pip install 'mcp>=2,<3'",
            details={"distribution": "mcp"},
        ) from exc


def _resolve_server_class(major: int) -> Any:
    """Return the high-level server class for the installed generation."""
    candidates = (
        ("mcp.server", "MCPServer"),
        ("mcp.server.mcpserver", "MCPServer"),
        ("mcp.server.fastmcp", "FastMCP"),
    )
    for module_name, attribute in candidates:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        resolved = getattr(module, attribute, None)
        if resolved is not None:
            return resolved
    raise CodeGuardianError(
        ErrorCode.SYS_NOT_IMPLEMENTED,
        f"mcp {major}.x exposes no known server class; "
        "expected MCPServer (v2) or FastMCP (v1)",
        details={"tried": [f"{m}.{a}" for m, a in candidates]},
    )


def sdk_surface() -> SdkSurface:
    """Resolve and cache the SDK surface, refusing an unsupported major."""
    global _SURFACE
    if _SURFACE is not None:
        return _SURFACE
    version = _installed_version()
    major_text = version.split(".", 1)[0]
    try:
        major = int(major_text)
    except ValueError as exc:
        raise CodeGuardianError(
            ErrorCode.SYS_INTERNAL,
            f"unparseable mcp version {version!r}",
        ) from exc
    if major not in _SUPPORTED_MAJORS:
        raise CodeGuardianError(
            ErrorCode.SYS_NOT_IMPLEMENTED,
            f"mcp {version} is outside the supported majors "
            f"{sorted(_SUPPORTED_MAJORS)}; pin 'mcp>=2,<3'",
            details={"installed": version},
        )
    try:
        session_module = importlib.import_module("mcp")
        client_session = session_module.ClientSession
        stdio_module = importlib.import_module("mcp.client.stdio")
        stdio_parameters = stdio_module.StdioServerParameters
    except (ImportError, AttributeError) as exc:
        raise CodeGuardianError(
            ErrorCode.SYS_NOT_IMPLEMENTED,
            f"mcp {version} does not expose the client session surface: {exc}",
        ) from exc
    _SURFACE = SdkSurface(
        major=major,
        version=version,
        client_session=client_session,
        stdio_parameters=stdio_parameters,
        server_class=_resolve_server_class(major),
    )
    return _SURFACE


def sdk_error_type() -> type[BaseException]:
    """Return the SDK's protocol error class for the installed generation."""
    try:
        exceptions = importlib.import_module("mcp.shared.exceptions")
    except ImportError:
        return RuntimeError
    for attribute in ("MCPError", "McpError"):
        resolved = getattr(exceptions, attribute, None)
        if isinstance(resolved, type) and issubclass(resolved, BaseException):
            return resolved
    return RuntimeError


def translate_sdk_error(exc: BaseException, *, where: str) -> CodeGuardianError:
    """Map an SDK failure onto a typed CodeGuardian error.

    A timeout stays a timeout and an unreachable endpoint stays
    unreachable, so the caller's retry and reporting logic keeps working
    without knowing anything about the SDK's exception taxonomy.
    """
    if isinstance(exc, CodeGuardianError):
        return exc
    if isinstance(exc, TimeoutError):
        return CodeGuardianError(ErrorCode.NET_TIMEOUT, f"{where} timed out: {exc}")
    if isinstance(exc, (ConnectionError, OSError)):
        return CodeGuardianError(
            ErrorCode.NET_UNREACHABLE, f"{where} is unreachable: {exc}"
        )
    return CodeGuardianError(
        ErrorCode.SYS_INTERNAL,
        f"{where} failed: {type(exc).__name__}: {exc}",
        details={"exception": type(exc).__name__},
    )


def _http_transport_callable() -> Any:
    """Return the streamable-HTTP transport for the installed generation."""
    module = importlib.import_module("mcp.client.streamable_http")
    for attribute in ("streamable_http_client", "streamablehttp_client"):
        resolved = getattr(module, attribute, None)
        if resolved is not None:
            return resolved
    raise CodeGuardianError(
        ErrorCode.SYS_NOT_IMPLEMENTED,
        "the installed mcp exposes no streamable-HTTP transport",
    )


@asynccontextmanager
async def open_transport(
    *,
    stdio: Any | None = None,
    url: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> AsyncIterator[tuple[Any, Any]]:
    """Open one SDK transport and yield ``(read, write)`` uniformly.

    v1's HTTP transport yields a third ``get_session_id`` callable and
    v2's does not. Taking the first two members works for both and for
    stdio, so no caller has to branch on the SDK version.
    """
    surface = sdk_surface()
    if stdio is not None:
        stdio_module = importlib.import_module("mcp.client.stdio")
        context = stdio_module.stdio_client(stdio)
    elif url:
        context = _http_transport_callable()(url, headers=dict(headers or {}))
    else:
        raise CodeGuardianError(
            ErrorCode.CONFIG_INVALID,
            "open_transport requires either stdio parameters or a url",
        )
    try:
        async with context as streams:
            yield streams[0], streams[1]
    except CodeGuardianError:
        raise
    except Exception as exc:
        raise translate_sdk_error(exc, where="mcp transport") from exc
    del surface


def tool_fields(tool: Any) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    """Return ``(name, description, input_schema, output_schema)``.

    Reads snake_case first and camelCase second so one call site works
    against both SDK generations.
    """
    name = str(getattr(tool, "name", "") or "")
    description = str(getattr(tool, "description", "") or "")
    input_schema = (
        getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {}
    )
    output_schema = (
        getattr(tool, "output_schema", None)
        or getattr(tool, "outputSchema", None)
        or {}
    )
    return (
        name,
        description,
        dict(input_schema),
        dict(output_schema) if output_schema else {},
    )


def register_tool(server: Any, fn: Any, *, name: str, description: str) -> None:
    """Register one callable on an SDK server instance.

    ``add_tool`` is the one registration entry point the v1 and v2
    high-level servers share; the v2 migration guide states it is
    unchanged. Using it keeps this boundary independent of the decorator
    form, which did change.
    """
    add = getattr(server, "add_tool", None)
    if add is None:
        raise CodeGuardianError(
            ErrorCode.SYS_NOT_IMPLEMENTED,
            "the installed MCP server class exposes no add_tool(); "
            "cannot register the CodeGuardian tool surface",
            details={"server_class": type(server).__name__},
        )
    add(fn, name=name, description=description)


async def run_server(
    server: Any, transport: str, *, host: str = "127.0.0.1", port: int = 0
) -> None:
    """Run an SDK server on ``transport`` until it stops.

    The async entry point is the one surface that differs between SDK
    generations: v1 exposes ``run_stdio_async`` and
    ``run_streamable_http_async``; v2 moved transport parameters off the
    constructor. Each candidate is bound before it is awaited, so a
    signature mismatch falls through to the next candidate while a
    failure inside the running server propagates unchanged.

    Raises:
        CodeGuardianError: ``SYS_NOT_IMPLEMENTED`` when no candidate
            binds, naming every method tried so the gap is diagnosable
            from the error alone.
    """
    # The installed SDK takes the listen address as keyword arguments on
    # run_streamable_http_async / run_sse_async, not on the constructor and
    # not on `settings` — its Settings model carries auth, debug, log_level
    # and duplicate-warning flags only. Passing {} here bound the SDK's own
    # 127.0.0.1:8000 regardless of what the operator configured.
    #
    # port=0 means "use the SDK default" in MCPServerConfig, so it is omitted
    # rather than forwarded: binding port 0 would ask the OS for an ephemeral
    # port the operator cannot discover.
    http_kwargs: dict[str, Any] = {"host": host}
    if port:
        http_kwargs["port"] = port
    if transport == "stdio":
        candidates: tuple[tuple[str, dict[str, Any]], ...] = (
            ("run_stdio_async", {}),
            ("run_async", {"transport": "stdio"}),
            ("run", {"transport": "stdio"}),
        )
    else:
        candidates = (
            ("run_streamable_http_async", http_kwargs),
            ("run_sse_async", http_kwargs),
            ("run_async", {"transport": "streamable-http", "host": host, "port": port}),
            ("run_async", {"transport": "streamable-http"}),
            ("run", {"transport": "streamable-http"}),
        )
    tried: list[str] = []
    for attribute, kwargs in candidates:
        method = getattr(server, attribute, None)
        if method is None:
            tried.append(f"{attribute}(absent)")
            continue
        try:
            awaitable = method(**kwargs)
        except TypeError as exc:
            tried.append(f"{attribute}({exc})")
            continue
        await awaitable
        return
    raise CodeGuardianError(
        ErrorCode.SYS_NOT_IMPLEMENTED,
        f"the installed MCP server exposes no usable async runner for "
        f"transport {transport!r}",
        details={"server_class": type(server).__name__, "tried": tried},
    )


def normalize_result(
    identity: ToolIdentity, result: Any, *, duration_ms: int = 0
) -> tuple[str, bool, str]:
    """Return ``(text, is_error, detail)`` from an SDK call result.

    Only text blocks are joined. A non-text block is named in ``detail``
    rather than silently dropped, so a caller can tell that the server
    returned something this client does not render.
    """
    is_error = bool(
        getattr(result, "is_error", None) or getattr(result, "isError", False)
    )
    blocks = getattr(result, "content", None) or []
    pieces: list[str] = []
    other = 0
    for block in blocks:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            pieces.append(text)
        else:
            other += 1
    detail = ""
    if other:
        detail = f"{other} non-text content block(s) not rendered"
    return "\n".join(pieces), is_error, detail
