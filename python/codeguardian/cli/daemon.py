"""Headless single-writer WebSocket JSON-RPC 2.0 daemon for CodeGuardian.

Owns the single SQLite WAL writer connection, orchestrator execution lifecycle,
RunQueryService read-model parity, interrupt resolution, scoped slot/group
cancellation, and real-time event streaming across decoupled local clients.

All engine dependencies are assembled by the explicit composition root in
``codeguardian.cli.wiring``. This module never probes constructor signatures
and never fabricates execution results: every run executes through the real
LangGraphOrchestrator, every projection originates from the engine's own
ProjectionTracker, and every failure preserves its typed error code.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import signal
import struct
import sys
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol, Self
from urllib.parse import parse_qs, urlsplit

from codeguardian.cli.rpc import (
    IDEMPOTENCY_CONFLICT_CODE,
    INVALID_PARAMS_CODE,
    RpcNotification,
    RpcRouter,
    RpcWireError,
    serialize_notification,
    to_json_compatible,
)
from codeguardian.cli.wiring import (
    EngineBundle,
    RunInterruptBridge,
    RunInterrupted,
    append_audit_entry,
    bind_interrupt_bridge,
    build_engine,
)
from codeguardian.core.agents._store_context import active_store
from codeguardian.core.config import load_config, set_api_key, validate
from codeguardian.core.errors import (
    CodeGuardianError,
    ErrorCode,
    redact,
    suggested_action_of,
    translate,
)
from codeguardian.core.orchestrator.activity import ActivityEvent
from codeguardian.core.orchestrator.checkpointing import read_checkpoint
from codeguardian.core.orchestrator.cost_ledger import CostLedger
from codeguardian.core.orchestrator.interrupts import (
    InterruptManager,
    InterruptNotFoundError,
    PendingInterrupt,
    ResumeDecision,
)
from codeguardian.core.orchestrator.phase_graphs import LEGACY_GRAPH
from codeguardian.core.orchestrator.projection import (
    CostProjection,
    ProgressProjection,
    RunProjection,
    SlotProjection,
)
from codeguardian.core.providers.fallback_router import bind_cost_ledger
from codeguardian.core.storage.migration_runner import MigrationRunner
from codeguardian.core.storage.run_queries import RunQueryService
from codeguardian.core.storage.sqlite_store import SQLiteStore
from codeguardian.interfaces.orchestrator import RunConfig
from codeguardian.version import __version__ as _PACKAGE_VERSION

logger = logging.getLogger("codeguardian.cli.daemon")

__all__ = [
    "DEFAULT_DAEMON_HOST",
    "DEFAULT_DAEMON_PORT",
    "DEFAULT_IDLE_TIMEOUT_S",
    "PROJECTION_COALESCE_WINDOW_S",
    "DaemonConfig",
    "DaemonLockInfo",
    "DaemonServer",
    "EngineBundle",
    "EventBroadcaster",
    "build_arg_parser",
    "build_default_daemon",
    "config_from_args",
    "configure_daemon_logging",
    "is_allowed_origin",
    "is_process_alive",
    "main",
    "read_daemon_lockfile",
]

DEFAULT_DAEMON_HOST = "127.0.0.1"
DEFAULT_DAEMON_PORT = 48910
DEFAULT_IDLE_TIMEOUT_S = 300.0
PROJECTION_COALESCE_WINDOW_S = 0.020

_TERMINAL_RUN_STATUSES = frozenset(
    {"completed", "failed", "paused", "stopped", "interrupted"}
)
_PAUSABLE_RUN_STATUSES = frozenset({"running", "idle"})

# The runs table CHECK constraint (migration 001) uses a different vocabulary
# than RunProjection. Translation happens only at this storage boundary.
_RUNS_TABLE_STATUS: dict[str, str] = {
    "idle": "running",
    "running": "running",
    "paused": "paused",
    "interrupted": "paused",
    "completed": "success",
    "failed": "failure",
    "stopped": "stopped",
}

_ALLOWED_ORIGIN_PREFIXES = (
    "http://127.0.0.1",
    "http://localhost",
    "vscode-webview://",
)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _now_iso() -> str:
    """Return the current UTC timestamp formatted in ISO 8601."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def default_codeguardian_home() -> Path:
    """Resolve the CodeGuardian state directory."""
    env_home = os.environ.get("CODEGUARDIAN_HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".codeguardian"


def is_process_alive(pid: int) -> bool:
    """Return True when ``pid`` refers to a live OS process."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def is_allowed_origin(origin: str | None) -> bool:
    """Validate optional browser/Webview Origin headers against the local allowlist."""
    if origin is None or not origin.strip():
        return True
    normalized = origin.strip().lower()
    for prefix in _ALLOWED_ORIGIN_PREFIXES:
        if normalized == prefix:
            return True
        if normalized.startswith(prefix):
            remainder = normalized[len(prefix) :]
            if prefix.endswith("://"):
                return bool(remainder) and "/" not in remainder
            if remainder.startswith((":", "/")):
                return True
    return False


@dataclass(frozen=True, slots=True)
class DaemonLockInfo:
    """Discovery metadata persisted to ``~/.codeguardian/daemon.json``."""

    pid: int
    port: int
    ws_url: str
    token: str
    started_at: str
    version: str = _PACKAGE_VERSION
    host: str = DEFAULT_DAEMON_HOST
    repo_root: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize lockfile fields to a JSON dictionary."""
        payload: dict[str, Any] = {
            "pid": self.pid,
            "host": self.host,
            "port": self.port,
            "ws_url": self.ws_url,
            "token": self.token,
            "started_at": self.started_at,
            "version": self.version,
        }
        if self.repo_root is not None:
            payload["repo_root"] = self.repo_root
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DaemonLockInfo:
        """Construct ``DaemonLockInfo`` from a parsed JSON mapping."""
        ws_url = str(data["ws_url"])
        parsed_host = urlsplit(ws_url).hostname or DEFAULT_DAEMON_HOST
        raw_repo = data.get("repo_root")
        return cls(
            pid=int(data["pid"]),
            port=int(data["port"]),
            ws_url=ws_url,
            token=str(data["token"]),
            started_at=str(data.get("started_at", "")),
            version=str(data.get("version", _PACKAGE_VERSION)),
            host=str(data.get("host") or parsed_host),
            repo_root=str(raw_repo) if raw_repo is not None else None,
        )


def read_daemon_lockfile(lockfile_path: Path | None = None) -> DaemonLockInfo | None:
    """Read and parse ``daemon.json`` if present and valid."""
    target = lockfile_path or (default_codeguardian_home() / "daemon.json")
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            return None
        return DaemonLockInfo.from_dict(raw)
    except (OSError, ValueError, KeyError, TypeError):
        return None


@dataclass(frozen=True, slots=True)
class DaemonConfig:
    """Runtime configuration for ``DaemonServer``."""

    host: str = DEFAULT_DAEMON_HOST
    port: int = DEFAULT_DAEMON_PORT
    # Silent ephemeral fallback breaks the single-writer invariant: a second
    # daemon hops to a random port and overwrites the first daemon's discovery
    # record, splitting live streams from the process that owns the run.
    # Ephemeral binding is opt-in (--allow-ephemeral-fallback) or explicit
    # (--port 0); a bound port otherwise fails loudly.
    fallback_to_ephemeral: bool = False
    lockfile_path: Path | None = None
    db_path: Path | None = None
    repo_root: Path | None = None
    token: str | None = None
    auto_spawned: bool = False
    idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S
    coalesce_window_s: float = PROJECTION_COALESCE_WINDOW_S


class _ClientSink(Protocol):
    """Transport-agnostic outbound message sink for connected WebSocket clients."""

    client_id: str

    async def send_text(self, payload: str) -> None: ...

    async def close(self, code: int = 1000, reason: str = "") -> None: ...


class EventBroadcaster:
    """Fan-out notification hub with 20ms projection coalescing and 0ms interrupt flush."""

    def __init__(
        self, *, coalesce_window_s: float = PROJECTION_COALESCE_WINDOW_S
    ) -> None:
        self._coalesce_window_s = max(0.0, float(coalesce_window_s))
        self._clients: dict[str, _ClientSink] = {}
        self._subscriptions: dict[str, set[str]] = {}
        self._pending_projections: dict[str, tuple[int, dict[str, Any]]] = {}
        self._flush_tasks: dict[str, asyncio.Task[None]] = {}
        self._last_sent_seq: dict[str, int] = {}

    @property
    def client_count(self) -> int:
        """Return the number of currently connected WebSocket clients."""
        return len(self._clients)

    def register_client(self, sink: _ClientSink) -> None:
        """Register a connected client sink."""
        self._clients[sink.client_id] = sink
        self._subscriptions.setdefault(sink.client_id, set())

    def unregister_client(self, client_id: str) -> None:
        """Remove a disconnected client sink and its subscriptions."""
        self._clients.pop(client_id, None)
        self._subscriptions.pop(client_id, None)

    def subscribe(self, client_id: str, run_id: str) -> None:
        """Subscribe ``client_id`` to notifications for ``run_id``."""
        self._subscriptions.setdefault(client_id, set()).add(run_id)

    def unsubscribe(self, client_id: str, run_id: str) -> None:
        """Unsubscribe ``client_id`` from ``run_id`` notifications."""
        subs = self._subscriptions.get(client_id)
        if subs is not None:
            subs.discard(run_id)

    def subscribers_for(self, run_id: str) -> list[_ClientSink]:
        """Return all active client sinks subscribed to ``run_id``."""
        result: list[_ClientSink] = []
        for client_id, run_ids in list(self._subscriptions.items()):
            if run_id in run_ids:
                sink = self._clients.get(client_id)
                if sink is not None:
                    result.append(sink)
        return result

    async def publish_projection(
        self,
        run_id: str,
        projection: RunProjection | Mapping[str, Any],
    ) -> None:
        """Queue or immediately flush an ``event.projection`` notification."""
        proj_dict = dict(to_json_compatible(projection))
        seq = int(proj_dict.get("seq", self._last_sent_seq.get(run_id, 0) + 1))
        status = str(proj_dict.get("status", "")).lower()
        if status in _TERMINAL_RUN_STATUSES or self._coalesce_window_s <= 0.0:
            self._cancel_flush_task(run_id)
            self._pending_projections.pop(run_id, None)
            await self._broadcast_projection_now(run_id, seq, proj_dict)
            return
        self._pending_projections[run_id] = (seq, proj_dict)
        existing_task = self._flush_tasks.get(run_id)
        if existing_task is None or existing_task.done():
            self._flush_tasks[run_id] = asyncio.create_task(
                self._delayed_projection_flush(run_id)
            )

    async def publish_activity(
        self,
        run_id: str,
        event: ActivityEvent | Mapping[str, Any],
    ) -> None:
        """Immediately broadcast an ``event.activity`` notification to run subscribers."""
        payload = {"run_id": run_id, "event": to_json_compatible(event)}
        wire = serialize_notification(
            RpcNotification(method="event.activity", params=payload)
        )
        await self._send_to_subscribers(run_id, wire)

    async def publish_interrupt(
        self,
        run_id: str,
        interrupt: PendingInterrupt | Mapping[str, Any],
    ) -> None:
        """Flush any buffered projection and broadcast ``event.interrupt`` with 0ms delay."""
        await self.flush_run(run_id)
        payload = {"run_id": run_id, "interrupt": to_json_compatible(interrupt)}
        wire = serialize_notification(
            RpcNotification(method="event.interrupt", params=payload)
        )
        await self._send_to_subscribers(run_id, wire)

    async def flush_run(self, run_id: str) -> None:
        """Immediately flush any coalesced projection update pending for ``run_id``."""
        self._cancel_flush_task(run_id)
        pending = self._pending_projections.pop(run_id, None)
        if pending is not None:
            seq, proj_dict = pending
            await self._broadcast_projection_now(run_id, seq, proj_dict)

    async def close(self) -> None:
        """Cancel pending timers and close all active client sinks."""
        for run_id in list(self._flush_tasks.keys()):
            self._cancel_flush_task(run_id)
        self._pending_projections.clear()
        for sink in list(self._clients.values()):
            with contextlib.suppress(Exception):
                await sink.close(code=1001, reason="Daemon shutting down")
        self._clients.clear()
        self._subscriptions.clear()

    def _cancel_flush_task(self, run_id: str) -> None:
        task = self._flush_tasks.pop(run_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _delayed_projection_flush(self, run_id: str) -> None:
        try:
            await asyncio.sleep(self._coalesce_window_s)
            pending = self._pending_projections.pop(run_id, None)
            if pending is not None:
                seq, proj_dict = pending
                await self._broadcast_projection_now(run_id, seq, proj_dict)
        except asyncio.CancelledError:
            return
        finally:
            self._flush_tasks.pop(run_id, None)

    async def _broadcast_projection_now(
        self,
        run_id: str,
        seq: int,
        proj_dict: dict[str, Any],
    ) -> None:
        self._last_sent_seq[run_id] = max(seq, self._last_sent_seq.get(run_id, 0))
        wire = serialize_notification(
            RpcNotification(
                method="event.projection",
                params={"run_id": run_id, "seq": seq, "projection": proj_dict},
            )
        )
        await self._send_to_subscribers(run_id, wire)

    async def _send_to_subscribers(self, run_id: str, wire_message: str) -> None:
        sinks = self.subscribers_for(run_id)
        if not sinks:
            return
        stale_clients: list[str] = []
        for sink in sinks:
            try:
                await sink.send_text(wire_message)
            except Exception:
                stale_clients.append(sink.client_id)
        for client_id in stale_clients:
            self.unregister_client(client_id)


class _BuiltinWebSocketSink:
    """RFC 6455 text/close frame writer over ``asyncio.StreamWriter``."""

    def __init__(self, client_id: str, writer: asyncio.StreamWriter) -> None:
        self.client_id = client_id
        self._writer = writer
        self._write_lock = asyncio.Lock()
        self._closed = False

    async def send_text(self, payload: str) -> None:
        """Transmit one unmasked server-to-client UTF-8 text frame."""
        data = payload.encode("utf-8")
        await self._send_frame(0x1, data)

    async def send_pong(self, payload: bytes = b"") -> None:
        """Respond to a client ping frame."""
        await self._send_frame(0xA, payload)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Send a WebSocket close frame and close the underlying TCP writer."""
        if self._closed:
            return
        self._closed = True
        body = struct.pack("!H", code) + reason.encode("utf-8")[:123]
        with contextlib.suppress(Exception):
            await self._send_frame(0x8, body)
        with contextlib.suppress(Exception):
            self._writer.close()
            await self._writer.wait_closed()

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._writer.is_closing():
            raise ConnectionResetError("WebSocket connection is closing")
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(length)
        elif length <= 0xFFFF:
            header.append(126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", length))
        async with self._write_lock:
            self._writer.write(bytes(header) + payload)
            await self._writer.drain()


@dataclass(slots=True)
class _ActiveRunSession:
    """In-memory control handles for an active or recently completed run."""

    run_id: str
    config: RunConfig
    projection: RunProjection
    events: list[ActivityEvent] = field(default_factory=list)
    interrupt_manager: InterruptManager = field(default=None)  # type: ignore[assignment]
    task: asyncio.Task[Any] | None = None
    paused: bool = False
    cost_ledger: CostLedger | None = None
    artifact_dir: Path | None = None

    def __post_init__(self) -> None:
        if self.interrupt_manager is None:
            self.interrupt_manager = InterruptManager(self.run_id)


class DaemonServer:
    """Single-writer local WebSocket JSON-RPC 2.0 daemon managing runs and clients."""

    def __init__(
        self,
        config: DaemonConfig | None = None,
        *,
        router: RpcRouter | None = None,
        store: SQLiteStore | None = None,
        query_service: RunQueryService | None = None,
        orchestrator: Any | None = None,
        run_executor: Callable[..., Awaitable[Any]] | None = None,
        skill_library: Any | None = None,
        skill_governor: Any | None = None,
        skill_graph: Any | None = None,
        audit_verifier: Callable[..., Any] | None = None,
        factory: Any | None = None,
    ) -> None:
        self.config = config or DaemonConfig()
        self.router = router or RpcRouter()
        self.broadcaster = EventBroadcaster(
            coalesce_window_s=self.config.coalesce_window_s
        )
        self._home = default_codeguardian_home()
        self._lockfile_path = self.config.lockfile_path or (self._home / "daemon.json")
        self._db_path = self.config.db_path or (self._home / "codeguardian.db")
        self._repo_root = (
            self.config.repo_root.expanduser().resolve()
            if self.config.repo_root is not None
            else Path.cwd().resolve()
        )
        self._token = self.config.token or secrets.token_hex(32)
        self._store = store
        self._query_service = query_service
        self._orchestrator = orchestrator
        self._run_executor = run_executor
        self._skill_library = skill_library
        self._skill_governor = skill_governor
        self._skill_graph = skill_graph
        self._audit_verifier = audit_verifier
        self._factory = factory
        self._sessions: dict[str, _ActiveRunSession] = {}
        # Memory fallback is used only when no query service is attached (bare
        # test servers). Production daemons always persist idempotency durably.
        self._memory_idempotency: dict[str, tuple[str, dict[str, Any]]] = {}
        self._server: asyncio.AbstractServer | None = None
        self._bound_port: int = self.config.port
        self._started_at: str = _now_iso()
        self._stopping = asyncio.Event()
        self._idle_task: asyncio.Task[None] | None = None
        self._last_activity_mono: float = 0.0
        self._mcp_client: Any | None = None

    @property
    def token(self) -> str:
        """Return the active bearer authentication token."""
        return self._token

    @property
    def port(self) -> int:
        """Return the bound TCP port."""
        return self._bound_port

    @property
    def repo_root(self) -> Path:
        """Return the configured workspace root path."""
        return self._repo_root

    @property
    def ws_url(self) -> str:
        """Return the WebSocket RPC URL."""
        return f"ws://{self.config.host}:{self._bound_port}/rpc"

    @property
    def lockfile_path(self) -> Path:
        """Return the path of the daemon lockfile."""
        return self._lockfile_path

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()

    async def start(self) -> DaemonLockInfo:
        """Bind the local WebSocket listener, initialize storage, and write ``daemon.json``."""
        if self._server is not None:
            return self.lock_info()
        self._home.mkdir(parents=True, exist_ok=True)
        self._lockfile_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        # Single-writer guard: refuse to start while another live daemon owns
        # the discovery lockfile. Two writers on one SQLite database and one
        # lockfile split live streams from the process that owns the run.
        existing = read_daemon_lockfile(self._lockfile_path)
        if (
            existing is not None
            and existing.pid != os.getpid()
            and is_process_alive(existing.pid)
        ):
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                f"daemon lockfile {self._lockfile_path} is owned by live pid "
                f"{existing.pid}; refusing to start a second writer",
                details={
                    "lockfile": str(self._lockfile_path),
                    "owner_pid": existing.pid,
                },
            )
        if self._store is None:
            self._store = SQLiteStore(self._db_path)
            self._store.open()
            MigrationRunner(self._store).run()
        if self._query_service is None and self._store is not None:
            self._query_service = RunQueryService(self._store)
        try:
            self._server = await self._bind_listener()
            sockets = self._server.sockets or ()
            if sockets:
                self._bound_port = int(sockets[0].getsockname()[1])
            self._started_at = _now_iso()
            self._stopping.clear()
            self._touch_activity()
            info = self.lock_info()
            self._write_lockfile(info)
        except BaseException:
            # A failed bind or refused lockfile write must not leak the
            # listener or the SQLite writer handle.
            if self._server is not None:
                self._server.close()
                with contextlib.suppress(Exception):
                    await self._server.wait_closed()
                self._server = None
            if self._store is not None:
                with contextlib.suppress(Exception):
                    self._store.close()
                self._store = None
            raise
        if self.config.auto_spawned and self.config.idle_timeout_s > 0:
            self._idle_task = asyncio.create_task(self._idle_watchdog())
        return info

    async def serve_forever(self) -> None:
        """Start the daemon and block until shutdown is requested."""
        info = await self.start()
        logger.info(
            "CodeGuardian daemon listening on %s (pid=%d, repo=%s, db=%s, lockfile=%s)",
            info.ws_url,
            info.pid,
            self._repo_root,
            self._db_path,
            self._lockfile_path,
        )
        loop = asyncio.get_running_loop()
        installed_loop_signals: list[signal.Signals] = []
        installed_sync_signals: dict[int, Any] = {}
        candidate_signals: list[signal.Signals] = [signal.SIGINT]
        if hasattr(signal, "SIGTERM"):
            candidate_signals.append(signal.SIGTERM)
        if hasattr(signal, "SIGBREAK"):
            candidate_signals.append(signal.SIGBREAK)
        for sig in candidate_signals:
            try:
                loop.add_signal_handler(sig, self._stopping.set)
                installed_loop_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    prev = signal.getsignal(sig)
                    signal.signal(
                        sig,
                        lambda *_args, _loop=loop, _ev=self._stopping: (
                            _loop.call_soon_threadsafe(_ev.set)
                        ),
                    )
                    installed_sync_signals[int(sig)] = prev
        try:
            await self._stopping.wait()
        finally:
            for sig in installed_loop_signals:
                with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                    loop.remove_signal_handler(sig)
            for sig_num, prev_handler in installed_sync_signals.items():
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    signal.signal(sig_num, prev_handler)
            await self.stop()
            logger.info("CodeGuardian daemon stopped cleanly")

    async def stop(self) -> None:
        """Gracefully stop the server, cancel background tasks, and remove the lockfile."""
        self._stopping.set()
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._idle_task
        self._idle_task = None
        for run_id in list(self._sessions):
            token = (
                self._orchestrator.get_cancellation_token(run_id)
                if self._orchestrator is not None
                else None
            )
            if token is not None:
                token.set("Daemon shutting down")
        for session in list(self._sessions.values()):
            if session.task is not None and not session.task.done():
                session.task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await session.task
        await self.broadcaster.close()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        if self._mcp_client is not None:
            with contextlib.suppress(Exception):
                await self._mcp_client.close()
            self._mcp_client = None
        self._remove_lockfile_if_owned()
        if self._store is not None:
            with contextlib.suppress(Exception):
                self._store.close()
            self._store = None

    def lock_info(self) -> DaemonLockInfo:
        """Build the current ``DaemonLockInfo`` descriptor."""
        return DaemonLockInfo(
            pid=os.getpid(),
            host=self.config.host,
            port=self._bound_port,
            ws_url=self.ws_url,
            token=self._token,
            started_at=self._started_at,
            version=_PACKAGE_VERSION,
            repo_root=str(self._repo_root),
        )

    def active_run_ids(self) -> list[str]:
        """Return identifiers for currently active runs."""
        return sorted(
            run_id
            for run_id, session in self._sessions.items()
            if session.projection.status not in _TERMINAL_RUN_STATUSES
        )

    def get_session(self, run_id: str) -> _ActiveRunSession | None:
        """Return the active run session for ``run_id`` if present."""
        return self._sessions.get(run_id)

    async def publish_projection_update(self, projection: RunProjection) -> None:
        """Persist and broadcast a ``RunProjection`` update."""
        self._touch_activity()
        session = self._sessions.get(projection.run_id)
        if session is not None:
            session.projection = projection
        if self._query_service is not None:
            try:
                # Persist the real ledger entries alongside the snapshot.
                # Without them the read model synthesizes one placeholder
                # entry from the token totals, which erases the per-role
                # settled/unpriced split the projection now reports.
                self._query_service.persist_projection(
                    projection,
                    cost_entries=(
                        session.cost_ledger.entries
                        if session is not None and session.cost_ledger is not None
                        else ()
                    ),
                )
            except Exception as exc:
                logger.debug("projection persistence failed: %s", exc)
        await self.broadcaster.publish_projection(projection.run_id, projection)

    async def publish_activity_event(self, event: ActivityEvent) -> None:
        """Persist and broadcast an intra-phase ``ActivityEvent``."""
        self._touch_activity()
        session = self._sessions.get(event.run_id)
        if session is not None:
            session.events.append(event)
        if self._query_service is not None:
            try:
                self._query_service.record_activity_event(event)
            except Exception as exc:
                logger.debug("activity persistence failed: %s", exc)
        await self.broadcaster.publish_activity(event.run_id, event)

    async def publish_pending_interrupt(
        self,
        run_id: str,
        interrupt: PendingInterrupt,
    ) -> None:
        """Embed the interrupt in the projection and broadcast it with zero delay."""
        self._touch_activity()
        session = self._sessions.get(run_id)
        if session is not None:
            updated = replace(
                session.projection,
                seq=session.projection.seq + 1,
                status="interrupted",
                pending_interrupt=interrupt.to_projection_dict(),
                updated_at=_now_iso(),
            )
            session.projection = updated
            if self._query_service is not None:
                try:
                    self._query_service.persist_projection(updated, interrupt=interrupt)
                except Exception as exc:
                    logger.debug("interrupt persistence failed: %s", exc)
            await self.broadcaster.publish_projection(run_id, updated)
        await self.broadcaster.publish_interrupt(run_id, interrupt)

    async def ping(self) -> dict[str, Any]:
        """Handle ``daemon.ping``."""
        self._touch_activity()
        return {
            "status": "ok",
            "pid": os.getpid(),
            "version": _PACKAGE_VERSION,
            "repo_root": str(self._repo_root),
            "active_runs": self.active_run_ids(),
        }

    async def request_shutdown(self, *, force: bool = False) -> dict[str, Any]:
        """Handle ``daemon.shutdown``."""
        if force:
            for run_id in list(self._sessions):
                token = (
                    self._orchestrator.get_cancellation_token(run_id)
                    if self._orchestrator is not None
                    else None
                )
                if token is not None:
                    token.set("Forced daemon shutdown")
        self._stopping.set()
        return {"stopping": True}

    async def start_run(
        self,
        *,
        repo: str,
        target: str,
        directive: str,
        band_override: str | None = None,
        budget_usd: float | None = None,
        mode: str = "legacy",
        verify: bool = False,
        apply: bool = False,
    ) -> dict[str, Any]:
        """Handle ``run.start`` by creating a run projection and launching execution."""
        self._touch_activity()
        resolved_repo = repo.strip() or str(self._repo_root)
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        now = _now_iso()
        run_cfg = RunConfig(
            url=resolved_repo,
            target=target,
            directive=directive,
            mode=mode,  # type: ignore[arg-type]
            verify=verify,
            apply=apply,
        )
        artifact_dir = self._insert_run_row(
            run_id=run_id,
            repo=resolved_repo,
            target=target,
            directive=directive,
            mode=mode,
            verify=verify,
            started_at=now,
        )
        cost_ledger = CostLedger(run_id=run_id, budget_usd=budget_usd)
        # The graph is the single source of truth for slot order, grouping,
        # and the progress denominator. Deriving the acknowledgement here
        # keeps it identical to the engine's own initial projection, so
        # group cancellation, swarm fan-out, and percent never drift.
        entry_slot = LEGACY_GRAPH.entry
        initial_slots = tuple(
            SlotProjection(
                name=slot.name,
                group=slot.group,
                status="running" if slot.name == entry_slot else "pending",
                attempt=1 if slot.name == entry_slot else 0,
            )
            for slot in LEGACY_GRAPH.slots
        )
        initial_projection = RunProjection(
            run_id=run_id,
            seq=1,
            status="running",
            active_slot=entry_slot,
            slots=initial_slots,
            cost=CostProjection(
                status="pending",
                total_cost_usd=None,
                budget_usd=budget_usd,
                budget_remaining_usd=budget_usd,
            ),
            progress=ProgressProjection(
                completed_units=0,
                total_units=len(initial_slots),
                unit_label="phases",
                percent=0.0,
                estimating=False,
            ),
            updated_at=now,
        )
        session = _ActiveRunSession(
            run_id=run_id,
            config=run_cfg,
            projection=initial_projection,
            cost_ledger=cost_ledger,
            artifact_dir=artifact_dir,
        )
        self._sessions[run_id] = session
        if self._query_service is not None:
            try:
                self._query_service.persist_projection(initial_projection)
            except Exception as exc:
                logger.debug("initial projection persistence failed: %s", exc)
        if self._factory is not None:
            self._factory.register(
                run_id, run_cfg, budget_usd=budget_usd, cost_ledger=cost_ledger
            )
        session.task = asyncio.create_task(self._execute_run_task(session=session))
        return {
            "run_id": run_id,
            "action_id": f"act-{uuid.uuid4().hex[:12]}",
            "replayed": False,
            "projection": to_json_compatible(initial_projection),
        }

    async def get_run_projection(self, *, run_id: str) -> dict[str, Any]:
        """Handle ``run.projection`` with live-to-historical read-model parity."""
        self._touch_activity()
        proj = self._resolve_projection(run_id)
        if proj is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Run {run_id!r} was not found",
                details={"run_id": run_id},
            )
        return {"projection": to_json_compatible(proj)}

    async def get_diff_excerpt(
        self, *, run_id: str, max_lines: int = 12
    ) -> dict[str, Any]:
        """Handle ``run.diff_excerpt`` with a bounded read of the diff artifact.

        Real-time projections deliberately exclude heavy artifacts, so the
        inline diff card fetches a small window here. The caller is told when
        more lines exist rather than receiving a silently clipped patch.
        """
        self._touch_activity()
        if self._resolve_projection(run_id) is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Run {run_id!r} was not found",
                details={"run_id": run_id},
            )
        bounded = max(1, min(int(max_lines), 200))
        artifact_dir = self._artifact_dir_for(run_id)
        if artifact_dir is None:
            return {"run_id": run_id, "diff": "", "truncated": False}
        for name in ("diff.patch", "changes.diff", "patch.diff"):
            candidate = artifact_dir / name
            if not candidate.is_file():
                continue
            try:
                raw = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                break
            lines = raw.splitlines()
            window = lines[:bounded]
            return {
                "run_id": run_id,
                "path": str(candidate),
                "diff": "\n".join(window),
                "truncated": len(lines) > len(window),
                "total_lines": len(lines),
            }
        return {"run_id": run_id, "diff": "", "truncated": False}

    def _artifact_dir_for(self, run_id: str) -> Path | None:
        """Resolve the recorded artifact directory for ``run_id``."""
        if self._store is None:
            return None
        try:
            rows = self._store.query(
                "SELECT artifact_dir FROM runs WHERE run_id = ? LIMIT 1", (run_id,)
            )
        except CodeGuardianError:
            return None
        if not rows:
            return None
        raw = str(rows[0]["artifact_dir"] or "").strip()
        return Path(raw) if raw else None

    async def list_runs(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Handle ``run.list`` across active sessions and persisted runs."""
        self._touch_activity()
        by_id: dict[str, dict[str, Any]] = {}
        if self._query_service is not None:
            try:
                persisted = self._query_service.list_run_projections(
                    status=status,
                    limit=limit,  # type: ignore[arg-type]
                )
                for item in persisted:
                    item_dict = dict(to_json_compatible(item))
                    rid = str(item_dict.get("run_id", ""))
                    if rid:
                        by_id[rid] = item_dict
            except Exception as exc:
                logger.debug("run listing failed: %s", exc)
        for rid, session in self._sessions.items():
            proj_dict = dict(to_json_compatible(session.projection))
            if status is None or proj_dict.get("status") == status:
                by_id[rid] = proj_dict
        runs = sorted(
            by_id.values(),
            key=lambda row: str(row.get("updated_at", "")),
            reverse=True,
        )[:limit]
        return {"runs": runs}

    async def subscribe_run(
        self,
        *,
        client_id: str,
        run_id: str,
        last_seq: int | None = None,
        since_event_id: int | None = None,
    ) -> dict[str, Any]:
        """Handle ``run.subscribe`` with lossless cursor-based event replay.

        The returned projection is always the latest full snapshot, which
        supersedes any missed deltas referenced by ``last_seq``.
        """
        del last_seq
        self._touch_activity()
        proj = self._resolve_projection(run_id)
        if proj is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Run {run_id!r} was not found",
                details={"run_id": run_id},
            )
        self.broadcaster.subscribe(client_id, run_id)
        cursor = 0 if since_event_id is None else max(0, since_event_id)
        events = self._resolve_activity_events(run_id=run_id, since_event_id=cursor)
        return {
            "subscribed": True,
            "projection": to_json_compatible(proj),
            "events": [to_json_compatible(ev) for ev in events],
        }

    async def unsubscribe_run(self, *, client_id: str, run_id: str) -> dict[str, Any]:
        """Handle ``run.unsubscribe``."""
        self._touch_activity()
        self.broadcaster.unsubscribe(client_id, run_id)
        return {"unsubscribed": True}

    async def pause_run(
        self,
        *,
        run_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Handle ``run.pause`` by setting the run cancellation token and persisting state."""
        self._touch_activity()
        session = self._sessions.get(run_id)
        proj = (
            session.projection
            if session is not None
            else self._resolve_projection(run_id)
        )
        if proj is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Run {run_id!r} was not found",
                details={"run_id": run_id},
            )
        if proj.status not in _PAUSABLE_RUN_STATUSES:
            raise RpcWireError(
                INVALID_PARAMS_CODE,
                f"Run {run_id!r} is {proj.status!r} and cannot be paused",
            )
        pause_reason = reason or "operator_paused"
        if self._orchestrator is not None:
            token = self._orchestrator.get_cancellation_token(run_id)
            if token is not None:
                token.set(pause_reason)
            with contextlib.suppress(CodeGuardianError):
                self._orchestrator.pause(run_id)
        self._update_run_row_status(run_id, "paused")
        if session is not None:
            session.paused = True
            await self.publish_projection_update(
                replace(
                    session.projection,
                    seq=session.projection.seq + 1,
                    status="paused",
                    updated_at=_now_iso(),
                )
            )
        return {
            "run_id": run_id,
            "status": "paused",
            "reason": pause_reason,
            "action_id": f"act-{uuid.uuid4().hex[:12]}",
            "replayed": False,
        }

    async def resume_run(self, *, run_id: str) -> dict[str, Any]:
        """Handle ``run.resume`` by replaying from the latest checkpoint."""
        self._touch_activity()
        session = self._sessions.get(run_id)
        existing_proj = self._resolve_projection(run_id)
        if session is None and existing_proj is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Run {run_id!r} was not found",
                details={"run_id": run_id},
            )
        if session is not None and session.task is not None and not session.task.done():
            # The paused walk is still unwinding; its terminal 'paused' write
            # would land after our 'running' update and clobber the resume.
            # Let it settle first (bounded; shielded so we never cancel it).
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(session.task), timeout=30.0)
            if not session.task.done():
                return {
                    "run_id": run_id,
                    "status": "running",
                    "action_id": f"act-{uuid.uuid4().hex[:12]}",
                    "replayed": True,
                }
        if self._orchestrator is None:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED,
                "resume requires the orchestrator; build the daemon via build_default_daemon()",
            )
        self._merge_resolved_clarification(run_id)
        self._update_run_row_status(run_id, "running")
        if session is None:
            config = self._run_config_from_row(run_id)
            session = _ActiveRunSession(
                run_id=run_id,
                config=config,
                projection=replace(
                    existing_proj,
                    seq=existing_proj.seq + 1,
                    status="running",
                    updated_at=_now_iso(),
                ),
                cost_ledger=CostLedger(run_id=run_id),
            )
            self._sessions[run_id] = session
        else:
            session.paused = False
            session.projection = replace(
                session.projection,
                seq=session.projection.seq + 1,
                status="running",
                updated_at=_now_iso(),
            )
        if self._factory is not None:
            self._factory.register(
                run_id, session.config, cost_ledger=session.cost_ledger
            )
        await self.publish_projection_update(session.projection)
        session.task = asyncio.create_task(self._resume_task(session))
        return {
            "run_id": run_id,
            "status": "running",
            "action_id": f"act-{uuid.uuid4().hex[:12]}",
            "replayed": False,
        }

    async def cancel_run(
        self,
        *,
        run_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Cancel an active run by setting the root token and cancelling its task."""
        self._touch_activity()
        session = self._sessions.get(run_id)
        if session is None and self._resolve_projection(run_id) is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Run {run_id!r} was not found",
                details={"run_id": run_id},
            )
        cancel_reason = reason or "Operator cancelled run"
        if self._orchestrator is not None:
            token = self._orchestrator.get_cancellation_token(run_id)
            if token is not None:
                token.set(cancel_reason)
        if session is not None and session.task is not None and not session.task.done():
            session.task.cancel()
        self._update_run_row_status(run_id, "stopped")
        if session is not None:
            await self.publish_projection_update(
                replace(
                    session.projection,
                    seq=session.projection.seq + 1,
                    status="stopped",
                    active_slot=None,
                    updated_at=_now_iso(),
                )
            )
        return {
            "run_id": run_id,
            "status": "stopped",
            "reason": cancel_reason,
            "action_id": f"act-{uuid.uuid4().hex[:12]}",
            "replayed": False,
        }

    async def cancel_slot(
        self,
        *,
        run_id: str,
        slot: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Handle ``run.cancel_slot`` by delegating to the orchestrator's scoped cancel."""
        self._touch_activity()
        session = self._sessions.get(run_id)
        if session is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Active run {run_id!r} was not found",
                details={"run_id": run_id, "slot": slot},
            )
        if self._orchestrator is None:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED,
                "slot cancellation requires the orchestrator",
            )
        result = await self._orchestrator.cancel_slot(
            run_id, slot, reason=reason or f"Operator cancelled slot {slot}"
        )
        updated_slots = tuple(
            replace(
                s,
                status="cancelled",
                finished_at=_now_iso(),
                summary=result.reason,
            )
            if s.name == slot
            else s
            for s in session.projection.slots
        )
        await self.publish_projection_update(
            replace(
                session.projection,
                seq=session.projection.seq + 1,
                active_slot=(
                    None
                    if session.projection.active_slot == slot
                    else session.projection.active_slot
                ),
                slots=updated_slots,
                updated_at=_now_iso(),
            )
        )
        return {
            "run_id": run_id,
            "slot": slot,
            "rolled_back": list(result.rolled_back),
            "action_id": f"act-{uuid.uuid4().hex[:12]}",
            "replayed": False,
        }

    async def cancel_group(
        self,
        *,
        run_id: str,
        group: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Handle ``run.cancel_group`` by cancelling the group scope on the run token."""
        self._touch_activity()
        session = self._sessions.get(run_id)
        if session is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Active run {run_id!r} was not found",
                details={"run_id": run_id, "group": group},
            )
        cancel_reason = reason or f"Operator cancelled group {group}"
        if self._orchestrator is not None:
            token = self._orchestrator.get_cancellation_token(run_id)
            if token is not None:
                token.cancel_group(group, cancel_reason)
        cancelled_slots: list[str] = []
        new_slots: list[SlotProjection] = []
        for s in session.projection.slots:
            if s.group == group and s.status in {"pending", "running"}:
                cancelled_slots.append(s.name)
                new_slots.append(
                    replace(
                        s,
                        status="cancelled",
                        finished_at=_now_iso(),
                        summary=cancel_reason,
                    )
                )
            else:
                new_slots.append(s)
        await self.publish_projection_update(
            replace(
                session.projection,
                seq=session.projection.seq + 1,
                slots=tuple(new_slots),
                updated_at=_now_iso(),
            )
        )
        return {
            "run_id": run_id,
            "group": group,
            "cancelled_slots": cancelled_slots,
            "action_id": f"act-{uuid.uuid4().hex[:12]}",
            "replayed": False,
        }

    async def retry_checkpoint(
        self,
        *,
        run_id: str,
        checkpoint_id: str,
        slot: str,
        mode: str,
        feedback: str | None = None,
    ) -> dict[str, Any]:
        """Handle ``run.retry_checkpoint`` by delegating replay to the orchestrator."""
        self._touch_activity()
        proj = self._resolve_projection(run_id)
        if proj is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Run {run_id!r} was not found",
                details={"run_id": run_id, "checkpoint_id": checkpoint_id},
            )
        if self._orchestrator is None:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED,
                "checkpoint retry requires the orchestrator",
            )
        if self._store is not None and read_checkpoint(self._store, run_id) is None:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                f"run {run_id!r} has no checkpoint to retry from",
                details={"run_id": run_id, "checkpoint_id": checkpoint_id},
            )
        session = self._sessions.get(run_id)
        if session is None:
            session = _ActiveRunSession(
                run_id=run_id,
                config=self._run_config_from_row(run_id),
                projection=proj,
                cost_ledger=CostLedger(run_id=run_id),
            )
            self._sessions[run_id] = session
        if self._factory is not None:
            self._factory.register(
                run_id, session.config, cost_ledger=session.cost_ledger
            )
        next_attempt = 1
        updated_slots: list[SlotProjection] = []
        for s in session.projection.slots:
            if s.name == slot:
                next_attempt = s.attempt + 1
                updated_slots.append(
                    replace(
                        s,
                        status="running",
                        attempt=next_attempt,
                        started_at=_now_iso(),
                        finished_at=None,
                        duration_ms=None,
                        error_code=None,
                        suggested_action=None,
                    )
                )
            else:
                updated_slots.append(s)
        await self.publish_projection_update(
            replace(
                session.projection,
                seq=session.projection.seq + 1,
                status="running",
                active_slot=slot,
                slots=tuple(updated_slots),
                error=None,
                updated_at=_now_iso(),
            )
        )
        session.task = asyncio.create_task(
            self._retry_task(session, checkpoint_id, slot, mode, feedback)
        )
        return {
            "run_id": run_id,
            "slot": slot,
            "attempt": next_attempt,
            "action_id": f"act-{uuid.uuid4().hex[:12]}",
            "replayed": False,
        }

    async def resolve_interrupt(
        self,
        *,
        run_id: str,
        interrupt_id: str,
        decision: str,
        payload: dict[str, Any] | None = None,
        decided_by: str | None = None,
    ) -> dict[str, Any]:
        """Handle ``interrupt.resolve`` and resume execution from the checkpoint."""
        self._touch_activity()
        session = self._sessions.get(run_id)
        resolution_payload = dict(payload or {})
        resolver = decided_by or "operator"
        resume_decision = ResumeDecision(
            interrupt_id=interrupt_id,
            decision=decision,
            payload=resolution_payload,
            decided_by=resolver,
        )
        if session is not None:
            try:
                session.interrupt_manager.resolve(resume_decision)
            except InterruptNotFoundError as exc:
                raise CodeGuardianError(
                    ErrorCode.FILE_NOT_FOUND,
                    str(exc),
                    details={"run_id": run_id, "interrupt_id": interrupt_id},
                ) from exc
            except ValueError as exc:
                raise RpcWireError(INVALID_PARAMS_CODE, str(exc)) from exc
        rejected = decision in {"reject", "decline", "abort"}
        if rejected:
            if self._orchestrator is not None:
                with contextlib.suppress(CodeGuardianError):
                    await self._orchestrator.resume_interrupt(
                        run_id,
                        resolution_payload,
                        interrupt_id=interrupt_id,
                        resolved_by=resolver,
                        resume_execution=False,
                    )
                token = self._orchestrator.get_cancellation_token(run_id)
                if token is not None:
                    token.set(f"interrupt {interrupt_id} rejected")
            if (
                session is not None
                and session.task is not None
                and not session.task.done()
            ):
                session.task.cancel()
            self._update_run_row_status(run_id, "stopped")
            if session is not None:
                await self.publish_projection_update(
                    replace(
                        session.projection,
                        seq=session.projection.seq + 1,
                        status="stopped",
                        pending_interrupt=None,
                        updated_at=_now_iso(),
                    )
                )
        elif self._orchestrator is not None:
            answer = str(resolution_payload.get("answer", "")).strip()
            if answer:
                self._append_directive_answer(run_id, answer)
            if session is None:
                proj = self._resolve_projection(run_id)
                if proj is None:
                    raise CodeGuardianError(
                        ErrorCode.FILE_NOT_FOUND,
                        f"Run {run_id!r} was not found",
                        details={"run_id": run_id},
                    )
                session = _ActiveRunSession(
                    run_id=run_id,
                    config=self._run_config_from_row(run_id),
                    projection=proj,
                    cost_ledger=CostLedger(run_id=run_id),
                )
                self._sessions[run_id] = session
            if self._factory is not None:
                self._factory.register(
                    run_id, session.config, cost_ledger=session.cost_ledger
                )
            session.task = asyncio.create_task(
                self._resume_after_interrupt(
                    session, interrupt_id, resolution_payload, resolver
                )
            )
        return {
            "interrupt_id": interrupt_id,
            "status": "resolved",
            "action_id": f"act-{uuid.uuid4().hex[:12]}",
            "replayed": False,
        }

    async def verify_audit(
        self,
        *,
        run_id: str | None = None,
        audit_path: str | None = None,
    ) -> dict[str, Any]:
        """Handle ``audit.verify`` by recomputing payload and entry hashes.

        Verification recomputes both hashes for every entry using the same
        canonical JSON encoding as the Rust ``codeguardian-audit`` crate, so a
        tampered payload with intact recorded hashes is always detected.
        """
        self._touch_activity()
        if self._audit_verifier is not None:
            raw = self._audit_verifier(run_id=run_id, audit_path=audit_path)
            resolved = raw if not asyncio.iscoroutine(raw) else await raw
            return dict(to_json_compatible(resolved))
        target_file = self._resolve_audit_file(run_id, audit_path)
        if target_file is None:
            if run_id is not None:
                return {
                    "valid": False,
                    "entries_checked": 0,
                    "head_hash": "GENESIS",
                    "reason": f"no audit log found for run {run_id!r}",
                }
            return {"valid": True, "entries_checked": 0, "head_hash": "GENESIS"}
        expected_prev = "GENESIS"
        head_hash = "GENESIS"
        entries_checked = 0
        for line_no, line in enumerate(
            target_file.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                return {
                    "valid": False,
                    "entries_checked": entries_checked,
                    "head_hash": head_hash,
                    "broken_at": line_no,
                    "reason": "invalid JSON record",
                }
            payload = record.get("payload", {})
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            payload_hash = hashlib.sha256(canonical).hexdigest()
            if payload_hash != str(record.get("payload_hash", "")):
                return {
                    "valid": False,
                    "entries_checked": entries_checked,
                    "head_hash": head_hash,
                    "broken_at": line_no,
                    "reason": "payload hash mismatch",
                }
            if str(record.get("prev_hash", "")) != expected_prev:
                return {
                    "valid": False,
                    "entries_checked": entries_checked,
                    "head_hash": head_hash,
                    "broken_at": line_no,
                    "reason": "prev hash mismatch",
                }
            entry_hash = hashlib.sha256(
                (expected_prev + payload_hash).encode("utf-8")
            ).hexdigest()
            if entry_hash != str(record.get("entry_hash", "")):
                return {
                    "valid": False,
                    "entries_checked": entries_checked,
                    "head_hash": head_hash,
                    "broken_at": line_no,
                    "reason": "entry hash mismatch",
                }
            expected_prev = entry_hash
            head_hash = entry_hash
            entries_checked += 1
        return {
            "valid": True,
            "entries_checked": entries_checked,
            "head_hash": head_hash,
        }

    async def list_skills(
        self,
        *,
        state: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Handle ``skill.list`` through the skill library facade."""
        self._touch_activity()
        if self._skill_library is None:
            return {"skills": []}
        records = self._skill_library.list_skills()
        if state:
            records = [r for r in records if str(r.get("state", "")) == state]
        return {"skills": [to_json_compatible(r) for r in records[:limit]]}

    async def show_skill(self, *, name: str) -> dict[str, Any]:
        """Handle ``skill.show`` with provenance and negative-knowledge history."""
        self._touch_activity()
        record = (
            self._skill_library.get_skill(name)
            if self._skill_library is not None
            else None
        )
        if record is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Skill {name!r} was not found",
                details={"skill": name},
            )
        result: dict[str, Any] = {
            "skill": to_json_compatible(record),
            "negative_records": [],
        }
        if self._store is not None:
            provenance = self._store.query(
                "SELECT * FROM skill_provenance WHERE skill_name = ? LIMIT 1", (name,)
            )
            if provenance:
                result["provenance"] = dict(provenance[0])
            negatives = self._store.query(
                "SELECT * FROM negative_knowledge WHERE skill_name = ? "
                "ORDER BY last_seen DESC",
                (name,),
            )
            result["negative_records"] = [dict(row) for row in negatives]
        return result

    async def promote_skill(
        self,
        *,
        name: str,
        target_state: str | None = None,
    ) -> dict[str, Any]:
        """Handle ``skill.promote`` through the governor's legal transition map."""
        self._touch_activity()
        if self._skill_governor is None or self._skill_library is None:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED, "skill governor is not wired"
            )
        if self._skill_library.get_skill(name) is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Skill {name!r} was not found",
                details={"skill": name},
            )
        resolved_state = target_state or "trial"
        promoted = self._skill_governor.transition(name, resolved_state)
        if not promoted:
            raise CodeGuardianError(
                ErrorCode.STORAGE_SCHEMA_INVALID,
                f"skill {name!r} cannot transition to {resolved_state!r}; "
                "legal path is draft -> trial -> active -> stable -> retired",
                details={"skill": name, "target_state": resolved_state},
            )
        return {"name": name, "state": resolved_state, "promoted": True}

    async def retire_skill(
        self,
        *,
        name: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Handle ``skill.retire`` through the governor."""
        self._touch_activity()
        if self._skill_governor is None or self._skill_library is None:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED, "skill governor is not wired"
            )
        if self._skill_library.get_skill(name) is None:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Skill {name!r} was not found",
                details={"skill": name},
            )
        retired = self._skill_governor.retire(name, reason=reason or "operator_retired")
        return {"name": name, "state": "retired", "retired": bool(retired)}

    async def list_rejected_skills(self, *, limit: int = 100) -> dict[str, Any]:
        """Handle ``skill.rejected`` from the admission audit log."""
        self._touch_activity()
        if self._store is None:
            return {"entries": []}
        rows = self._store.query(
            "SELECT * FROM skill_admission_log WHERE accepted = 0 "
            "ORDER BY attempted_at DESC LIMIT ?",
            (limit,),
        )
        return {"entries": [dict(row) for row in rows]}

    async def get_skill_graph(self, *, root: str | None = None) -> dict[str, Any]:
        """Handle ``skill.graph`` from the store-backed skill graph accessor."""
        self._touch_activity()
        if self._skill_graph is None:
            return {"nodes": [], "edges": []}
        nodes = [to_json_compatible(n) for n in self._skill_graph.nodes()]
        edges = [to_json_compatible(e) for e in self._skill_graph.edges()]
        if root is not None:
            connected = {root}
            frontier = [root]
            while frontier:
                current = frontier.pop()
                for edge in edges:
                    src = str(edge.get("src", ""))
                    dst = str(edge.get("dst", ""))
                    if src == current and dst not in connected:
                        connected.add(dst)
                        frontier.append(dst)
                    if dst == current and src not in connected:
                        connected.add(src)
                        frontier.append(src)
            nodes = [n for n in nodes if str(n.get("node_id", "")) in connected]
            edges = [
                e
                for e in edges
                if str(e.get("src", "")) in connected
                and str(e.get("dst", "")) in connected
            ]
        return {"nodes": nodes, "edges": edges}

    async def dispatch_config(
        self,
        *,
        action: str = "show",
        repo: str | None = None,
        force: bool = False,
        reveal_secrets: bool = False,
        key: str | None = None,
        value: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Handle ``config.dispatch`` over the core TOML configuration and OS keychain."""
        self._touch_activity()
        import tomllib

        try:
            import tomli_w
        except ModuleNotFoundError as exc:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED,
                "TOML writer dependency 'tomli-w' is not installed in the daemon interpreter",
                details={
                    "module": "tomli_w",
                    "interpreter": sys.executable,
                },
            ) from exc

        del repo
        cfg_path = Path(
            os.environ.get("CODEGUARDIAN_CONFIG") or (self._home / "config.toml")
        ).expanduser()

        def _load_raw() -> dict[str, Any]:
            if cfg_path.is_file():
                return tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            return {}

        def _write_raw(doc: dict[str, Any]) -> None:
            validate(doc)
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(tomli_w.dumps(doc), encoding="utf-8")

        if action == "init":
            if cfg_path.exists() and not force:
                return {"ok": True, "created": False, "path": str(cfg_path)}
            _write_raw(
                {
                    "general": {"mode": "legacy", "sandbox_backend": "auto"},
                    "storage": {"database": str(self._db_path)},
                }
            )
            return {"ok": True, "created": True, "path": str(cfg_path)}
        if action == "show":
            cfg = load_config()
            doc = asdict(cfg) if is_dataclass(cfg) else {}
            return {
                "ok": True,
                "config": doc if reveal_secrets else redact(doc),
                "loaded_from": [str(cfg_path)] if cfg_path.is_file() else [],
            }
        if action == "get":
            if not key:
                raise CodeGuardianError(
                    ErrorCode.CONFIG_INVALID, "Parameter 'key' is required"
                )
            cfg = load_config()
            cur: Any = asdict(cfg) if is_dataclass(cfg) else {}
            for part in key.split("."):
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                else:
                    raise CodeGuardianError(
                        ErrorCode.FILE_NOT_FOUND, f"Key {key!r} not found"
                    )
            return {"ok": True, "key": key, "value": to_json_compatible(cur)}
        if action == "set":
            if not key or value is None:
                raise CodeGuardianError(
                    ErrorCode.CONFIG_INVALID, "Parameters 'key' and 'value' required"
                )
            doc = _load_raw()
            parts = key.split(".")
            node = doc
            for part in parts[:-1]:
                if not isinstance(node.get(part), dict):
                    node[part] = {}
                node = node[part]
            low = value.strip().lower()
            parsed: Any = value
            if low == "true":
                parsed = True
            elif low == "false":
                parsed = False
            else:
                with contextlib.suppress(ValueError):
                    parsed = float(value) if "." in value else int(value)
            node[parts[-1]] = parsed
            _write_raw(doc)
            return {"ok": True, "path": str(cfg_path), "key": key, "value": parsed}
        if action == "set-key":
            provider = str(kwargs.get("provider") or key or "").strip()
            secret = str(kwargs.get("api_key") or value or "").strip()
            if not provider or not secret:
                raise CodeGuardianError(
                    ErrorCode.CONFIG_INVALID,
                    "Parameters 'provider' and 'api_key' required",
                )
            set_api_key(provider, secret)
            return {"ok": True, "provider": provider, "stored": True}
        if action == "doctor":
            checks: list[dict[str, Any]] = [
                {
                    "component": "python-runtime",
                    "status": "pass" if sys.version_info >= (3, 12) else "fail",
                    "detail": f"Python {sys.version_info.major}.{sys.version_info.minor}",
                },
                {
                    "component": "sqlite-db",
                    "status": "pass",
                    "detail": str(self._db_path),
                },
            ]
            accounts = await self.dispatch_account(action="health")
            for row in accounts.get("accounts", []):
                state = str(row.get("status") or "unknown")
                if state == "valid":
                    verdict = "pass"
                elif state in ("absent", "unchecked"):
                    verdict = "warn"
                else:
                    verdict = "fail"
                checks.append(
                    {
                        "component": f"provider:{row.get('provider')}",
                        "status": verdict,
                        "detail": str(row.get("detail") or state),
                    }
                )
            sandbox_detail = "unavailable"
            sandbox_ok = False
            try:
                from codeguardian.core.sandbox.backend_selector import select_backend

                sandbox_detail = select_backend(load_config())
                sandbox_ok = True
            except CodeGuardianError as exc:
                sandbox_detail = exc.message
            checks.append(
                {
                    "component": "sandbox-backend",
                    "status": "pass" if sandbox_ok else "warn",
                    "detail": sandbox_detail,
                }
            )
            checks.append(
                {
                    "component": "bubblewrap-binary",
                    "status": "pass" if shutil.which("bwrap") else "warn",
                    "detail": shutil.which("bwrap") or "bwrap not on PATH",
                }
            )
            return {
                "ok": all(c["status"] != "fail" for c in checks),
                "checks": checks,
            }
        raise CodeGuardianError(
            ErrorCode.CONFIG_INVALID, f"Unsupported config action: {action!r}"
        )

    async def dispatch_account(
        self,
        *,
        action: str = "health",
        provider: str | None = None,
        probe: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Handle ``account.dispatch`` with zero-token credential probing.

        Validity is established through the real provider adapter, so the
        report describes the credential a run will actually use. Balance is
        read only where the provider publishes an endpoint; elsewhere the
        row carries an explicit reason rather than a fabricated zero.
        """
        self._touch_activity()
        del kwargs
        if action != "health":
            raise CodeGuardianError(
                ErrorCode.CONFIG_INVALID,
                f"Unsupported account action: {action!r}",
            )
        from codeguardian.core.providers.account import probe_all_accounts

        gate = os.environ.get("CODEGUARDIAN_ACCOUNT_PROBE", "").strip().lower()
        effective_probe = bool(probe) and gate not in ("0", "false", "off", "no")
        names = (provider,) if provider else None
        rows = await probe_all_accounts(probe=effective_probe, providers=names)
        accounts = [row.to_dict() for row in rows]
        return {
            "ok": all(row["status"] != "invalid" for row in accounts),
            "probed": effective_probe,
            "accounts": accounts,
        }

    async def _mcp_live(self) -> Any:
        """Return the cached live client, building it on first use."""
        if self._mcp_client is None:
            self._mcp_client = self._build_mcp_client()
        return self._mcp_client

    def _mcp_catalog(self) -> Any:
        """Return the tool catalog over the daemon's own SQLite store.

        Catalog reads and relevance selection are local operations: they
        touch no server and open no session. They therefore work while
        ``[mcp] enabled`` is false, which is what lets an operator inspect
        what was admitted without turning external egress on.
        """
        from codeguardian.core.mcp.catalog import ToolCatalog

        if self._store is None:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                "the MCP tool catalog requires the daemon's SQLite store",
            )
        return ToolCatalog(self._store, strict=load_config().mcp.quarantine_strict)

    def _build_mcp_client(self) -> Any:
        """Assemble the live MCP client. Requires ``[mcp] enabled``.

        Only ``admit``, ``call``, and an explicit ``refresh`` reach a
        server, so only those paths pay this gate.
        """
        from codeguardian.core.mcp.client import (
            ClientPolicy,
            MCPClientImpl,
            servers_from_config,
        )
        from codeguardian.core.mcp.quarantine import QuarantinePolicy
        from codeguardian.core.mcp.session_pool import SessionPool

        mcp = load_config().mcp
        if not mcp.enabled:
            raise CodeGuardianError(
                ErrorCode.CONFIG_INVALID,
                "MCP is disabled; set [mcp] enabled = true to reach external servers",
            )
        catalog = self._mcp_catalog()
        return MCPClientImpl(
            servers=servers_from_config(mcp),
            catalog=catalog,
            pool=SessionPool(
                max_sessions=mcp.max_sessions,
                idle_timeout_s=mcp.idle_timeout_s,
            ),
            policy=ClientPolicy(
                quarantine=QuarantinePolicy(
                    max_bytes=mcp.quarantine_max_bytes,
                    strict=mcp.quarantine_strict,
                ),
                reverify_after_s=mcp.reverify_after_s,
            ),
            audit_writer=lambda entry: append_audit_entry(self._home, entry),
        )

    async def _mcp_live(self) -> Any:
        """Return the cached live client, building it on first use."""
        if self._mcp_client is None:
            self._mcp_client = self._build_mcp_client()
        return self._mcp_client

    async def dispatch_mcp(
        self,
        *,
        action: str = "servers",
        server: str | None = None,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        query: str | None = None,
        limit: int | None = None,
        refresh: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Handle ``mcp.dispatch`` with a local/live split.

        Local, no egress, works while MCP is disabled:
          ``servers``  configured server table
          ``health``   pooled session state (empty when no client exists)
          ``tools``    admitted catalog entries, or a bounded selection
                       when ``query`` is supplied

        Live, requires ``[mcp] enabled``:
          ``admit``    re-discover a server and re-run admission
          ``call``     execute an admitted tool inside the egress scope
          ``tools`` with ``refresh=True``

        A failure is never fabricated into a success. An unconfigured
        server, an unadmitted tool, and a refused egress target each raise
        a typed error; a quarantined payload returns ``is_error``.
        """
        self._touch_activity()
        del kwargs

        if action == "servers":
            from codeguardian.core.mcp.client import servers_from_config

            mcp = load_config().mcp
            configs = servers_from_config(mcp)
            return {
                "ok": True,
                "enabled": mcp.enabled,
                "servers": [
                    {
                        "name": name,
                        "transport": config.transport,
                        "enabled": config.enabled,
                        "endpoint": config.url or config.command,
                        "allowed_hosts": sorted(config.allowed_hosts),
                    }
                    for name, config in sorted(configs.items())
                ],
            }

        if action == "health":
            sessions = (
                [item.to_dict() for item in self._mcp_client.pool.health_all()]
                if self._mcp_client is not None
                else []
            )
            return {"ok": True, "sessions": sessions}

        if action == "tools":
            if query:
                from codeguardian.core.mcp.selection import (
                    SelectionPolicy,
                    ToolSelector,
                )

                mcp = load_config().mcp
                selector = ToolSelector(
                    self._mcp_catalog(),
                    health=(
                        self._mcp_client.pool.health
                        if self._mcp_client is not None
                        else None
                    ),
                    policy=SelectionPolicy(
                        max_tools=mcp.max_tools_in_context,
                        token_budget=mcp.selection_token_budget,
                        reranker_enabled=mcp.selection_reranker_enabled,
                        embedding_enabled=mcp.selection_embedding_enabled,
                    ),
                )
                bundle = await selector.select(query, server=server, limit=limit)
                return {
                    "ok": True,
                    "selected": [
                        {
                            "name": item.name,
                            "score": item.score,
                            "reason": item.reason,
                            "body": item.body,
                            "token_count": item.token_count,
                        }
                        for item in bundle.items
                    ],
                    "truncated": bundle.truncated,
                    "total_tokens": bundle.total_tokens,
                    "stages_run": list(bundle.stages_run),
                    "fallback_used": bundle.fallback_used,
                }
            if refresh:
                if not server:
                    raise CodeGuardianError(
                        ErrorCode.CONFIG_INVALID,
                        "Parameter 'server' is required when refresh is true",
                    )
                client = await self._mcp_live()
                descriptors = await client.discover_tools(server)
                return {
                    "ok": True,
                    "refreshed": True,
                    "tools": [
                        {
                            "name": item.name,
                            "description": item.description,
                            "input_schema": item.input_schema,
                        }
                        for item in descriptors
                    ],
                }
            catalog = self._mcp_catalog()
            entries = (
                catalog.list_admitted(server) if server else catalog.list_admitted()
            )
            return {
                "ok": True,
                "refreshed": False,
                "tools": [entry.to_dict() for entry in entries],
            }

        if action == "admit":
            if not server:
                raise CodeGuardianError(
                    ErrorCode.CONFIG_INVALID, "Parameter 'server' is required"
                )
            client = await self._mcp_live()
            outcomes = await client.admit(server)
            return {
                "ok": all(item.admitted for item in outcomes),
                "server": server,
                "decisions": [item.to_dict() for item in outcomes],
            }

        if action == "call":
            if not server or not tool:
                raise CodeGuardianError(
                    ErrorCode.CONFIG_INVALID,
                    "Parameters 'server' and 'tool' are required",
                )
            client = await self._mcp_live()
            outcome = await client.call_tool_detailed(
                server, tool, dict(arguments or {})
            )
            return {"ok": not outcome.is_error, **outcome.to_dict()}

        raise CodeGuardianError(
            ErrorCode.CONFIG_INVALID, f"Unsupported mcp action: {action!r}"
        )

    async def execute_idempotent(
        self,
        *,
        idempotency_key: str,
        operation: str,
        run_id: str | None,
        request_hash: str,
        action: Callable[[], Awaitable[dict[str, Any]]],
    ) -> tuple[dict[str, Any], bool]:
        """Execute a mutating command once per key, replaying durable outcomes.

        The router's canonical ``request_hash`` is stored verbatim as the
        request fingerprint, so replay and conflict detection remain correct
        across daemon restarts.
        """
        if self._query_service is not None:
            existing = self._query_service.lookup_command(idempotency_key)
            if existing is not None:
                if (
                    existing.command_name != operation
                    or existing.request_fingerprint != request_hash
                ):
                    raise RpcWireError(
                        IDEMPOTENCY_CONFLICT_CODE,
                        f"Idempotency key {idempotency_key!r} conflicts with a prior payload",
                    )
                return dict(to_json_compatible(existing.response)), True
        else:
            memory = self._memory_idempotency.get(idempotency_key)
            if memory is not None:
                saved_hash, saved_response = memory
                if saved_hash != request_hash:
                    raise RpcWireError(
                        IDEMPOTENCY_CONFLICT_CODE,
                        f"Idempotency key {idempotency_key!r} conflicts with a prior payload",
                    )
                return dict(saved_response), True
        result = await action()
        normalized = dict(to_json_compatible(result))
        if self._store is not None:
            self._store.write_idempotency_key(
                idempotency_key=idempotency_key,
                operation=operation,
                request_hash=request_hash,
                response=normalized,
                run_id=run_id,
                action_id=str(normalized.get("action_id", "")) or None,
                status="completed",
            )
        else:
            self._memory_idempotency[idempotency_key] = (request_hash, dict(normalized))
        return normalized, False

    def _resolve_projection(self, run_id: str) -> RunProjection | None:
        """Resolve a ``RunProjection`` from active sessions first, then the query service."""
        session = self._sessions.get(run_id)
        if session is not None:
            return session.projection
        if self._query_service is not None:
            try:
                return self._query_service.get_run_projection(run_id)
            except Exception:
                return None
        return None

    def _resolve_activity_events(
        self,
        *,
        run_id: str,
        since_event_id: int,
    ) -> list[ActivityEvent]:
        """Resolve ordered ``ActivityEvent`` entries strictly after ``since_event_id``."""
        session = self._sessions.get(run_id)
        if session is not None and session.events:
            return [ev for ev in session.events if ev.event_id > since_event_id]
        if self._query_service is not None:
            try:
                return list(
                    self._query_service.get_activity_events(
                        run_id, since_event_id=since_event_id
                    )
                )
            except Exception as exc:
                logger.debug("activity replay failed: %s", exc)
        return []

    def _insert_run_row(
        self,
        *,
        run_id: str,
        repo: str,
        target: str,
        directive: str,
        mode: str,
        verify: bool,
        started_at: str,
    ) -> Path:
        """Persist the repos and runs rows using the migration-001 schema.

        The artifact directory layout matches the orchestrator's own
        ``artifact_root / repo_id / runs / run_id`` computation so the engine's
        INSERT OR IGNORE observes the pre-created row.
        """
        repo_id = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:16]
        artifact_dir = self._home / "artifacts" / "repos" / repo_id / "runs" / run_id
        artifact_dir.mkdir(parents=True, exist_ok=True)
        if self._store is not None:
            self._store.execute(
                "INSERT OR IGNORE INTO repos (repo_id, url, provider, last_seen_at) "
                "VALUES (?, ?, 'local', ?)",
                (repo_id, repo, started_at),
            )
            self._store.execute(
                """
                INSERT OR IGNORE INTO runs (
                    run_id, repo_id, commit_hash, target_path, mode, directive,
                    started_at, status, artifact_dir, verification_enabled
                ) VALUES (?, ?, 'HEAD', ?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    run_id,
                    repo_id,
                    target,
                    mode,
                    directive,
                    started_at,
                    str(artifact_dir),
                    1 if verify else 0,
                ),
            )
        return artifact_dir

    def _append_run_audit(
        self,
        *,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> str | None:
        """Append a run-lifecycle entry to the canonical hash-chained audit log."""
        try:
            return append_audit_entry(
                self._home,
                {
                    "run_id": run_id,
                    "phase": "output",
                    "agent": "orchestrator",
                    "result": {"status": "success", "event": event_type, **payload},
                },
            )
        except Exception as exc:
            logger.warning("audit append failed for run %s: %s", run_id, exc)
            return None

    def _update_run_row_status(self, run_id: str, status: str) -> None:
        """Synchronize the runs table using its permitted status vocabulary."""
        if self._store is None:
            return
        mapped = _RUNS_TABLE_STATUS.get(status, "stopped")
        try:
            self._store.execute(
                "UPDATE runs SET status = ? WHERE run_id = ?", (mapped, run_id)
            )
        except CodeGuardianError as exc:
            logger.debug("runs status update failed: %s", exc)

    def _run_config_from_row(self, run_id: str) -> RunConfig:
        """Reconstruct a RunConfig from the persisted runs row for resume."""
        if self._store is None:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED, "no SQLite store attached"
            )
        rows = self._store.query(
            "SELECT r.target_path, r.directive, r.mode, r.verification_enabled, "
            "repos.url AS url FROM runs r JOIN repos ON repos.repo_id = r.repo_id "
            "WHERE r.run_id = ? LIMIT 1",
            (run_id,),
        )
        if not rows:
            raise CodeGuardianError(
                ErrorCode.FILE_NOT_FOUND,
                f"Run {run_id!r} was not found",
                details={"run_id": run_id},
            )
        row = rows[0]
        mode = str(row["mode"] or "legacy")
        return RunConfig(
            url=str(row["url"]),
            target=str(row["target_path"] or ""),
            directive=str(row["directive"] or ""),
            mode=mode if mode in ("legacy", "greenfield") else "legacy",  # type: ignore[arg-type]
            verify=bool(row["verification_enabled"]),
            apply=False,
        )

    def _append_directive_answer(self, run_id: str, answer: str) -> None:
        """Append a clarification answer to the run directive before replay."""
        if self._store is None or not answer:
            return
        with contextlib.suppress(CodeGuardianError):
            self._store.execute(
                "UPDATE runs SET directive = TRIM(directive || ' ' || ?) "
                "WHERE run_id = ?",
                (answer, run_id),
            )

    def _merge_resolved_clarification(self, run_id: str) -> None:
        """Fold a previously resolved clarification answer into the run directive."""
        if self._store is None:
            return
        try:
            checkpoint = read_checkpoint(self._store, run_id)
        except CodeGuardianError:
            return
        interrupt = checkpoint.pending_interrupt if checkpoint is not None else None
        if interrupt is not None and interrupt.resolved and interrupt.resolution:
            answer = str(interrupt.resolution.get("answer", "")).strip()
            if answer:
                self._append_directive_answer(run_id, answer)

    async def _execute_run_task(self, *, session: _ActiveRunSession) -> None:
        """Execute the run through the orchestrator and publish honest terminal state."""
        self._append_run_audit(
            run_id=session.run_id,
            event_type="run_started",
            payload={
                "target": session.config.target,
                "directive": session.config.directive,
                "mode": session.config.mode,
            },
        )
        loop = asyncio.get_running_loop()
        observer = _RunObserverBridge(self, session, loop)
        try:
            if self._run_executor is not None:
                await self._run_executor(session=session, daemon=self)
                return
            if self._orchestrator is None:
                raise CodeGuardianError(
                    ErrorCode.SYS_NOT_IMPLEMENTED,
                    "no orchestrator wired; build the daemon via build_default_daemon()",
                )
            result = await asyncio.to_thread(
                self._invoke_orchestrator, session, observer, loop
            )
            status = {
                "success": "completed",
                "failure": "failed",
                "paused": "paused",
                "stopped": "stopped",
            }.get(result.status, "failed")
            final_proj = observer.last_projection or session.projection
            error = final_proj.error
            if status == "failed" and error is None and result.error:
                error = {
                    "error_code": ErrorCode.SYS_INTERNAL.value,
                    "category": "system",
                    "message": result.error,
                    "suggested_action": suggested_action_of(ErrorCode.SYS_INTERNAL),
                    "recoverable": False,
                }
            await self._publish_terminal_projection(
                session,
                status,
                projection=final_proj,
                error=error,
                cost_ledger=session.cost_ledger,
            )
        except RunInterrupted:
            # The interrupt bridge already published the interrupted projection.
            self._update_run_row_status(session.run_id, "interrupted")
            return
        except asyncio.CancelledError:
            await self._publish_terminal_projection(session, "stopped")
        except Exception as exc:
            typed = exc if isinstance(exc, CodeGuardianError) else translate(exc)
            await self._publish_terminal_projection(
                session,
                "failed",
                error={
                    "error_code": typed.code.value,
                    "category": typed.category.value,
                    "message": typed.message,
                    "suggested_action": typed.suggested_action,
                    "recoverable": typed.recoverable,
                },
                mark_active_failed=True,
            )
        finally:
            if self._factory is not None:
                self._factory.finish(session.run_id)

    async def _resume_task(self, session: _ActiveRunSession) -> None:
        """Resume a run from its latest checkpoint in a background task."""
        loop = asyncio.get_running_loop()
        observer = _RunObserverBridge(self, session, loop)
        try:
            result = await asyncio.to_thread(
                self._invoke_orchestrator, session, observer, loop, resume=True
            )
            status = {
                "success": "completed",
                "failure": "failed",
                "paused": "paused",
                "stopped": "stopped",
            }.get(result.status, "failed")
            await self._publish_terminal_projection(
                session,
                status,
                projection=observer.last_projection,
                cost_ledger=session.cost_ledger,
            )
        except RunInterrupted:
            self._update_run_row_status(session.run_id, "interrupted")
            return
        except asyncio.CancelledError:
            await self._publish_terminal_projection(session, "stopped")
        except Exception as exc:
            typed = exc if isinstance(exc, CodeGuardianError) else translate(exc)
            await self._publish_terminal_projection(
                session,
                "failed",
                error={
                    "error_code": typed.code.value,
                    "category": typed.category.value,
                    "message": typed.message,
                    "suggested_action": typed.suggested_action,
                    "recoverable": typed.recoverable,
                },
                mark_active_failed=True,
            )
        finally:
            if self._factory is not None:
                self._factory.finish(session.run_id)

    async def _retry_task(
        self,
        session: _ActiveRunSession,
        checkpoint_id: str,
        slot: str,
        mode: str,
        feedback: str | None,
    ) -> None:
        """Replay a rewound checkpoint through the orchestrator's retry entrypoint."""
        try:
            result = await self._orchestrator.retry_checkpoint(
                session.run_id,
                checkpoint_id=checkpoint_id,
                slot_name=slot,
                mode=mode,
                operator_guidance=feedback,
            )
            status = {
                "success": "completed",
                "failure": "failed",
                "paused": "paused",
                "stopped": "stopped",
            }.get(result.status, "failed")
            await self._publish_terminal_projection(
                session, status, cost_ledger=session.cost_ledger
            )
        except asyncio.CancelledError:
            await self._publish_terminal_projection(session, "stopped")
        except Exception as exc:
            typed = exc if isinstance(exc, CodeGuardianError) else translate(exc)
            await self._publish_terminal_projection(
                session,
                "failed",
                error={
                    "error_code": typed.code.value,
                    "category": typed.category.value,
                    "message": typed.message,
                    "suggested_action": typed.suggested_action,
                    "recoverable": typed.recoverable,
                },
            )
        finally:
            if self._factory is not None:
                self._factory.finish(session.run_id)

    async def _resume_after_interrupt(
        self,
        session: _ActiveRunSession,
        interrupt_id: str,
        payload: dict[str, Any],
        resolved_by: str,
    ) -> None:
        """Resolve the checkpoint interrupt and replay the run from its boundary."""
        try:
            result = await self._orchestrator.resume_interrupt(
                session.run_id,
                payload,
                interrupt_id=interrupt_id,
                resolved_by=resolved_by,
            )
            status = {
                "success": "completed",
                "failure": "failed",
                "paused": "paused",
                "stopped": "stopped",
            }.get(result.status, "failed")
            await self._publish_terminal_projection(
                session, status, cost_ledger=session.cost_ledger
            )
        except RunInterrupted:
            self._update_run_row_status(session.run_id, "interrupted")
            return
        except asyncio.CancelledError:
            await self._publish_terminal_projection(session, "stopped")
        except Exception as exc:
            typed = exc if isinstance(exc, CodeGuardianError) else translate(exc)
            await self._publish_terminal_projection(
                session,
                "failed",
                error={
                    "error_code": typed.code.value,
                    "category": typed.category.value,
                    "message": typed.message,
                    "suggested_action": typed.suggested_action,
                    "recoverable": typed.recoverable,
                },
            )
        finally:
            if self._factory is not None:
                self._factory.finish(session.run_id)

    def _invoke_orchestrator(
        self,
        session: _ActiveRunSession,
        observer: Any,
        loop: asyncio.AbstractEventLoop,
        *,
        resume: bool = False,
    ) -> Any:
        """Run the orchestrator inside the store, cost, and interrupt contexts.

        Executes on a worker thread; the daemon event loop is captured by the
        caller so interrupt and telemetry callbacks can be scheduled onto it.
        """
        bridge = RunInterruptBridge(
            manager=session.interrupt_manager,
            store=self._store,
            loop=loop,
            publish=self.publish_pending_interrupt,
        )
        with (
            active_store(self._store),
            bind_cost_ledger(session.cost_ledger),
            bind_interrupt_bridge(bridge),
        ):
            if resume:
                return self._orchestrator.resume(session.run_id)
            return self._orchestrator.run(
                session.config, run_id=session.run_id, observer=observer
            )

    async def _publish_terminal_projection(
        self,
        session: _ActiveRunSession,
        status: str,
        *,
        projection: RunProjection | None = None,
        error: dict[str, Any] | None = None,
        cost_ledger: CostLedger | None = None,
        mark_active_failed: bool = False,
    ) -> None:
        """Persist and broadcast a terminal projection with honest slot states."""
        base = projection or session.projection
        slots = base.slots
        if mark_active_failed:
            slots = tuple(
                replace(
                    s,
                    status="failed",
                    finished_at=_now_iso(),
                    error_code=(error or {}).get("error_code"),
                    suggested_action=(error or {}).get("suggested_action"),
                )
                if s.status == "running"
                else s
                for s in slots
            )
        cost = cost_ledger.to_projection() if cost_ledger is not None else base.cost
        final = replace(
            base,
            seq=base.seq + 1,
            status=status,  # type: ignore[arg-type]
            active_slot=None,
            slots=slots,
            cost=cost,
            error=error if error is not None else base.error,
            updated_at=_now_iso(),
        )
        session.projection = final
        if self._query_service is not None:
            try:
                self._query_service.persist_projection(
                    final,
                    cost_entries=cost_ledger.entries if cost_ledger is not None else (),
                )
            except Exception as exc:
                logger.debug("terminal persistence failed: %s", exc)
        self._update_run_row_status(session.run_id, status)
        self._append_run_audit(
            run_id=session.run_id,
            event_type=f"run_{status}",
            payload={"status": status},
        )
        await self.broadcaster.publish_projection(session.run_id, final)

    def _resolve_audit_file(
        self, run_id: str | None, audit_path: str | None
    ) -> Path | None:
        """Resolve the canonical audit log path for a run or explicit file."""
        if audit_path is not None:
            target = Path(audit_path)
            if not target.is_file():
                raise CodeGuardianError(
                    ErrorCode.FILE_NOT_FOUND,
                    f"Audit log file {audit_path!r} does not exist",
                    details={"audit_path": audit_path},
                )
            return target
        runs_dir = self._home / "runs"
        if run_id is not None:
            target = runs_dir / run_id / "audit.jsonl"
            return target if target.is_file() else None
        if runs_dir.is_dir():
            logs = sorted(
                runs_dir.glob("*/audit.jsonl"),
                key=lambda f: f.stat().st_mtime,
                reverse=True,
            )
            if logs:
                return logs[0]
        return None

    async def _bind_listener(self) -> asyncio.AbstractServer:
        """Bind the TCP listener on the configured port with optional ephemeral fallback."""
        try:
            return await asyncio.start_server(
                self._handle_tcp_client,
                host=self.config.host,
                port=self.config.port,
            )
        except OSError:
            if not self.config.fallback_to_ephemeral or self.config.port == 0:
                raise
            return await asyncio.start_server(
                self._handle_tcp_client,
                host=self.config.host,
                port=0,
            )

    def _write_lockfile(self, info: DaemonLockInfo) -> None:
        """Atomically persist ``daemon.json`` with restrictive ``0600`` permissions.

        Refuses to overwrite a lockfile owned by another live process so a
        second daemon can never hijack discovery from the running writer.
        """
        existing = read_daemon_lockfile(self._lockfile_path)
        if (
            existing is not None
            and existing.pid != info.pid
            and is_process_alive(existing.pid)
        ):
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                f"refusing to overwrite daemon lockfile owned by live pid {existing.pid}",
                details={
                    "lockfile": str(self._lockfile_path),
                    "owner_pid": existing.pid,
                },
            )
        tmp_path = self._lockfile_path.with_suffix(f".{os.getpid()}.tmp")
        payload = json.dumps(info.to_dict(), indent=2) + "\n"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, self._lockfile_path)
        with contextlib.suppress(OSError):
            os.chmod(self._lockfile_path, 0o600)

    def _remove_lockfile_if_owned(self) -> None:
        """Remove ``daemon.json`` only if it was written by this process."""
        existing = read_daemon_lockfile(self._lockfile_path)
        if existing is not None and existing.pid == os.getpid():
            with contextlib.suppress(OSError):
                self._lockfile_path.unlink()

    def _touch_activity(self) -> None:
        """Record the monotonic activity timestamp for idle retention tracking."""
        with contextlib.suppress(RuntimeError):
            self._last_activity_mono = asyncio.get_running_loop().time()

    async def _idle_watchdog(self) -> None:
        """Shut down an auto-spawned daemon once idle with zero runs and zero clients."""
        check_interval = min(1.0, max(0.05, self.config.idle_timeout_s / 4.0))
        while not self._stopping.is_set():
            await asyncio.sleep(check_interval)
            if self.active_run_ids() or self.broadcaster.client_count > 0:
                self._touch_activity()
                continue
            now_mono = asyncio.get_running_loop().time()
            if (now_mono - self._last_activity_mono) >= self.config.idle_timeout_s:
                self._stopping.set()
                asyncio.create_task(self.stop())
                return

    async def _handle_tcp_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Perform HTTP WebSocket upgrade validation and run the JSON-RPC frame loop."""
        client_id = f"ws-{uuid.uuid4().hex[:10]}"
        sink: _BuiltinWebSocketSink | None = None
        try:
            request_line_bytes = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not request_line_bytes:
                return
            request_line = request_line_bytes.decode("latin-1").strip()
            parts = request_line.split(" ")
            if len(parts) < 2 or parts[0].upper() != "GET":
                await self._write_http_error(writer, 405, "Method Not Allowed")
                return
            parsed_url = urlsplit(parts[1])
            if parsed_url.path not in {"/rpc", "/"}:
                await self._write_http_error(writer, 404, "Not Found")
                return
            headers: dict[str, str] = {}
            while True:
                line_bytes = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not line_bytes or line_bytes in {b"\r\n", b"\n"}:
                    break
                line = line_bytes.decode("latin-1").strip()
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            origin = headers.get("origin")
            if not is_allowed_origin(origin):
                await self._write_http_error(writer, 403, "Forbidden Origin")
                return
            supplied_token = self._extract_token(headers, parsed_url.query)
            if supplied_token is None or not hmac.compare_digest(
                supplied_token, self._token
            ):
                await self._write_http_error(writer, 401, "Unauthorized")
                return
            ws_key = headers.get("sec-websocket-key")
            upgrade_hdr = headers.get("upgrade", "").lower()
            if upgrade_hdr != "websocket" or not ws_key:
                await self._write_http_error(writer, 400, "Bad Request")
                return
            accept_digest = hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
            accept_token = base64.b64encode(accept_digest).decode("ascii")
            handshake = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept_token}\r\n"
                "\r\n"
            )
            writer.write(handshake.encode("ascii"))
            await writer.drain()
            sink = _BuiltinWebSocketSink(client_id=client_id, writer=writer)
            self.broadcaster.register_client(sink)
            self._touch_activity()
            await self._read_websocket_frames(reader, sink)
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
            return
        finally:
            self.broadcaster.unregister_client(client_id)
            if sink is not None:
                await sink.close()
            elif not writer.is_closing():
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def _read_websocket_frames(
        self,
        reader: asyncio.StreamReader,
        sink: _BuiltinWebSocketSink,
    ) -> None:
        """Read RFC 6455 client frames, reassemble fragments, and dispatch JSON-RPC."""
        fragment_buffer = bytearray()
        fragment_opcode: int | None = None
        while not self._stopping.is_set():
            head = await reader.readexactly(2)
            fin = (head[0] & 0x80) != 0
            opcode = head[0] & 0x0F
            masked = (head[1] & 0x80) != 0
            length = head[1] & 0x7F
            if length == 126:
                ext = await reader.readexactly(2)
                length = struct.unpack("!H", ext)[0]
            elif length == 127:
                ext = await reader.readexactly(8)
                length = struct.unpack("!Q", ext)[0]
            if length > 16 * 1024 * 1024:
                await sink.close(code=1009, reason="Frame exceeds 16 MiB limit")
                return
            mask_key = await reader.readexactly(4) if masked else b""
            raw_payload = await reader.readexactly(length) if length > 0 else b""
            if masked and raw_payload:
                payload = bytes(
                    b ^ mask_key[idx % 4] for idx, b in enumerate(raw_payload)
                )
            else:
                payload = raw_payload
            if opcode == 0x8:
                await sink.close(code=1000, reason="Client closed")
                return
            if opcode == 0x9:
                await sink.send_pong(payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in {0x1, 0x2}:
                if not fin:
                    fragment_opcode = opcode
                    fragment_buffer = bytearray(payload)
                    continue
                message_bytes = payload
            elif opcode == 0x0 and fragment_opcode is not None:
                fragment_buffer.extend(payload)
                if not fin:
                    continue
                message_bytes = bytes(fragment_buffer)
                fragment_buffer.clear()
                fragment_opcode = None
            else:
                await sink.close(code=1002, reason="Unsupported frame opcode")
                return
            self._touch_activity()
            try:
                text = message_bytes.decode("utf-8")
            except UnicodeDecodeError:
                await sink.close(code=1007, reason="Invalid UTF-8 text frame")
                return
            reply = await self.router.dispatch_raw(
                text,
                runtime=self,
                client_id=sink.client_id,
            )
            if reply is not None:
                await sink.send_text(reply)

    @staticmethod
    def _extract_token(headers: Mapping[str, str], query: str) -> str | None:
        """Extract the bearer token from the Authorization header or ``?token=`` query."""
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
            if token:
                return token
        if query:
            qs = parse_qs(query, keep_blank_values=False)
            tokens = qs.get("token")
            if tokens and tokens[0].strip():
                return tokens[0].strip()
        return None

    @staticmethod
    async def _write_http_error(
        writer: asyncio.StreamWriter,
        status_code: int,
        reason: str,
    ) -> None:
        """Write a minimal HTTP error response before closing a rejected upgrade socket."""
        body = f"{status_code} {reason}\n".encode("ascii")
        response = (
            f"HTTP/1.1 {status_code} {reason}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii") + body
        with contextlib.suppress(Exception):
            writer.write(response)
            await writer.drain()
        writer.close()
        await writer.wait_closed()


class _RunObserverBridge:
    """Forwards engine projections and activity into the daemon's read model.

    The loop invokes ``on_delta`` and ``on_activity`` automatically when the
    observer exposes them, so live projections, activity cursors, and cost
    telemetry reach subscribers without polling. Slot artifacts are persisted
    here so resume reconstruction receives the same typed outputs. All
    callbacks execute on the orchestrator worker thread; broadcasts are
    scheduled onto the captured daemon event loop.
    """

    def __init__(
        self,
        daemon: DaemonServer,
        session: _ActiveRunSession,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._daemon = daemon
        self._session = session
        self._loop = loop
        self.last_projection: RunProjection | None = None

    def __call__(self, slot_name: str, execution: Any, context: Any) -> None:
        if self._daemon._factory is not None and getattr(execution, "ok", False):
            self._daemon._factory.persist_slot(
                self._session.run_id, slot_name, getattr(execution, "output", None)
            )

    def on_delta(self, delta: Any, projection: RunProjection) -> None:
        ledger = self._session.cost_ledger
        if ledger is not None and ledger.settled_call_count > 0:
            projection = replace(projection, cost=ledger.to_projection())
        self.last_projection = projection
        self._session.projection = projection
        if self._daemon._query_service is not None:
            try:
                self._daemon._query_service.persist_projection(
                    projection,
                    cost_entries=ledger.entries if ledger is not None else (),
                )
            except Exception as exc:
                logger.debug("delta persistence failed: %s", exc)
        asyncio.run_coroutine_threadsafe(
            self._daemon.broadcaster.publish_projection(projection.run_id, projection),
            self._loop,
        )

    def on_activity(self, event: ActivityEvent) -> None:
        self._session.events.append(event)
        if self._daemon._query_service is not None:
            try:
                self._daemon._query_service.record_activity_event(event)
            except Exception as exc:
                logger.debug("activity persistence failed: %s", exc)
        asyncio.run_coroutine_threadsafe(
            self._daemon.broadcaster.publish_activity(event.run_id, event),
            self._loop,
        )


def configure_daemon_logging(level: str = "INFO") -> None:
    """Configure structured daemon logging onto stderr."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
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
    root.setLevel(numeric_level)


