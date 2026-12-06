"""Diff summary read from the run's unified-diff artifact.

An absent diff is reported as absent. A run that produced no patch is a
real outcome — a refusal, a read-only audit, a failed verification — and
rendering it as an empty diff would imply the engine tried and changed
nothing. The distinction is the whole point of ``available`` and
``reason``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._artifacts import (
    DEFAULT_EXCERPT_LINES,
    artifact_path,
    read_text_bounded,
)

__all__ = ["DiffSummary", "build_diff_summary"]


@dataclass(frozen=True, slots=True)
class DiffSummary:
    """Bounded, counted view of one run's patch."""

    available: bool
    reason: str = ""
    path: str | None = None
    files: tuple[str, ...] = ()
    added: int = 0
    removed: int = 0
    excerpt: str = ""
    total_lines: int = 0
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "reason": self.reason,
            "path": self.path,
            "files": list(self.files),
            "added": self.added,
            "removed": self.removed,
            "excerpt": self.excerpt,
            "total_lines": self.total_lines,
            "truncated": self.truncated,
        }

    def headline(self) -> str:
        """Return a one-line human summary that never fabricates a count."""
        if not self.available:
            return f"no diff produced ({self.reason})"
        if not self.added and not self.removed:
            return "diff artifact present but carries no line changes"
        return f"+{self.added} -{self.removed} across {len(self.files)} file(s)"


def _strip_prefix(value: str) -> str:
    for prefix in ("a/", "b/"):
        if value.startswith(prefix):
            return value[len(prefix) :]
    return value


def build_diff_summary(
    run_result: Any, *, excerpt_lines: int = DEFAULT_EXCERPT_LINES
) -> DiffSummary:
    """Read ``diff_path`` and return a bounded, counted summary."""
    path = artifact_path(run_result, "diff_path", "diff.patch", "diff")
    text, byte_truncated, reason = read_text_bounded(path)
    if text is None:
        return DiffSummary(available=False, reason=reason)

    lines = text.splitlines()
    added = 0
    removed = 0
    files: list[str] = []
    for line in lines:
        if line.startswith(("+++", "---")):
            marker = line[3:].strip().split("\t", 1)[0]
            if marker and marker != "/dev/null":
                candidate = _strip_prefix(marker)
                if candidate not in files:
                    files.append(candidate)
            continue
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                candidate = _strip_prefix(parts[-1])
                if candidate not in files:
                    files.append(candidate)
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1

    window = max(1, int(excerpt_lines))
    excerpt = "\n".join(lines[:window])
    return DiffSummary(
        available=True,
        path=str(path) if isinstance(path, Path) else None,
        files=tuple(files),
        added=added,
        removed=removed,
        excerpt=excerpt,
        total_lines=len(lines),
        truncated=byte_truncated or len(lines) > window,
    )
