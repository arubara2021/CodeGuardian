"""Headless daemon entrypoint shim for the CodeGuardian Python control plane.

The Rust `cg` / `codeguardian` binaries own the user-facing CLI. This module
exists so `python -m codeguardian.cli.main` and `python -m codeguardian`
launch the same fully wired daemon as `python -m codeguardian.cli.daemon`.
It performs no argument parsing of its own and hosts no fallback server.
"""

from __future__ import annotations

from collections.abc import Sequence

from codeguardian.cli.daemon import main as daemon_main

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    """Delegate directly to the daemon entrypoint with unchanged arguments."""
    return daemon_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
