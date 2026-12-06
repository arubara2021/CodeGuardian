"""The curated MCP tool surface: ten tools, not twenty-four.

An MCP host is a model, not an operator with a terminal. Mirroring every
RPC method would hand it a flat catalogue it cannot choose from well —
the same selection collapse the client-side cap exists to prevent. This
module exposes the smallest set that lets a host observe a run, read its
evidence, and (only with an explicit grant) drive one.

**Read tools** are always registered. They observe: list runs, read a
projection, fetch a bounded diff, list skills, verify the audit chain,
and probe credential health. None changes state.

**Mutating tools** are registered only when the operator grants them.
They start, resume, pause, and resolve interrupts. The facade refuses
them independently, so a grant is checked at registration *and* at call.

``blast`` is deliberately absent. The daemon exposes no blast RPC —
blast radius is computed by the native Rust engine — and reaching it
from here would require a second engine, which the facade forbids.

**Schemas come from type hints.** Each tool is a typed async callable;
``derive_schema`` reads its signature and annotations. No JSON Schema is
hand-written. The SDK independently generates the wire schema from the
same hints, and the block probe compares the two so a divergence is
caught rather than assumed away.
"""

from __future__ import annotations

import inspect
import types
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Union, get_args, get_origin, get_type_hints

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.interfaces.tool import ActionKind, Sensitivity, ToolDescriptor

from .server_facade import DaemonFacade

__all__ = ["ToolBinding", "build_tools", "derive_schema"]

_JSON_SCALARS: dict[Any, str] = {
    str: "string",
    int: "integer",
    bool: "boolean",
    float: "number",
}


def _scalar_schema(annotation: Any) -> dict[str, Any]:
    """Return the JSON Schema fragment for one supported annotation."""
    origin = get_origin(annotation)
    if origin is Union or origin is types.UnionType:
        args = get_args(annotation)
        concrete = [arg for arg in args if arg is not type(None)]
        nullable = len(concrete) != len(args)
        base = _scalar_schema(concrete[0]) if concrete else {"type": "string"}
        if nullable:
            return {"type": [base["type"], "null"]}
        return base
    resolved = _JSON_SCALARS.get(annotation)
    if resolved is None:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"unsupported MCP tool parameter annotation {annotation!r}; "
            "only str, int, float, bool, and their optional forms are exposed",
            details={"annotation": repr(annotation)},
        )
    return {"type": resolved}


def derive_schema(fn: Callable[..., Any]) -> dict[str, object]:
    """Build an input schema from a callable's type hints.

    Parameters whose name begins with ``_`` are internal bindings, not
    tool inputs, and are excluded. A parameter without a default is
    required. ``additionalProperties`` is false so a host cannot smuggle
    an unexpected argument into an RPC payload.
    """
    hints = get_type_hints(fn)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, parameter in inspect.signature(fn).parameters.items():
        if name.startswith("_"):
            continue
        if parameter.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        properties[name] = _scalar_schema(hints.get(name, str))
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
    schema: dict[str, object] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


@dataclass(frozen=True, slots=True)
class ToolBinding:
    """One registered tool: its descriptor, its callable, its posture."""

    descriptor: ToolDescriptor
    handler: Callable[..., Awaitable[dict[str, Any]]]
    rpc_method: str
    action_kind: ActionKind
    sensitivity: Sensitivity
    mutating: bool

    @property
    def name(self) -> str:
        """Return the tool name a host addresses."""
        return self.descriptor.name


def _binding(
    handler: Callable[..., Awaitable[dict[str, Any]]],
    *,
    name: str,
    description: str,
    rpc_method: str,
    action_kind: ActionKind,
    sensitivity: Sensitivity = "low",
    mutating: bool = False,
) -> ToolBinding:
    """Derive a descriptor from ``handler`` and pair it with its posture."""
    return ToolBinding(
        descriptor=ToolDescriptor(
            name=name,
            description=description,
            input_schema=derive_schema(handler),
            output_schema={"type": "object"},
        ),
        handler=handler,
        rpc_method=rpc_method,
        action_kind=action_kind,
        sensitivity=sensitivity,
        mutating=mutating,
    )