def _valid_port(raw: str) -> int:
    """Argparse type validator for TCP ports (0 allows an ephemeral bind)."""
    try:
        port = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid port number: {raw!r}") from exc
    if not (0 <= port <= 65535):
        raise argparse.ArgumentTypeError(
            f"port must be between 0 and 65535, got {port}"
        )
    return port


def build_arg_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for ``python -m codeguardian.cli.daemon``."""
    parser = argparse.ArgumentParser(
        prog="codeguardian-daemon",
        description="Headless single-writer WebSocket JSON-RPC 2.0 daemon for CodeGuardian.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("CODEGUARDIAN_DAEMON_HOST", DEFAULT_DAEMON_HOST),
        help=f"Bind host interface (default: {DEFAULT_DAEMON_HOST}).",
    )
    parser.add_argument(
        "--port",
        type=_valid_port,
        default=int(
            os.environ.get("CODEGUARDIAN_DAEMON_PORT", str(DEFAULT_DAEMON_PORT))
        ),
        help=f"Bind TCP port (default: {DEFAULT_DAEMON_PORT}).",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Target repository root path (default: current working directory).",
    )
    parser.add_argument(
        "--lockfile",
        type=Path,
        default=None,
        help="Path to daemon discovery lockfile (default: ~/.codeguardian/daemon.json).",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="Path to SQLite WAL database (default: ~/.codeguardian/codeguardian.db).",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("CODEGUARDIAN_DAEMON_TOKEN"),
        help="Explicit bearer authentication token (default: auto-generated 256-bit hex).",
    )
    parser.add_argument(
        "--auto-spawned",
        action="store_true",
        default=False,
        help="Enable idle watchdog shutdown when zero runs and zero clients remain.",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=DEFAULT_IDLE_TIMEOUT_S,
        help=f"Idle timeout in seconds when --auto-spawned is set (default: {DEFAULT_IDLE_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--coalesce-window",
        type=float,
        default=PROJECTION_COALESCE_WINDOW_S,
        help=f"Projection coalescing window in seconds (default: {PROJECTION_COALESCE_WINDOW_S}).",
    )
    ephemeral_group = parser.add_mutually_exclusive_group()
    ephemeral_group.add_argument(
        "--no-ephemeral-fallback",
        action="store_true",
        default=False,
        help="Fail immediately if --port is already bound (default behavior).",
    )
    ephemeral_group.add_argument(
        "--allow-ephemeral-fallback",
        action="store_true",
        default=False,
        help="Opt in to binding port 0 when --port is already bound.",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("CODEGUARDIAN_LOG_LEVEL", "INFO").upper(),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Daemon log verbosity level (default: INFO).",
    )
    return parser


def config_from_args(args: argparse.Namespace) -> DaemonConfig:
    """Translate parsed CLI arguments into an immutable ``DaemonConfig``."""
    repo_root = (
        args.repo.expanduser().resolve()
        if args.repo is not None
        else Path.cwd().resolve()
    )
    lockfile_path = args.lockfile.expanduser() if args.lockfile is not None else None
    db_path = args.db_path.expanduser() if args.db_path is not None else None
    return DaemonConfig(
        host=str(args.host),
        port=int(args.port),
        fallback_to_ephemeral=(
            bool(args.allow_ephemeral_fallback) and not bool(args.no_ephemeral_fallback)
        ),
        lockfile_path=lockfile_path,
        db_path=db_path,
        repo_root=repo_root,
        token=str(args.token) if args.token else None,
        auto_spawned=bool(args.auto_spawned),
        idle_timeout_s=float(args.idle_timeout),
        coalesce_window_s=float(args.coalesce_window),
    )


def build_default_daemon(config: DaemonConfig) -> DaemonServer:
    """Assemble a fully wired DaemonServer from the explicit composition root."""
    bundle = build_engine(config)
    return DaemonServer(
        config=config,
        router=bundle.router,
        store=bundle.store,
        query_service=bundle.query_service,
        orchestrator=bundle.orchestrator,
        skill_library=bundle.skill_library,
        skill_governor=bundle.skill_governor,
        skill_graph=bundle.skill_graph,
        factory=bundle.factory,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for launching the headless CodeGuardian daemon."""
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    configure_daemon_logging(args.log_level)
    config = config_from_args(args)
    daemon = build_default_daemon(config)
    try:
        asyncio.run(daemon.serve_forever())
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logger.critical("Daemon fatal startup/runtime error: %s", exc, exc_info=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
