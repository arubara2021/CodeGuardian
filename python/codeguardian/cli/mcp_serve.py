"""Launch the CodeGuardian MCP server as a frontend onto the running daemon.

The server is a separate process, exactly like the TUI and the CLI. It
connects to the one daemon over WebSocket and routes every tool call
through that daemon's ``RpcRouter``. It never calls ``build_engine`` and
never opens the SQLite database: a second writer would split the audit
chain, which is the invariant ``DaemonFacade`` exists to protect.

**This module deliberately does not import ``codeguardian.cli.daemon``.**
That import pulls the whole engine — agents, providers, orchestrator, and
a jsonschema registry that crawls every schema file at import time. On a
Windows-mounted filesystem that cost ten seconds of startup for a process
that only needs to read a lockfile and open a socket. The two helpers it
needed are inlined below; the engine stays in the daemon where it belongs.

Stdout is the MCP stdio transport. Every diagnostic goes to stderr, so a
log line can never corrupt the protocol stream.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.mcp.server import CodeGuardianMCPServer
from codeguardian.core.mcp.server_facade import DaemonFacade
from codeguardian.core.mcp.types import MCPServerConfig

__all__ = ["WebSocketDispatch", "main", "serve"]

_RESPONSE_TIMEOUT_S = 120.0


@dataclass(frozen=True, slots=True)
class _Endpoint:
    """The two lockfile fields a frontend needs: where to connect, and the token."""

    ws_url: str
    token: str


def _codeguardian_home() -> Path:
    """Resolve the state directory the daemon writes its lockfile into."""
    env_home = os.environ.get("CODEGUARDIAN_HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".codeguardian"


def _read_endpoint(lockfile: Path | None) -> _Endpoint | None:
    """Read ``daemon.json`` without importing the daemon module.

    Returns ``None`` on any missing or malformed field so the caller can
    report a clear refusal rather than fail deep inside a connect.
    """
    target = lockfile or (_codeguardian_home() / "daemon.json")
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    ws_url = str(raw.get("ws_url") or "").strip()
    token = str(raw.get("token") or "").strip()
    if not ws_url or not token:
        return None
    return _Endpoint(ws_url=ws_url, token=token)


def _configure_logging(level: str) -> None:
    """Send every log record to stderr; stdout belongs to the transport."""
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%SZ",
            )
        )
        root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


class WebSocketDispatch:
    """``RpcDispatch`` over one authenticated daemon WebSocket.

    Returns the full JSON-RPC envelope so ``DaemonFacade`` performs the
    error translation. Notifications are skipped: a tool call is
    request/response, and the daemon's live projection stream belongs to
    the TUI, not to this transport.
    """

    def __init__(self, connection: Any) -> None:
        self._ws = connection
        self._next_id = 0
        self._lock = asyncio.Lock()

    async def __call__(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        async with self._lock:
            self._next_id += 1
            request_id = self._next_id
            await self._ws.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": method,
                        "params": params,
                    }
                )
            )
            while True:
                raw = await asyncio.wait_for(
                    self._ws.recv(), timeout=_RESPONSE_TIMEOUT_S
                )
                frame = json.loads(raw if isinstance(raw, str) else raw.decode())
                if frame.get("id") == request_id:
                    return dict(frame)


async def _connect(ws_url: str, token: str) -> Any:
    """Open one bearer-authenticated WebSocket, tolerating client versions."""
    try:
        import websockets
    except ImportError as exc:
        raise CodeGuardianError(
            ErrorCode.SYS_NOT_IMPLEMENTED,
            "the 'websockets' package is required to serve MCP; "
            "run: pip install 'websockets>=12'",
        ) from exc
    headers = {"Authorization": f"Bearer {token}"}
    # websockets renamed extra_headers -> additional_headers across majors.
    for keyword in ("additional_headers", "extra_headers"):
        try:
            return await websockets.connect(ws_url, **{keyword: headers})
        except TypeError:
            continue
    raise CodeGuardianError(
        ErrorCode.SYS_NOT_IMPLEMENTED,
        "the installed websockets client accepts neither "
        "additional_headers nor extra_headers",
    )


def _endpoint_or_refuse(lockfile: Path | None) -> _Endpoint:
    """Resolve the daemon endpoint or raise a typed, actionable refusal."""
    endpoint = _read_endpoint(lockfile)
    if endpoint is None:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            "no readable daemon lockfile; start the daemon with "
            "'cg daemon start' before serving MCP",
            details={
                "lockfile": str(lockfile) if lockfile else "default",
            },
        )
    return endpoint


def _build_server(
    facade: DaemonFacade,
    *,
    transport: str,
    allow_mutating: bool,
    name: str,
    host: str,
    port: int,
) -> CodeGuardianMCPServer:
    """Assemble the server without touching the SDK or the transport."""
    return CodeGuardianMCPServer(
        facade=facade,
        config=MCPServerConfig(
            name=name,
            transport=transport,  # type: ignore[arg-type]
            host=host,
            port=port,
            allow_mutating_tools=allow_mutating,
        ),
    )


async def check(*, lockfile: Path | None, allow_mutating: bool, name: str) -> int:
    """Verify the daemon round trip and the tool surface, then exit.

    This never starts a transport and never loads the MCP SDK, so it is
    the fast way to confirm the frontend can reach the one daemon.
    """
    endpoint = _endpoint_or_refuse(lockfile)
    connection = await _connect(endpoint.ws_url, endpoint.token)
    try:
        facade = DaemonFacade(
            WebSocketDispatch(connection),
            allow_mutating=allow_mutating,
            client_id="mcp-check",
        )
        ping = await facade.invoke("daemon.ping", {})
        server = _build_server(
            facade,
            transport="stdio",
            allow_mutating=allow_mutating,
            name=name,
            host="127.0.0.1",
            port=0,
        )
        tools = server.list_tools()
        print(
            f"daemon ok: pid={ping.get('pid')} version={ping.get('version')}",
            file=sys.stderr,
        )
        print(
            f"tools ({len(tools)}, mutating={allow_mutating}): "
            + ", ".join(t.name for t in tools),
            file=sys.stderr,
        )
        print("MCP frontend check: OK", file=sys.stderr)
    finally:
        with contextlib.suppress(Exception):
            await connection.close()
    return 0


async def serve(
    *,
    transport: str,
    lockfile: Path | None,
    allow_mutating: bool,
    name: str,
    host: str,
    port: int,
) -> int:
    """Connect to the daemon and serve the curated tool set until stopped."""
    endpoint = _endpoint_or_refuse(lockfile)
    connection = await _connect(endpoint.ws_url, endpoint.token)
    server: CodeGuardianMCPServer | None = None
    try:
        facade = DaemonFacade(
            WebSocketDispatch(connection),
            allow_mutating=allow_mutating,
            client_id="mcp-serve",
        )
        server = _build_server(
            facade,
            transport=transport,
            allow_mutating=allow_mutating,
            name=name,
            host=host,
            port=port,
        )
        await server.start(transport)  # type: ignore[arg-type]
        print(
            f"codeguardian MCP server on {transport} "
            f"({len(server.list_tools())} tools, mutating={allow_mutating})",
            file=sys.stderr,
        )
        if transport == "stdio":
            print(
                "waiting for an MCP client on stdin; this is a server, not a "
                "hang. Ctrl-C to stop. Verify without a host: cg mcp --check",
                file=sys.stderr,
            )
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(sig, stop.set)
        while not stop.is_set() and server.running:
            await asyncio.sleep(0.2)
    finally:
        if server is not None:
            with contextlib.suppress(CodeGuardianError):
                await server.stop()
        with contextlib.suppress(Exception):
            await connection.close()
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    """Construct the parser for ``python -m codeguardian.cli.mcp_serve``."""
    parser = argparse.ArgumentParser(
        prog="codeguardian-mcp",
        description="Serve CodeGuardian's curated tool set over MCP.",
    )
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--lockfile", type=Path, default=None)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--name", default="codeguardian")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument(
        "--allow-mutating",
        action="store_true",
        default=False,
        help="Expose run/resume/pause/interrupt tools. Off by default.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Verify the daemon round trip and tool surface, then exit.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Every diagnostic goes to stderr; stdout is the transport."""
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    _configure_logging(args.log_level)
    try:
        if args.check:
            return asyncio.run(
                check(
                    lockfile=args.lockfile,
                    allow_mutating=bool(args.allow_mutating),
                    name=args.name,
                )
            )
        return asyncio.run(
            serve(
                transport=args.transport,
                lockfile=args.lockfile,
                allow_mutating=bool(args.allow_mutating),
                name=args.name,
                host=args.host,
                port=args.port,
            )
        )
    except KeyboardInterrupt:
        return 0
    except CodeGuardianError as exc:
        print(f"error: [{exc.code.value}] {exc.message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
