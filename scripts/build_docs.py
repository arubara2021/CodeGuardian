"""Build the documentation site. Thin entry point over ``cgbuild``.

``mkdocs build --strict`` is the only invocation: a docs build that warns
about a broken internal link and exits zero is a false green. ``--clean``
passes through so a renamed page cannot survive as a stale file.

A missing mkdocs is reported as exit 127 with the command that installs
it (``just install-docs``), not as a traceback. The tool is an optional
dev extra, so its absence is a condition the operator can act on.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from cgbuild.cli import main as _dispatch

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``docs`` build target and return its exit code."""
    forwarded = list(argv) if argv is not None else sys.argv[1:]
    return _dispatch(["docs", *forwarded])


if __name__ == "__main__":
    raise SystemExit(main())
