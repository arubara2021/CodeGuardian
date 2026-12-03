"""Pause and hierarchical cancellation primitives for the orchestration loop.

The orchestrator needs to stop either an entire run or an individual
phase/phase-group cleanly when the user requests a pause, aborts a
specific verifier, or cancels execution from outside.

``CancellationToken`` is a one-shot signal carrying a reason, an
optional scope name (such as ``"verifier_security"`` or
``"independent_verify"``), and a monotonic generation counter. Tokens
form a strict tree:

- **Run root** (``scope=None``): setting the root cancels the entire run
  and cascades immediately to every phase-group and slot child scope.
- **Phase group** (``token.group_scope("independent_verify")``):
  setting a group scope cancels that group and all slots attached to it,
  while leaving sibling groups and the parent run active.
- **Slot scope** (``token.slot_scope("verifier_security", group="independent_verify")``):
  setting a slot scope cancels only that slot (and any nested child
  scopes), allowing individual phases to stop cleanly with workspace
  rollback while the surrounding run decides how to proceed.

``cancellable`` is an async context manager that checks the token on
entry and exit and optionally restores a ``Snapshot`` (or invokes a
rollback callback) when cancellation interrupts the block.

``wait_with_cancellation`` wraps an awaitable so that a cancellation
request on the given token (or any ancestor in its hierarchy) interrupts
the awaitable rather than the surrounding task. The awaited coroutine's
cleanup runs to completion before ``CancellationRequested`` propagates.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from .workspace_snapshot import RestoreResult, Snapshot

__all__ = [
    "CancellationRequested",
    "CancellationScope",
    "CancellationToken",
    "ScopedCancellationRegistry",
    "cancellable",
    "wait_with_cancellation",
]


T = TypeVar("T")

RollbackCallback = Callable[["CancellationRequested"], Any]


def _group_key(group: str) -> str:
    return f"group:{group}"


def _slot_key(slot_name: str) -> str:
    return f"slot:{slot_name}"


class CancellationRequested(Exception):
    """Raised when a ``CancellationToken`` or one of its ancestors is set.

    This is a control-flow signal, not an error condition. The loop
    catches it and translates it into a clean pause or scoped stop
    rather than an unhandled crash. It is deliberately not a
    ``CodeGuardianError`` because a pause or user-directed stop is not a
    system defect.

    Attributes:
        reason: The reason the token was set, or a default string.
        generation: The token's generation counter at the moment the
            exception was raised.
        scope: The scope name of the token that triggered cancellation
            (for example ``"slot:verifier_security"`` or
            ``"group:independent_verify"``), or ``None`` for the root
            run token.
        rolled_back: Paths restored when a rollback snapshot was bound
            to the cancelled scope.
    """

    def __init__(
        self,
        reason: str,
        generation: int,
        *,
        scope: str | None = None,
        rolled_back: tuple[str, ...] = (),
    ) -> None:
        scope_suffix = f", scope={scope!r}" if scope else ""
        super().__init__(
            f"cancellation requested: {reason} (generation {generation}{scope_suffix})"
        )
        self.reason = reason
        self.generation = generation
        self.scope = scope
        self.rolled_back = rolled_back


class CancellationToken:
    """A one-shot hierarchical pause or cancellation signal.

    A root token is created fresh per run with ``CancellationToken()``.
    Child scopes for phase groups and individual slots are derived via
    ``group_scope(...)`` and ``slot_scope(...)`` (or ``child(...)``).

    Setting a parent token cascades immediately to all existing and
    future descendants. Setting a child token affects only that child
    and its own descendants, leaving parent and sibling tokens unset.
    """

    __slots__ = (
        "_children",
        "_event",
        "_generation",
        "_parent",
        "_reason",
        "_scope",
        "_set_at",
    )

    def __init__(
        self,
        *,
        parent: CancellationToken | None = None,
        scope: str | None = None,
    ) -> None:
        self._event = asyncio.Event()
        self._generation = 0
        self._reason: str | None = None
        self._set_at: datetime | None = None
        self._parent = parent
        self._scope = scope
        self._children: dict[str, CancellationToken] = {}

        if parent is not None and parent.is_set():
            self._reason = parent.reason or "parent scope cancelled"
            self._set_at = parent.set_at or datetime.now(UTC)
            self._generation = max(1, parent.generation)
            self._event.set()

    def set(self, reason: str = "pause requested") -> bool:
        """Set this token and cascade cancellation to all child scopes.

        Idempotent: the first call wins for the reason and timestamp.
        Subsequent calls on an already-set token return ``False``.

        Args:
            reason: A short human-readable reason recorded on the token
                and on the ``CancellationRequested`` exception.

        Returns:
            True when this call transitioned the token to set; False
            when the token was already set.
        """
        if self._event.is_set():
            return False
        self._reason = reason
        self._set_at = datetime.now(UTC)
        self._generation += 1
        self._event.set()
        for child in tuple(self._children.values()):
            child.set(reason)
        return True

    def is_set(self) -> bool:
        """Return True when this token or any ancestor token is set."""
        if self._event.is_set():
            return True
        if self._parent is not None and self._parent.is_set():
            self.set(self._parent.reason or "parent scope cancelled")
            return True
        return False

    async def wait(self) -> None:
        """Await until this token or any ancestor token is set.

        Returns immediately when already set.
        """
        if self.is_set():
            return
        if self._parent is None:
            await self._event.wait()
            return

        own_waiter: asyncio.Task[Any] = asyncio.ensure_future(self._event.wait())
        parent_waiter: asyncio.Task[Any] = asyncio.ensure_future(self._parent.wait())
        try:
            await asyncio.wait(
                {own_waiter, parent_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self._parent.is_set() and not self._event.is_set():
                self.set(self._parent.reason or "parent scope cancelled")
        finally:
            for waiter in (own_waiter, parent_waiter):
                if not waiter.done():
                    waiter.cancel()
                    with suppress(asyncio.CancelledError):
                        await waiter

    def check(self) -> None:
        """Raise ``CancellationRequested`` when this token or an ancestor is set."""
        if self.is_set():
            raise CancellationRequested(
                self._reason or "pause requested",
                self._generation,
                scope=self._effective_scope(),
            )

    def child(self, scope: str, *, fresh: bool = False) -> CancellationToken:
        """Return a named child token scoped beneath this token.

        Args:
            scope: Hierarchical scope identifier.
            fresh: When True, replaces any existing child under ``scope``
                with a new token (useful when retrying a previously
                cancelled slot while keeping the parent run token
                intact).
        """
        existing = self._children.get(scope)
        if existing is not None and not fresh:
            return existing
        token = CancellationToken(parent=self, scope=scope)
        self._children[scope] = token
        return token

    def group_scope(self, group: str, *, fresh: bool = False) -> CancellationToken:
        """Return the child token for a phase group (e.g. ``"independent_verify"``)."""
        return self.child(_group_key(group), fresh=fresh)

    def slot_scope(
        self,
        slot_name: str,
        *,
        group: str | None = None,
        fresh: bool = False,
    ) -> CancellationToken:
        """Return the child token for a specific slot.

        When ``group`` is supplied (and is not ``"default"``), the slot
        token is parented under ``self.group_scope(group)`` so cancelling
        either the group or the slot stops the slot cleanly without
        cancelling the parent run token.
        """
        key = _slot_key(slot_name)
        if group and group != "default":
            parent = self.group_scope(group)
            token = parent.child(key, fresh=fresh)
            self._children[key] = token
            return token
        return self.child(key, fresh=fresh)

    def cancel_group(self, group: str, reason: str | None = None) -> bool:
        """Cancel a phase group and all slots attached to it."""
        target = self.group_scope(group)
        return target.set(reason or f"phase group {group!r} cancelled")

    def cancel_slot(
        self,
        slot_name: str,
        reason: str | None = None,
        *,
        group: str | None = None,
    ) -> bool:
        """Cancel a single slot without cancelling its parent group or run."""
        key = _slot_key(slot_name)
        target = self._children.get(key)
        if target is None:
            target = self.slot_scope(slot_name, group=group)
        return target.set(reason or f"slot {slot_name!r} cancelled")

    def reset_slot(
        self,
        slot_name: str,
        *,
        group: str | None = None,
    ) -> CancellationToken:
        """Replace a slot token with a fresh child token for retry."""
        return self.slot_scope(slot_name, group=group, fresh=True)

    def cancelled_scopes(self) -> tuple[str, ...]:
        """Return the scope names of all currently cancelled tokens in this tree."""
        active: list[str] = []
        if self._event.is_set() and self._scope is not None:
            active.append(self._scope)
        seen: set[int] = set()
        for child in self._children.values():
            if id(child) in seen:
                continue
            seen.add(id(child))
            active.extend(child.cancelled_scopes())
        return tuple(active)

    @property
    def parent(self) -> CancellationToken | None:
        """The parent token in the cancellation hierarchy, or None for root."""
        return self._parent

    @property
    def scope(self) -> str | None:
        """The explicit scope name of this token, or None for root."""
        return self._scope

    @property
    def generation(self) -> int:
        """The number of times this token has been set."""
        return self._generation

    @property
    def reason(self) -> str | None:
        """The reason this token was set, or None when not set."""
        return self._reason

    @property
    def set_at(self) -> datetime | None:
        """The UTC timestamp of the first set, or None when not set."""
        return self._set_at

    def _effective_scope(self) -> str | None:
        """Return the scope that initiated cancellation."""
        if self._parent is not None and self._parent.is_set():
            parent_scope = self._parent._effective_scope()
            if parent_scope is not None:
                return parent_scope
        return self._scope


class ScopedCancellationRegistry:
    """Registry managing slot and group cancellation tokens for a run."""

    def __init__(self, root_token: CancellationToken | None = None) -> None:
        self._root = root_token or CancellationToken()
        self._slots: dict[str, CancellationToken] = {}
        self._slot_groups: dict[str, str] = {}
        self._group_slots: dict[str, list[str]] = {}
        self._reasons: dict[str, str] = {}
        self._run_cancelled = False
        self._run_reason: str | None = None

    @property
    def root_token(self) -> CancellationToken:
        return self._root

    def register_slot(
        self,
        slot_name: str,
        *,
        group: str | None = None,
        fresh: bool = False,
    ) -> CancellationToken:
        """Register a slot token, optionally grouped under ``group``."""
        token = self._root.slot_scope(slot_name, group=group, fresh=fresh)
        self._slots[slot_name] = token
        if group and group != "default":
            self._slot_groups[slot_name] = group
            members = self._group_slots.setdefault(group, [])
            if slot_name not in members:
                members.append(slot_name)
        return token

    def cancel_slot(self, slot_name: str, *, reason: str = "slot cancelled") -> bool:
        """Cancel a single slot without cancelling sibling slots or the run root."""
        token = self._slots.get(slot_name)
        if token is None:
            group = self._slot_groups.get(slot_name)
            token = self.register_slot(slot_name, group=group)
        changed = token.set(reason)
        if changed or slot_name not in self._reasons:
            self._reasons[slot_name] = token.reason or reason
        return changed

    def cancel_group(self, group: str, *, reason: str = "group cancelled") -> list[str]:
        """Cancel all slots registered under ``group`` and return their names."""
        self._root.cancel_group(group, reason)
        cancelled: list[str] = []
        for slot_name in self._group_slots.get(group, ()):
            token = self._slots.get(slot_name)
            if token is not None and token.is_set():
                self._reasons[slot_name] = token.reason or reason
                cancelled.append(slot_name)
        return cancelled

    def cancel_run(self, *, reason: str = "run cancelled") -> None:
        """Cancel the root token and all registered slots."""
        self._run_cancelled = True
        self._run_reason = reason
        self._root.set(reason)
        for slot_name, token in self._slots.items():
            token.set(reason)
            self._reasons[slot_name] = token.reason or reason

    def is_slot_cancelled(self, slot_name: str) -> bool:
        """Return True if ``slot_name`` is cancelled via slot, group, or run."""
        if self._run_cancelled or self._root.is_set():
            return True
        token = self._slots.get(slot_name)
        return bool(token is not None and token.is_set())

    def cancellation_reason(self, slot_name: str) -> str | None:
        """Return the cancellation reason recorded for ``slot_name``."""
        if slot_name in self._reasons:
            return self._reasons[slot_name]
        token = self._slots.get(slot_name)
        if token is not None and token.reason is not None:
            return token.reason
        if self._run_cancelled or self._root.is_set():
            return self._run_reason or self._root.reason
        return None


class CancellationScope:
    """Bound execution scope pairing a ``CancellationToken`` with workspace rollback."""

    __slots__ = ("_on_cancel", "_restore_result", "_snapshot", "_token")

    def __init__(
        self,
        token: CancellationToken,
        *,
        snapshot: Snapshot | None = None,
        on_cancel: RollbackCallback | None = None,
    ) -> None:
        self._token = token
        self._snapshot = snapshot
        self._on_cancel = on_cancel
        self._restore_result: RestoreResult | None = None

    @property
    def token(self) -> CancellationToken:
        """The underlying ``CancellationToken`` for this scope."""
        return self._token

    @property
    def restore_result(self) -> RestoreResult | None:
        """The workspace ``RestoreResult`` if rollback ran on cancellation."""
        return self._restore_result

    def rollback_on_cancel(self, exc: CancellationRequested) -> CancellationRequested:
        """Execute workspace snapshot restoration and callback on cancellation."""
        rolled_back = exc.rolled_back
        if self._snapshot is not None and self._restore_result is None:
            from .workspace_snapshot import restore

            with suppress(Exception):
                result = restore(self._snapshot)
                self._restore_result = result
                rolled_back = result.restored
        enriched = CancellationRequested(
            exc.reason,
            exc.generation,
            scope=exc.scope or self._token.scope,
            rolled_back=rolled_back,
        )
        if self._on_cancel is not None:
            with suppress(Exception):
                self._on_cancel(enriched)
        return enriched


@asynccontextmanager
async def cancellable(
    token: CancellationToken,
    *,
    snapshot: Snapshot | None = None,
    on_cancel: RollbackCallback | None = None,
) -> AsyncIterator[CancellationScope]:
    """Run a block that raises ``CancellationRequested`` when cancelled.

    The token is checked on entry and on exit. When ``snapshot`` or
    ``on_cancel`` is supplied and cancellation occurs, workspace
    rollback runs before ``CancellationRequested`` propagates out of the
    context manager.

    Args:
        token: The token (root, group, or slot) to check.
        snapshot: Optional workspace ``Snapshot`` to restore if the
            scope is cancelled during execution.
        on_cancel: Optional callback invoked with the enriched
            ``CancellationRequested`` after snapshot restoration.

    Yields:
        A ``CancellationScope`` tracking the token and any rollback
        outcome.

    Raises:
        CancellationRequested: On entry when the token is already set,
            or on exit when the token was set during the block.
    """
    scope = CancellationScope(token, snapshot=snapshot, on_cancel=on_cancel)
    try:
        token.check()
    except CancellationRequested as exc:
        raise scope.rollback_on_cancel(exc) from None

    try:
        yield scope
    except CancellationRequested as exc:
        raise scope.rollback_on_cancel(exc) from None
    else:
        try:
            token.check()
        except CancellationRequested as exc:
            raise scope.rollback_on_cancel(exc) from None


async def wait_with_cancellation(
    awaitable: Awaitable[T],
    token: CancellationToken,
) -> T:
    """Await an awaitable, interrupting it when ``token`` or any ancestor is set.

    The awaitable runs in its own task. When the token (or its parent
    group or run root) is set before the task completes, the task is
    cancelled and its cleanup runs to completion before this function
    raises ``CancellationRequested``. When the task completes first, its
    result is returned and the token is ignored.

    Args:
        awaitable: The coroutine or awaitable to run.
        token: The cancellation token (root, group, or slot) to watch.

    Returns:
        The result of ``awaitable`` when it completes before the
        token is set.

    Raises:
        CancellationRequested: When the token is set before the
            awaitable completes. The awaitable's cleanup has already
            run.
        BaseException: When the awaitable raises. The exception is
            propagated unchanged.
    """
    if token.is_set():
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        token.check()

    task: asyncio.Task[T] = asyncio.ensure_future(awaitable)
    cancel_waiter: asyncio.Task[None] = asyncio.ensure_future(token.wait())

    try:
        done, _ = await asyncio.wait(
            {task, cancel_waiter},
            return_when=asyncio.FIRST_COMPLETED,
        )
    except asyncio.CancelledError:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
        raise
    finally:
        if not cancel_waiter.done():
            cancel_waiter.cancel()
            with suppress(asyncio.CancelledError):
                await cancel_waiter

    if task in done:
        return task.result()

    task.cancel()
    with suppress(asyncio.CancelledError, Exception):
        await task
    token.check()
    raise AssertionError(
        "unreachable: token.check() must have raised because the token is set"
    )
