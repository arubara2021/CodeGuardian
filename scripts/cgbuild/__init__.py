"""Build subsystem for CodeGuardian: environment, contract, and strategies.

The package is standard library only. It cannot import CodeGuardian,
because the build exists in order to install the package; depending on
the installed package would be circular.

Importing this package resolves nothing and runs nothing. Paths and tools
are discovered when ``Environment.detect()`` is called, so a caller that
only wants a constant pays no cost and a caller outside the repository
gets a clear error at the moment it asks rather than at import.

Four responsibilities:

* ``env`` decides where things are and which tools exist.
* ``artifacts`` decides what "built" means and asserts it.
* ``rust`` and ``native`` produce the extension by different strategies,
  and both end at the same contract.
* ``wheel`` and ``docs`` produce the distributable and the site, each
  proving its own output rather than trusting an exit code.

``cli`` is the one dispatcher; the nine scripts named in the build order
are thin entry points over it, so a decision about flags, exit codes, or
output shape is stated once.
"""

from __future__ import annotations

from .artifacts import (
    NATIVE_MODULE,
    NATIVE_SYMBOLS,
    NATIVE_TARGET_NAME,
    ArtifactVerdict,
    verify_native,
)
from .docs import build_docs
from .env import BuildError, Environment, Toolchain
from .native import NativeOutcome, install_native
from .rust import BuildResult, build_workspace
from .wheel import WheelOutcome, build_wheel

__all__ = [
    "NATIVE_MODULE",
    "NATIVE_SYMBOLS",
    "NATIVE_TARGET_NAME",
    "ArtifactVerdict",
    "BuildError",
    "BuildResult",
    "Environment",
    "NativeOutcome",
    "Toolchain",
    "WheelOutcome",
    "build_docs",
    "build_wheel",
    "build_workspace",
    "install_native",
    "verify_native",
]
