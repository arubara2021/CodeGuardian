"""Operator gates over MCP without a server-initiated request.

Protocol 2026-07-28 removed server-initiated requests. On a modern
connection ``ctx.elicit()`` raises ``NoBackChannelError`` instead of
reaching the client, so a tool that tries to ask a question mid-call
dead-ends. The SDK's own guidance is to *return* the question rather than
push it.

CodeGuardian already has the right mechanism. ``InterruptManager`` and
the persisted ``PendingInterrupt`` are transport-agnostic: an interrupt
raised by the engine is resolvable from ``cg resume``, the TUI, or
``interrupt.resolve`` — regardless of which surface observed it. This
bridge therefore does three things and no more:

1. **Detect** a pending interrupt in a run projection.
2. **Render** it as a structured tool result naming the interrupt, its
   options, and the exact resolution call.
3. **Optionally wait** for resolution by polling the projection.

It never creates an interrupt of its own. A second interrupt store would
split the record the daemon already owns; resolution goes through
``interrupt.resolve`` so there is one store and one audit chain.

A pending gate is **not** a tool error. The call succeeded and the run is
waiting; reporting ``is_error`` would invite a host to retry a run that
is already in flight.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from codeguardian.core.errors import CodeGuardianError, ErrorCode

from .server_facade import DaemonFacade

__all__ = ["TERMINAL_STATUSES", "InterruptBridge", "InterruptNotice"]

TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "cancelled", "stopped"}
)
"""Run statuses after which no further progress is possible.

``paused`` and ``interrupted`` are deliberately excluded: both are
resumable, and treating them as terminal would strand a run that an
operator can still advance.
"""


def _text(value: Any) -> str:
    return str(value).strip() if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True)
class InterruptNotice:
    """One operator gate, rendered for a host that cannot be asked directly."""

    run_id: str
    interrupt_id: str
    kind: str
    prompt: str
    options: tuple[str, ...]
    default_action: str | None
    resolution_tool: str = "codeguardian_resolve_interrupt"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "awaiting_operator",
            "run_id": self.run_id,
            "interrupt_id": self.interrupt_id,
            "kind": self.kind,
            "prompt": self.prompt,
            "options": list(self.options),
            "default_action": self.default_action,
            "resolve_with": {
                "tool": self.resolution_tool,
                "arguments": {
                    "run_id": self.run_id,
                    "interrupt_id": self.interrupt_id,
                    "decision": "<one of options>",
                },
            },
            "cli_equivalent": (
                f"cg resume {self.run_id} --approve | --reject | --note '<answer>'"
            ),
        }


def _option_ids(raw: Any) -> tuple[str, ...]:
    """Accept plain id strings and the daemon's structured option objects."""
    if not isinstance(raw, (list, tuple)):
        return ()
    ids: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            ids.append(item.strip())
        elif isinstance(item, Mapping):
            identifier = _text(item.get("id"))
            if identifier:
                ids.append(identifier)
    return tuple(ids)


def detect_interrupt(projection: Mapping[str, Any]) -> InterruptNotice | None:
    """Return the pending gate in ``projection``, or ``None``.

    Reads the same ``pending_interrupt`` shape the TUI and CLI consume,
    including the daemon's ``title``/``payload`` spellings, so a gate
    looks identical on every surface.
    """
    raw = projection.get("pending_interrupt")
    if not isinstance(raw, Mapping):
        return None
    interrupt_id = _text(raw.get("interrupt_id")) or _text(raw.get("id"))
    if not interrupt_id:
        return None
    prompt = (
        _text(raw.get("title"))
        or _text(raw.get("prompt"))
        or _text(raw.get("summary"))
        or _text(raw.get("message"))
        or "Operator decision required."
    )
    default_action = _text(raw.get("default_action")) or None
    return InterruptNotice(
        run_id=_text(projection.get("run_id")) or _text(raw.get("run_id")),
        interrupt_id=interrupt_id,
        kind=_text(raw.get("kind")) or "approval",
        prompt=prompt,
        options=_option_ids(raw.get("options")),
        default_action=default_action,
    )


class InterruptBridge:
    """Observe and optionally await operator gates through the daemon.

    Args:
        facade: The one RPC path to the daemon.
        poll_interval_s: Delay between projection reads while waiting.
        wait_timeout_s: Ceiling on a single wait. Zero disables waiting.
    """

    def __init__(
        self,
        facade: DaemonFacade,
        *,
        poll_interval_s: float = 0.5,
        wait_timeout_s: float = 0.0,
    ) -> None:
        if poll_interval_s <= 0:
            raise ValueError("poll_interval_s must be positive")
        if wait_timeout_s < 0:
            raise ValueError("wait_timeout_s must be non-negative")
        self._facade = facade
        self._poll = float(poll_interval_s)
        self._timeout = float(wait_timeout_s)

    async def projection(self, run_id: str) -> dict[str, Any]:
        """Read one run projection through the daemon."""
        envelope = await self._facade.invoke("run.projection", {"run_id": run_id})
        inner = envelope.get("projection")
        return dict(inner) if isinstance(inner, Mapping) else dict(envelope)

    async def annotate(self, run_id: str, result: Mapping[str, Any]) -> dict[str, Any]:
        """Attach an operator-gate notice to a tool result when one is pending.

        A result that already carries a terminal status is returned
        unchanged: a finished run has no gate to advertise.
        """
        payload = dict(result)
        projection = payload.get("projection")
        resolved = (
            projection
            if isinstance(projection, Mapping)
            else await self.projection(run_id)
        )
        notice = detect_interrupt(resolved)
        if notice is None:
            return payload
        payload["operator_gate"] = notice.to_dict()
        return payload

    async def await_resolution(self, run_id: str) -> dict[str, Any]:
        """Poll until the gate clears or the run reaches a terminal status.

        Returns the last projection read. A timeout is not an error: the
        final projection still carries the pending gate, and the caller
        reports it. Raising would suggest the run failed when it is
        merely waiting for a human.

        Raises:
            CodeGuardianError: ``CONFIG_INVALID`` when waiting is disabled.
        """
        if self._timeout <= 0:
            raise CodeGuardianError(
                ErrorCode.CONFIG_INVALID,
                "await_resolution requires a positive wait_timeout_s",
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        latest = await self.projection(run_id)
        while loop.time() < deadline:
            status = _text(latest.get("status"))
            if status in TERMINAL_STATUSES:
                return latest
            if detect_interrupt(latest) is None and status not in (
                "interrupted",
                "paused",
            ):
                return latest
            await asyncio.sleep(self._poll)
            latest = await self.projection(run_id)
        return latest
