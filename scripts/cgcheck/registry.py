"""Section registration, ordered discovery, and typed outcomes.

A section is a zero-argument callable returning an ``Outcome``. The
decorator records it with its phase number, so ordering is derived from
the declaration rather than maintained by hand in a list.

Three statuses, never two. ``pass`` and ``fail`` are obvious; ``skip`` is
the one that matters. A check that cannot run — a missing optional
dependency, a fixture a later block has not written yet, a capability the
project dropped by decision — is a skip with a reason. Reporting it as a
pass would be the false green this whole phase exists to remove, and
reporting it as a fail would make an honest environment limit
indistinguishable from a regression.

Duplicate registration is refused. Two sections claiming the same phase
and name would silently shadow one another, and the sweep would report
coverage it does not have.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "Outcome",
    "Section",
    "SectionResult",
    "discover",
    "failed",
    "missing_names",
    "passed",
    "public_names",
    "section",
    "select",
    "skipped",
]

SectionFn = Callable[[], "Outcome"]

_REGISTRY: list[Section] = []


@dataclass(frozen=True, slots=True)
class Outcome:
    """What a section reports about itself.

    Attributes:
        status: ``pass``, ``fail``, or ``skip``.
        detail: One line naming what was checked or why it could not run.
        evidence: Structured detail. Counts, names, and paths — the
            material an operator needs to act on the result without
            re-running the check.
    """

    status: str
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Section:
    """One registered phase check."""

    phase: int
    name: str
    description: str
    fn: SectionFn

    @property
    def key(self) -> str:
        """Return the stable ``pNN-name`` identifier used by ``--only``."""
        return f"p{self.phase:02d}-{self.name}"


@dataclass(frozen=True, slots=True)
class SectionResult:
    """A section's outcome plus the identity and timing the runner adds."""

    phase: int
    name: str
    description: str
    status: str
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0

    @property
    def key(self) -> str:
        """Return the stable ``pNN-name`` identifier."""
        return f"p{self.phase:02d}-{self.name}"

    @property
    def ok(self) -> bool:
        """True when the section passed. A skip is not a pass."""
        return self.status == "pass"

    def to_dict(self) -> dict[str, Any]:
        """Render the result for machine consumption."""
        return {
            "phase": self.phase,
            "name": self.name,
            "key": self.key,
            "description": self.description,
            "status": self.status,
            "detail": self.detail,
            "evidence": self.evidence,
            "duration_ms": self.duration_ms,
        }


def passed(detail: str, **evidence: Any) -> Outcome:
    """Report a check that ran and held."""
    return Outcome(status="pass", detail=detail, evidence=dict(evidence))


def failed(detail: str, **evidence: Any) -> Outcome:
    """Report a check that ran and did not hold."""
    return Outcome(status="fail", detail=detail, evidence=dict(evidence))


def skipped(detail: str, **evidence: Any) -> Outcome:
    """Report a check that could not run, with the reason it could not."""
    return Outcome(status="skip", detail=detail, evidence=dict(evidence))


def section(
    *, phase: int, name: str, description: str
) -> Callable[[SectionFn], SectionFn]:
    """Register a section for ``phase`` under ``name``.

    Raises:
        ValueError: On a negative phase, an empty name, or a duplicate
            ``(phase, name)`` pair. A duplicate would shadow the earlier
            section and overstate coverage.
    """
    if phase < 0:
        raise ValueError(f"phase must be non-negative, got {phase}")
    if not name.strip():
        raise ValueError("section name must be non-empty")

    def decorate(fn: SectionFn) -> SectionFn:
        key = (phase, name)
        for existing in _REGISTRY:
            if (existing.phase, existing.name) == key:
                raise ValueError(f"section p{phase:02d}-{name} is already registered")
        _REGISTRY.append(
            Section(phase=phase, name=name, description=description, fn=fn)
        )
        return fn

    return decorate


def discover() -> tuple[Section, ...]:
    """Return every registered section, ordered by phase then name.

    Importing ``sections`` is what populates the registry. It is done here
    rather than at module scope so a caller that only wants the registry
    types does not pay for it, and so an import failure surfaces at the
    moment discovery is requested.
    """
    from . import sections  # noqa: F401  (registration side effect)

    return tuple(sorted(_REGISTRY, key=lambda item: (item.phase, item.name)))


def select(
    available: Iterable[Section],
    *,
    through: int | None = None,
    only: str | None = None,
) -> tuple[Section, ...]:
    """Filter sections by phase ceiling and by key or name."""
    chosen = tuple(available)
    if through is not None:
        chosen = tuple(item for item in chosen if item.phase <= through)
    if only:
        needle = only.strip().lower()
        chosen = tuple(
            item
            for item in chosen
            if item.key.lower() == needle
            or item.name.lower() == needle
            or item.key.lower().startswith(needle)
        )
    return chosen


def public_names(module: Any) -> tuple[str, ...]:
    """Return a module's non-underscore attribute names, sorted."""
    return tuple(sorted(name for name in dir(module) if not name.startswith("_")))


def missing_names(module: Any, expected: Iterable[str]) -> tuple[str, ...]:
    """Return the expected names the module does not expose."""
    present = set(dir(module))
    return tuple(sorted(name for name in expected if name not in present))
