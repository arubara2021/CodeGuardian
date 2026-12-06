"""Bounded, health-checked MCP session lifecycle.

The failure this prevents is the common adapter pattern of opening a new
client session per tool invocation. For a stdio server that is a process
spawn per call; for an HTTP server it is a handshake per call. Both are
invisible in a demo and expensive in a run.

The invariant: at most one live session per configured server, bounded by
``max_sessions``, reused until it fails or goes idle, and closed
deterministically on shutdown.

Two limits are recorded rather than hidden.

**Loop affinity.** An SDK session owns anyio cancel scopes and a task
group. Reusing one from a different event loop corrupts it in ways that
surface much later. The pool binds to the loop that first used it and
refuses a call from another loop with a typed error. Crossing that
boundary needs a dedicated owner task, which is the agent-wiring item.

**Serialization.** One session per server means calls to the same server
serialize on a lock. That is the correct trade for a bounded pool: the
alternative is a per-server session ring, which multiplies subprocesses
for a throughput this workload does not need.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Self

from codeguardian.core.errors import CodeGuardianError, ErrorCode

from .transports import open_session
from .types import ServerConfig, SessionHealth, SessionState

__all__ = ["SessionPool"]

_INITIAL_BACKOFF_S = 0.25
_MAX_BACKOFF_S = 10.0
_DEGRADE_AFTER = 3

SessionFactory = Callable[[ServerConfig], Any]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _backoff_seconds(failures: int) -> float:
    """Return the capped exponential delay after ``failures`` failures."""
    if failures <= 0:
        return 0.0
    shift = min(failures - 1, 6)
    return min(_INITIAL_BACKOFF_S * (2**shift), _MAX_BACKOFF_S)


@dataclass(slots=True)
class _Entry:
    """One live session and the bookkeeping that owns it."""

    stack: Any
    session: Any
    opened_at: str
    last_used: float
    in_use: bool = False


@dataclass(slots=True)
class _Failure:
    """Failure history that outlives an evicted session."""

    consecutive: int = 0
    last_error: str = ""
    retry_after: float = 0.0
    state: SessionState = "cold"
    opened_at: str = ""
    last_used_iso: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class SessionPool:
    """Reuse one session per server, with health, backoff, and eviction.

    Args:
        max_sessions: Hard cap on simultaneously open sessions.
        idle_timeout_s: Close a session unused for this long.
        session_factory: Overridable for tests. Defaults to the real
            transport opener; a fake factory lets the lifecycle be
            exercised without a server or a network.
    """

    def __init__(
        self,
        *,
        max_sessions: int = 4,
        idle_timeout_s: float = 300.0,
        session_factory: SessionFactory | None = None,
    ) -> None:
        if max_sessions < 1:
            raise ValueError("max_sessions must be >= 1")
        if idle_timeout_s <= 0:
            raise ValueError("idle_timeout_s must be positive")
        self._max_sessions = max_sessions
        self._idle_timeout_s = idle_timeout_s
        self._factory: SessionFactory = session_factory or open_session
        self._entries: dict[str, _Entry] = {}
        self._failures: dict[str, _Failure] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def _assert_loop(self) -> asyncio.AbstractEventLoop:
        """Bind to the first event loop seen and refuse any other."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                "SessionPool requires a running event loop",
            ) from exc
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                "SessionPool is bound to a different event loop; an MCP "
                "session cannot be shared across loops",
            )
        return loop

    def health(self, server: str) -> SessionHealth:
        """Return the observable state for ``server``."""
        record = self._failures.get(server)
        entry = self._entries.get(server)
        if record is None:
            return SessionHealth(server=server, state="cold")
        # Precedence: an open session is live; a server past the failure
        # threshold is degraded; only a sub-threshold failure inside its
        # retry window is a transient backoff. Reporting a degraded server
        # as "backoff" would hide a broken endpoint behind a timing label.
        state: SessionState = record.state
        if entry is not None:
            state = "live"
        elif record.consecutive >= _DEGRADE_AFTER:
            state = "degraded"
        elif record.consecutive > 0 and time.monotonic() < record.retry_after:
            state = "backoff"
        remaining = max(0.0, record.retry_after - time.monotonic())
        return SessionHealth(
            server=server,
            state=state,
            consecutive_failures=record.consecutive,
            last_error=record.last_error,
            last_used=record.last_used_iso,
            opened_at=record.opened_at,
            next_attempt_in_ms=int(remaining * 1000),
        )

    def health_all(self) -> tuple[SessionHealth, ...]:
        """Return health for every server the pool has seen, sorted."""
        return tuple(self.health(name) for name in sorted(self._failures))

    def _lock_for(self, server: str) -> asyncio.Lock:
        lock = self._locks.get(server)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[server] = lock
        return lock

    async def _close_entry(self, server: str) -> None:
        """Close and forget one live session, ignoring a close failure."""
        entry = self._entries.pop(server, None)
        if entry is None:
            return
        with contextlib.suppress(Exception):
            await entry.stack.aclose()

    async def evict_idle(self) -> tuple[str, ...]:
        """Close every session unused past the idle window."""
        now = time.monotonic()
        stale = [
            name
            for name, entry in self._entries.items()
            if not entry.in_use and now - entry.last_used >= self._idle_timeout_s
        ]
        for name in stale:
            await self._close_entry(name)
            record = self._failures.get(name)
            if record is not None and record.consecutive == 0:
                record.state = "cold"
        return tuple(sorted(stale))

    async def _make_room(self, server: str) -> None:
        """Ensure a slot exists for ``server``, evicting the idlest if needed."""
        if server in self._entries or len(self._entries) < self._max_sessions:
            return
        await self.evict_idle()
        if len(self._entries) < self._max_sessions:
            return
        idle = [
            (entry.last_used, name)
            for name, entry in self._entries.items()
            if not entry.in_use
        ]
        if idle:
            idle.sort()
            await self._close_entry(idle[0][1])
            return
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"all {self._max_sessions} MCP sessions are in use; "
            "raise max_sessions or reduce concurrency",
            details={"in_use": sorted(self._entries)},
        )

    @asynccontextmanager
    async def acquire(self, config: ServerConfig) -> AsyncIterator[Any]:
        """Yield a live session for ``config``, opening or reusing as needed.

        The server's lock is held for the duration of the block, so a
        caller cannot observe a session another caller is mid-call on.
        A failure inside the block closes the session and arms backoff;
        the exception propagates unchanged.
        """
        if self._closed:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                "SessionPool is closed",
            )
        if not config.enabled:
            raise CodeGuardianError(
                ErrorCode.CONFIG_INVALID,
                f"MCP server {config.name!r} is disabled",
            )
        self._assert_loop()
        record = self._failures.setdefault(config.name, _Failure())
        now = time.monotonic()
        if record.consecutive and now < record.retry_after:
            raise CodeGuardianError(
                ErrorCode.NET_UNREACHABLE,
                f"MCP server {config.name!r} is backing off after "
                f"{record.consecutive} failure(s): {record.last_error}",
                details={
                    "server": config.name,
                    "retry_in_ms": int((record.retry_after - now) * 1000),
                },
            )
        async with self._lock_for(config.name):
            await self.evict_idle()
            entry = self._entries.get(config.name)
            if entry is None:
                await self._make_room(config.name)
                entry = await self._open(config, record)
            entry.in_use = True
            try:
                yield entry.session
            except Exception as exc:
                entry.in_use = False
                await self._close_entry(config.name)
                self._record_failure(record, exc)
                raise
            else:
                entry.in_use = False
                entry.last_used = time.monotonic()
                record.consecutive = 0
                record.last_error = ""
                record.retry_after = 0.0
                record.state = "live"
                record.last_used_iso = _now_iso()

    async def _open(self, config: ServerConfig, record: _Failure) -> _Entry:
        """Open one session, recording failure state on any error."""
        from contextlib import AsyncExitStack

        stack = AsyncExitStack()
        try:
            session = await stack.enter_async_context(self._factory(config))
        except Exception as exc:
            with contextlib.suppress(Exception):
                await stack.aclose()
            self._record_failure(record, exc)
            if isinstance(exc, CodeGuardianError):
                raise
            from .boundary import translate_sdk_error

            raise translate_sdk_error(
                exc, where=f"mcp session {config.name!r}"
            ) from exc
        opened = _now_iso()
        record.opened_at = opened
        record.last_used_iso = opened
        record.state = "live"
        entry = _Entry(
            stack=stack,
            session=session,
            opened_at=opened,
            last_used=time.monotonic(),
        )
        self._entries[config.name] = entry
        return entry

    def _record_failure(self, record: _Failure, exc: BaseException) -> None:
        """Advance the failure counter and arm the next attempt window."""
        record.consecutive += 1
        record.last_error = f"{type(exc).__name__}: {exc}"
        delay = _backoff_seconds(record.consecutive)
        record.retry_after = time.monotonic() + delay
        record.state = "degraded" if record.consecutive >= _DEGRADE_AFTER else "backoff"
        record.last_used_iso = _now_iso()

    async def close(self) -> None:
        """Close every session deterministically and refuse further use."""
        self._closed = True
        for name in sorted(self._entries):
            await self._close_entry(name)
        self._entries.clear()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()
