"""Cross-phase public-API verification. Thin entry point over ``cgcheck``.

Rule 4 of the build order requires this script at every phase boundary.
It was absent for sixteen boundaries; the integration steps ran by hand.
This is the script the rule names, and the machinery lives in ``cgcheck``
so adding phase 17 means writing one section, not editing this file.

Python puts a script's own directory on ``sys.path[0]``, so ``cgcheck``
resolves without an install or a PYTHONPATH prefix::

    python scripts/integration_phase.py --through 16
    python scripts/integration_phase.py --only p07-engines --json

A skip is never a pass. ``--strict`` promotes skips to failures for a CI
job that must not accept an unexercised check.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from cgcheck.runner import main as _dispatch

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the cross-phase sweep and return its exit code."""
    return _dispatch(list(argv) if argv is not None else sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
