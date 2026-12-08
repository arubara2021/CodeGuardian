"""Cross-phase verification subsystem for CodeGuardian.

Rule 4 of the build order requires a script that exercises the public API
of every completed phase at each boundary. This package is this script's
machinery; ``scripts/integration_phase.py`` is its entry point.

Unlike ``cgbuild``, this package **does** import CodeGuardian. The build
subsystem must be stdlib-only because it exists in order to install the
package; the verification subsystem exists to check the installed package,
so importing it is the point. Every such import happens inside a section
function, never at module scope, so ``--list`` works on a machine where the
package is not installed and a broken import becomes one recorded failure
rather than an unimportable module.

Sections register themselves through a decorator. Adding phase 17 means
writing one function in ``sections.py`` and touching nothing here.
"""

from __future__ import annotations

from .registry import (
    Outcome,
    Section,
    SectionResult,
    discover,
    failed,
    missing_names,
    passed,
    public_names,
    section,
    select,
    skipped,
)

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
