"""Untrusted-content screening for external MCP tool traffic.

An MCP tool result is attacker-controlled text on its way into an agent's
prompt. Across 1,312 tests on 45 live servers the poisoned tool was never
executed once — an already-approved tool completed the attack through its
return payload. Admission-time scanning of descriptions is therefore
necessary but not sufficient: **every result is scanned before it is
returned**.

Two boundaries are enforced here.

**Content.** The Phase 12 admission scanner runs over the result text. A
blocking finding produces an error outcome whose ``content`` is empty; the
offending text never reaches a caller that would paste it into a prompt.
The finding travels in ``detail`` and ``scan_reason`` instead.

**Volume.** A result is bounded before it is scanned, because an unbounded
regex sweep over a hostile multi-megabyte payload is itself a denial of
service. Truncation is explicit: the marker is part of the returned text
and ``truncated`` is set, so a caller can never mistake a clipped result
for a complete one.

Every outcome carries a provenance pin naming the server, the tool, the
catalog hash the tool was admitted under, the byte counts, and the scan
verdict. An investigator can reconstruct exactly what entered the prompt.

One trade-off is recorded rather than hidden: the scanner's ``long_line``
warning fires on any single line over 4,000 characters, which a minified
JSON result will trip. Under ``strict=True`` that becomes a block. Strict
mode is off by default for exactly this reason.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from codeguardian.core.skills.security import scan
from codeguardian.core.skills.types import AdmissionVerdict

from .types import ToolCallOutcome, ToolIdentity, description_digest

__all__ = [
    "DEFAULT_MAX_RESULT_BYTES",
    "QuarantinePolicy",
    "admission_text",
    "scan_admission",
    "screen_result",
]

DEFAULT_MAX_RESULT_BYTES = 262_144

_TRUNCATION_MARKER = (
    "\n\n[... truncated by CodeGuardian quarantine: {dropped} of {total} bytes ...]\n"
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class QuarantinePolicy:
    """Bounds and strictness for one screening pass.

    Attributes:
        max_bytes: Hard ceiling on the UTF-8 byte length of a result.
        strict: Promote the scanner's warning findings to blocks. Off by
            default because benign tool output trips ``long_line`` and
            ``external_url`` routinely.
    """

    max_bytes: int = DEFAULT_MAX_RESULT_BYTES
    strict: bool = False

    def __post_init__(self) -> None:
        if self.max_bytes < 1024:
            raise ValueError("QuarantinePolicy.max_bytes must be >= 1024")


def admission_text(
    *,
    name: str,
    description: str,
    input_schema: Any,
    output_schema: Any = None,
) -> str:
    """Return the full text an admission decision must examine.

    Injection markers hide in schema field descriptions and enum values,
    not only in the tool's prose description. The scanner therefore sees
    the name, the description, and both schemas serialized deterministically.
    """
    parts = [name, description]
    for schema in (input_schema, output_schema):
        if schema:
            parts.append(json.dumps(schema, sort_keys=True, ensure_ascii=False))
    return "\n".join(part for part in parts if part)


def scan_admission(text: str, *, strict: bool = False) -> AdmissionVerdict:
    """Scan admission text, optionally promoting warnings to blocks."""
    verdict = scan(text)
    if strict and verdict.accepted and verdict.warning_findings:
        return AdmissionVerdict(
            accepted=False,
            reason=f"strict admission: {len(verdict.warning_findings)} warning(s)",
            blocking_findings=verdict.warning_findings,
            warning_findings=verdict.warning_findings,
            scan_result="block",
        )
    return verdict


def _bound(text: str, max_bytes: int) -> tuple[str, bool, int, int]:
    """Return ``(bounded_text, truncated, kept_bytes, total_bytes)``."""
    raw = text.encode("utf-8")
    total = len(raw)
    if total <= max_bytes:
        return text, False, total, total
    marker = _TRUNCATION_MARKER.format(dropped=total - max_bytes, total=total)
    reserve = len(marker.encode("utf-8"))
    keep = max(0, max_bytes - reserve)
    # errors="ignore" drops a partial codepoint at the cut rather than
    # emitting a replacement character the scanner would flag.
    clipped = raw[:keep].decode("utf-8", errors="ignore")
    return clipped + marker, True, len(clipped.encode("utf-8")), total


def screen_result(
    identity: ToolIdentity,
    text: str,
    *,
    catalog_hash: str = "",
    policy: QuarantinePolicy | None = None,
    duration_ms: int = 0,
) -> ToolCallOutcome:
    """Bound, scan, and pin one tool result before a caller may read it.

    A blocked result returns ``is_error=True`` with empty ``content``. The
    finding is reported in ``detail``; the hostile text is not forwarded.
    """
    resolved = policy or QuarantinePolicy()
    bounded, truncated, kept_bytes, total_bytes = _bound(text, resolved.max_bytes)
    verdict = scan_admission(bounded, strict=resolved.strict)

    provenance: dict[str, Any] = {
        "server": identity.server,
        "tool": identity.tool,
        "qualified": identity.qualified,
        "catalog_hash": catalog_hash,
        "content_hash": description_digest(bounded),
        "scanned_at": _now_iso(),
        "scan_result": verdict.scan_result,
        "bytes_total": total_bytes,
        "bytes_kept": kept_bytes,
        "truncated": truncated,
        "strict": resolved.strict,
    }

    if not verdict.accepted:
        finding = verdict.reason or (
            verdict.blocking_findings[0] if verdict.blocking_findings else "blocked"
        )
        return ToolCallOutcome(
            identity=identity,
            content="",
            is_error=True,
            detail=(
                f"tool result quarantined: {finding}. "
                "The payload was not returned because it carries an "
                "injection, exfiltration, or obfuscation marker."
            ),
            truncated=truncated,
            scan_reason=finding,
            duration_ms=duration_ms,
            provenance=provenance,
        )

    reason = ""
    if truncated:
        reason = f"truncated {total_bytes - kept_bytes} of {total_bytes} bytes"
    elif verdict.warning_findings:
        reason = f"{len(verdict.warning_findings)} warning(s)"

    return ToolCallOutcome(
        identity=identity,
        content=bounded,
        is_error=False,
        detail="",
        truncated=truncated,
        scan_reason=reason,
        duration_ms=duration_ms,
        provenance=provenance,
    )
