"""Build and place the Python extension. Thin entry point over ``cgbuild``.

``--strategy auto`` tries maturin, verifies the artifact, and falls back
to cargo plus a copy. ``--strategy maturin`` or ``--strategy cargo``
forces one path. ``maturin develop`` is never invoked: it replaces the
editable install, after which edits to Python source stop taking effect.

Success is reported only when the placed artifact exists, loads in the
target interpreter, exports every symbol the bridge calls, and matches
the bytes the build produced. A failed verification restores the
previous artifact, so a bad build never leaves the tree broken.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from cgbuild.cli import main as _dispatch

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``native`` build target and return its exit code."""
    forwarded = list(argv) if argv is not None else sys.argv[1:]
    return _dispatch(["native", *forwarded])


if __name__ == "__main__":
    raise SystemExit(main())