def build_tools(
    facade: DaemonFacade, *, allow_mutating: bool = False
) -> tuple[ToolBinding, ...]:
    """Build the curated tool set bound to ``facade``.

    Read tools are always present. Mutating tools appear only when
    ``allow_mutating`` is true, and the facade re-checks the grant on
    every call so a stale binding cannot bypass it.
    """

    async def codeguardian_runs(
        status: str | None = None, limit: int = 20
    ) -> dict[str, Any]:
        return await facade.invoke("run.list", {"status": status, "limit": limit})

    async def codeguardian_state(run_id: str) -> dict[str, Any]:
        return await facade.invoke("run.projection", {"run_id": run_id})

    async def codeguardian_diff(run_id: str, max_lines: int = 40) -> dict[str, Any]:
        return await facade.invoke(
            "run.diff_excerpt", {"run_id": run_id, "max_lines": max_lines}
        )

    async def codeguardian_skills(
        state: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        return await facade.invoke("skill.list", {"state": state, "limit": limit})

    async def codeguardian_audit_verify(
        run_id: str | None = None,
    ) -> dict[str, Any]:
        return await facade.invoke("audit.verify", {"run_id": run_id})

    async def codeguardian_credentials(
        provider: str | None = None, probe: bool = False
    ) -> dict[str, Any]:
        return await facade.invoke(
            "account.dispatch",
            {"action": "health", "provider": provider, "probe": probe},
        )

    bindings: list[ToolBinding] = [
        _binding(
            codeguardian_runs,
            name="codeguardian_runs",
            description=(
                "List recent CodeGuardian runs, newest first. Optionally filter "
                "by status (running, completed, failed, paused, stopped)."
            ),
            rpc_method="run.list",
            action_kind="read",
        ),
        _binding(
            codeguardian_state,
            name="codeguardian_state",
            description=(
                "Read one run's full projection: slot states, progress, cost "
                "telemetry, pending interrupt, and terminal error if any."
            ),
            rpc_method="run.projection",
            action_kind="read",
        ),
        _binding(
            codeguardian_diff,
            name="codeguardian_diff",
            description=(
                "Fetch a bounded unified-diff excerpt for a run. The response "
                "reports truncation rather than silently clipping the patch."
            ),
            rpc_method="run.diff_excerpt",
            action_kind="read",
        ),
        _binding(
            codeguardian_skills,
            name="codeguardian_skills",
            description=(
                "List procedural skills by lifecycle state (draft, trial, "
                "active, stable, retired)."
            ),
            rpc_method="skill.list",
            action_kind="read",
        ),
        _binding(
            codeguardian_audit_verify,
            name="codeguardian_audit_verify",
            description=(
                "Recompute the SHA-256 hash chain of a run's audit log. "
                "Returns the entry count and the chain tip, or the first "
                "broken link."
            ),
            rpc_method="audit.verify",
            action_kind="read",
            sensitivity="medium",
        ),
        _binding(
            codeguardian_credentials,
            name="codeguardian_credentials",
            description=(
                "Report which model providers have a usable credential. "
                "Offline by default; probe=true performs a zero-token "
                "catalogue request and reports valid, invalid, or absent."
            ),
            rpc_method="account.dispatch",
            action_kind="read",
            sensitivity="medium",
        ),
    ]

    if not allow_mutating:
        return tuple(bindings)

    async def codeguardian_run(
        target: str,
        directive: str,
        repo: str | None = None,
        budget_usd: float | None = None,
        verify: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "target": target,
            "directive": directive,
            "verify": verify,
            "apply": False,
        }
        if repo is not None:
            params["repo"] = repo
        if budget_usd is not None:
            params["budget_usd"] = budget_usd
        return await facade.invoke("run.start", params)

    async def codeguardian_resume(run_id: str) -> dict[str, Any]:
        return await facade.invoke("run.resume", {"run_id": run_id})

    async def codeguardian_pause(
        run_id: str, reason: str | None = None
    ) -> dict[str, Any]:
        return await facade.invoke("run.pause", {"run_id": run_id, "reason": reason})

    async def codeguardian_resolve_interrupt(
        run_id: str, interrupt_id: str, decision: str, answer: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"answer": answer} if answer is not None else {}
        return await facade.invoke(
            "interrupt.resolve",
            {
                "run_id": run_id,
                "interrupt_id": interrupt_id,
                "decision": decision,
                "payload": payload,
                "decided_by": "mcp_host",
            },
        )

    bindings.extend(
        [
            _binding(
                codeguardian_run,
                name="codeguardian_run",
                description=(
                    "Start an analysis run against a file or file:symbol target. "
                    "Returns immediately with a run identifier; poll "
                    "codeguardian_state for progress. Never applies a patch."
                ),
                rpc_method="run.start",
                action_kind="write",
                sensitivity="high",
                mutating=True,
            ),
            _binding(
                codeguardian_resume,
                name="codeguardian_resume",
                description="Resume a paused run from its latest checkpoint.",
                rpc_method="run.resume",
                action_kind="write",
                sensitivity="high",
                mutating=True,
            ),
            _binding(
                codeguardian_pause,
                name="codeguardian_pause",
                description="Request a pause of an active run.",
                rpc_method="run.pause",
                action_kind="write",
                sensitivity="high",
                mutating=True,
            ),
            _binding(
                codeguardian_resolve_interrupt,
                name="codeguardian_resolve_interrupt",
                description=(
                    "Resolve a pending operator gate. decision is one of the "
                    "option ids the interrupt advertises; answer carries a "
                    "clarification note when the gate requests input."
                ),
                rpc_method="interrupt.resolve",
                action_kind="write",
                sensitivity="high",
                mutating=True,
            ),
        ]
    )
    return tuple(bindings)
