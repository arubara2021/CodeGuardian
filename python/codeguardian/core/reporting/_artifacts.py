"""Bounded, failure-honest reading of run artifacts.

Every reporter reads what the engine already wrote. None re-runs the
engine, and none invents a value an artifact does not carry. When a path
is absent, unreadable, or malformed, the reader returns an explicit
reason instead of an empty structure that would render as a clean result.

Reads are bounded. A diff or an audit log can be megabytes; a report
carries a window plus a truncation flag, never a silent clip.

Key names are read through alias lists because the Python blast artifact
and the Rust blast report use different spellings for the same facts.
An alias miss yields ``None``, which every consumer renders as unknown
rather than zero.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_EXCERPT_LINES",
    "DEFAULT_MAX_BYTES",
    "artifact_path",
    "audit_head",
    "first_present",
    "read_json",
    "read_text_bounded",
]

DEFAULT_MAX_BYTES = 262_144
DEFAULT_EXCERPT_LINES = 40
_AUDIT_TAIL_BYTES = 8_192


def artifact_path(run_result: Any, attribute: str, *artifact_keys: str) -> Path | None:
    """Resolve an artifact path from a typed field or an artifacts mapping.

    Reporters accept any object exposing the path, so they stay decoupled
    from the ``RunResult`` dataclass shape.
    """
    direct = getattr(run_result, attribute, None)
    if isinstance(direct, (str, Path)) and str(direct):
        return Path(direct)
    artifacts = getattr(run_result, "artifacts", None)
    if isinstance(artifacts, Mapping):
        for key in artifact_keys or (attribute,):
            entry = artifacts.get(key)
            if isinstance(entry, (str, Path)) and str(entry):
                return Path(entry)
    return None


def read_json(path: Path | None) -> tuple[dict[str, Any] | None, str]:
    """Return ``(object, reason)``. ``reason`` is empty on success."""
    if path is None:
        return None, "artifact path was not recorded for this run"
    if not path.is_file():
        return None, f"artifact {path.name} was not produced"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"artifact {path.name} is unreadable: {exc}"
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        return None, f"artifact {path.name} is not valid JSON: {exc}"
    if not isinstance(parsed, dict):
        return None, f"artifact {path.name} is not a JSON object"
    return parsed, ""


def read_text_bounded(
    path: Path | None, *, max_bytes: int = DEFAULT_MAX_BYTES
) -> tuple[str | None, bool, str]:
    """Return ``(text, truncated, reason)`` for a bounded artifact read."""
    if path is None:
        return None, False, "artifact path was not recorded for this run"
    if not path.is_file():
        return None, False, f"artifact {path.name} was not produced"
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        return None, False, f"artifact {path.name} is unreadable: {exc}"
    truncated = len(raw) > max_bytes
    text = raw[:max_bytes].decode("utf-8", errors="replace")
    return text, truncated, ""


def first_present(data: Mapping[str, Any], *keys: str) -> Any:
    """Return the first non-null value among ``keys``, or ``None``."""
    for key in keys:
        value = data.get(key)
        if value is not None:
            return value
    return None


def as_sequence(value: Any) -> tuple[Any, ...]:
    """Return ``value`` as a tuple when it is a non-string sequence."""
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return tuple(value)
    return ()


def audit_head(path: Path | None) -> str | None:
    """Return the tip hash of a hash-chained audit log, or ``None``.

    Only the tail is read. An audit log grows without bound across a long
    run; loading it whole to report one hash would be a memory hazard.
    """
    if path is None or not path.is_file():
        return None
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > _AUDIT_TAIL_BYTES:
                handle.seek(size - _AUDIT_TAIL_BYTES, os.SEEK_SET)
                handle.readline()
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except ValueError:
            return None
        if isinstance(record, dict):
            tip = record.get("entry_hash")
            return str(tip) if isinstance(tip, str) and tip else None
        return None
    return None
