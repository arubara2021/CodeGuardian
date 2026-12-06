"""Blast-radius summary read from the run's blast artifact.

The Python engine and the Rust engine spell some of the same facts
differently (``blast_score`` versus ``risk_score``, ``transitive_callers``
versus ``impacted``). Each fact is read through an alias list, and a miss
stays ``None``. An unknown band is rendered as unknown, never as
``proceed`` — defaulting an unread risk assessment to the safe-looking
value is exactly the fabrication this module exists to prevent.

``caller_search_complete`` is carried through verbatim. When the engine
could not bind every call site, the report says so; a reader must not
mistake an incomplete search for a small blast radius.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ._artifacts import artifact_path, as_sequence, first_present, read_json

__all__ = ["BlastSummary", "build_blast_summary"]

_BANDS = frozenset({"proceed", "review", "block"})


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _entry_text(entry: Any, *keys: str, default: str = "") -> str:
    if isinstance(entry, dict):
        for key in keys:
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    elif isinstance(entry, str) and entry.strip():
        return entry.strip()
    return default


@dataclass(frozen=True, slots=True)
class BlastSummary:
    """Risk band, impact counts, and honesty flags for one target."""

    available: bool
    reason: str = ""
    target_path: str | None = None
    target_symbol: str | None = None
    change_kind: str | None = None
    band: str | None = None
    score: float | None = None
    direct_callers: int = 0
    transitive_callers: int = 0
    contract_violations: tuple[dict[str, Any], ...] = ()
    coverage_gaps: tuple[dict[str, Any], ...] = ()
    caller_search_complete: bool | None = None
    unresolved_call_sites: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "reason": self.reason,
            "target_path": self.target_path,
            "target_symbol": self.target_symbol,
            "change_kind": self.change_kind,
            "band": self.band,
            "score": self.score,
            "direct_callers": self.direct_callers,
            "transitive_callers": self.transitive_callers,
            "contract_violations": list(self.contract_violations),
            "coverage_gaps": list(self.coverage_gaps),
            "caller_search_complete": self.caller_search_complete,
            "unresolved_call_sites": self.unresolved_call_sites,
        }

    def headline(self) -> str:
        """Return a one-line summary; unknown facts stay unknown."""
        if not self.available:
            return f"blast radius unavailable ({self.reason})"
        band = (self.band or "unknown").upper()
        score = f"{self.score:.1f}" if self.score is not None else "unscored"
        parts = [f"{band} (score {score})", f"{self.transitive_callers} impacted"]
        if self.contract_violations:
            parts.append(f"{len(self.contract_violations)} contract violation(s)")
        if self.caller_search_complete is False:
            parts.append("caller search INCOMPLETE")
        return " · ".join(parts)


def build_blast_summary(run_result: Any) -> BlastSummary:
    """Read ``blast_radius_path`` and return an alias-tolerant summary."""
    path = artifact_path(
        run_result, "blast_radius_path", "blast_radius.json", "blast_radius"
    )
    data, reason = read_json(path)
    if data is None:
        return BlastSummary(available=False, reason=reason)

    raw_band = first_present(data, "effective_band", "band", "recommendation")
    band = str(raw_band).strip().lower() if raw_band is not None else None
    if band is not None and band not in _BANDS:
        band = None

    direct = as_sequence(first_present(data, "direct_callers"))
    transitive = as_sequence(
        first_present(data, "transitive_callers", "impacted", "callers")
    )
    violations = tuple(
        {
            "caller": _entry_text(item, "caller", "caller_qualified_name", "file"),
            "assumption": _entry_text(item, "assumption", "message"),
            "risk": _entry_text(item, "risk", "severity", default="warning"),
        }
        for item in as_sequence(data.get("contract_violations"))
    )
    gaps = tuple(
        {
            "caller": _entry_text(item, "caller", "caller_qualified_name", "file"),
            "reason": _entry_text(item, "reason", "message"),
        }
        for item in as_sequence(data.get("coverage_gaps"))
    )
    complete = first_present(data, "caller_search_complete")
    unresolved = first_present(data, "unresolved_call_sites")
    target_path = first_present(data, "target_path")
    target_symbol = first_present(data, "target_qualified_name", "target_symbol")
    change_kind = first_present(data, "change_kind")

    return BlastSummary(
        available=True,
        target_path=str(target_path) if target_path is not None else None,
        target_symbol=str(target_symbol) if target_symbol is not None else None,
        change_kind=str(change_kind) if change_kind is not None else None,
        band=band,
        score=_as_float(first_present(data, "blast_score", "risk_score", "score")),
        direct_callers=len(direct),
        transitive_callers=len(transitive),
        contract_violations=violations,
        coverage_gaps=gaps,
        caller_search_complete=(bool(complete) if isinstance(complete, bool) else None),
        unresolved_call_sites=(
            int(unresolved) if isinstance(unresolved, int) else None
        ),
    )
