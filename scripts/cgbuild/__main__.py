"""Enable ``python -m cgbuild`` as the build subsystem's entry point.

``scripts/`` is not an installed package, so the invocation needs it on
the import path::

    PYTHONPATH=scripts python -m cgbuild all

The named scripts in the build order (``build_rust.py``, ``package.py``)
work without that prefix, because Python puts a script's own directory on
``sys.path[0]``. Both routes reach the same dispatcher.
"""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
