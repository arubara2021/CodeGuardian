"""Build the Cargo workspace. Thin entry point over ``cgbuild``.

Python puts a script's own directory on ``sys.path[0]``, so ``cgbuild``
resolves without an install or a PYTHONPATH prefix. Every flag is the
dispatcher's flag: ``--profile dev`` for a fast local build, ``--locked``
to make a stale ``Cargo.lock`` fail loudly, ``--json`` for a machine
result on stdout while cargo's progress goes to stderr.

Cargo decides whether any work is needed. This script does not guess
from timestamps; it reports what cargo did.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from cgbuild.cli import main as _dispatch

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``rust`` build target and return its exit code."""
    forwarded = list(argv) if argv is not None else sys.argv[1:]
    return _dispatch(["rust", *forwarded])


if __name__ == "__main__":
    raise SystemExit(main())
