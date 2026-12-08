"""Build a distributable wheel and prove it. Thin entry point over ``cgbuild``.

The default artifact is maturin's platform wheel, correctly tagged for
this interpreter and platform with the compiled extension inside.
``--pure`` builds the hatchling ``py3-none-any`` wheel instead and proves
it imports *without* the extension, reporting native features unavailable.

Injecting the extension into the pure wheel was considered and rejected:
a ``py3-none-any`` filename and ``Tag:`` field assert the wheel runs
anywhere, and a platform-specific ``.so`` makes that assertion false.

``--no-prove`` skips the clean-venv install-and-import check. That is not
a pass; the outcome records ``proof="skipped"``. ``--with-deps`` installs
the full dependency tree during the proof, which answers a larger
question at the cost of a network install.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from cgbuild.cli import main as _dispatch

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ``wheel`` build target and return its exit code."""
    forwarded = list(argv) if argv is not None else sys.argv[1:]
    return _dispatch(["wheel", *forwarded])


if __name__ == "__main__":
    raise SystemExit(main())
