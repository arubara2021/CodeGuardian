"""One place that resolves where things are and which tools exist.

Every other module in this package asks an ``Environment`` instead of
reading ``os.environ`` or guessing a path. That is what makes the build
portable: the cache target directory on a Windows-mounted filesystem is
a real constraint of one machine, not a universal truth, and a module
with that path baked in cannot honour an override or explain its choice.

Nothing here imports CodeGuardian. The build exists in order to install
the package, so depending on the installed package would be circular.
This module is standard library only, and so is every module beside it.

Resolution happens when ``detect()`` is called, never at import. A caller
that only wants a constant pays nothing.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

__all__ = ["BuildError", "Environment", "Toolchain"]

_MARKERS = ("rust/Cargo.toml", "python/codeguardian/cli", "schemas")
_DEFAULT_TARGET_SUBPATH = (".cache", "codeguardian-target")


class BuildError(RuntimeError):
    """A build precondition was not met.

    Raised only for conditions the caller cannot act on programmatically,
    such as not being inside the repository. A tool that is missing or a
    compile that fails is reported as a typed result, not an exception.
    """


def _first_env(*names: str) -> str | None:
    """Return the first non-empty environment value among ``names``."""
    for name in names:
        raw = os.environ.get(name)
        if raw is not None and raw.strip():
            return raw.strip()
    return None


def _find_root(start: Path) -> Path | None:
    """Walk upward from ``start`` looking for the repository markers."""
    for candidate in (start, *start.parents):
        if all((candidate / marker).exists() for marker in _MARKERS):
            return candidate
    return None


def _venv_bin(root: Path) -> Path | None:
    """Return the script directory of the repository virtual environment."""
    for relative in (("bin",), ("Scripts",)):
        candidate = root.joinpath(".venv", *relative)
        if candidate.is_dir():
            return candidate
    return None


def _resolve_python(root: Path) -> Path:
    """Choose the interpreter the built artifact must load in.

    Precedence: an explicit override, an activated virtual environment,
    the repository's own ``.venv``, then the running interpreter. The
    repository venv wins over ``sys.executable`` because that is where
    the package is installed; verifying against a different interpreter
    would prove nothing about the one a user runs.
    """
    # Never call .resolve() on an interpreter path. A venv's bin/python is
    # a symlink to the base interpreter, and CPython locates pyvenv.cfg
    # relative to the executable path it was invoked as. Resolving the
    # symlink therefore selects the *base* environment and silently drops
    # the venv's site-packages. .absolute() normalizes without following.
    override = _first_env("CODEGUARDIAN_BUILD_PYTHON")
    if override:
        return Path(override).expanduser().absolute()
    active = _first_env("VIRTUAL_ENV")
    if active:
        for relative in (("bin", "python"), ("Scripts", "python.exe")):
            candidate = Path(active).expanduser().joinpath(*relative)
            if candidate.is_file():
                return candidate.absolute()
    bin_dir = _venv_bin(root)
    if bin_dir is not None:
        for name in ("python", "python.exe"):
            candidate = bin_dir / name
            if candidate.is_file():
                return candidate.absolute()
    return Path(sys.executable).absolute()


def _resolve_tool(name: str, bin_dir: Path | None) -> Path | None:
    """Resolve an executable from the venv first, then from ``PATH``."""
    if bin_dir is not None:
        for suffix in ("", ".exe"):
            candidate = bin_dir / f"{name}{suffix}"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve()
    found = shutil.which(name)
    return Path(found).resolve() if found else None


@dataclass(frozen=True, slots=True)
class Toolchain:
    """Resolved tool paths. A ``None`` means the tool was not found.

    A missing tool is a fact to report, not an exception to raise: the
    caller decides whether it is fatal. ``maturin`` missing means the
    native build falls back to cargo; ``mkdocs`` missing means the docs
    build is skipped with a reason.
    """

    python: Path
    cargo: Path | None = None
    maturin: Path | None = None
    mkdocs: Path | None = None

    def missing(self) -> tuple[str, ...]:
        """Return the names of the optional tools that were not found."""
        return tuple(
            name
            for name in ("cargo", "maturin", "mkdocs")
            if getattr(self, name) is None
        )


@dataclass(frozen=True, slots=True)
class Environment:
    """Every path and tool the build subsystem needs, resolved once.

    Attributes:
        repo_root: Directory holding ``rust/``, ``python/``, ``schemas/``.
        rust_manifest: The canonical Cargo workspace manifest.
        target_dir: Absolute cargo target directory. Always absolute so
            cargo and this process agree regardless of working directory.
        wheel_dir: Where maturin writes wheels.
        native_path: Where the loadable extension must live in the tree.
        python_source: The ``python/`` directory, prepended to PYTHONPATH
            when verifying so the check sees the artifact just placed
            rather than one shadowed by a site-packages install.
        toolchain: Resolved interpreter and build tools.
    """

    repo_root: Path
    rust_manifest: Path
    target_dir: Path
    wheel_dir: Path
    native_path: Path
    python_source: Path
    toolchain: Toolchain

    @classmethod
    def detect(cls, start: Path | None = None) -> Environment:
        """Resolve the environment from ``start`` or the working directory.

        Raises:
            BuildError: When no ancestor of ``start`` carries the
                repository markers. The message names the markers so the
                caller can tell a wrong directory from a damaged checkout.
        """
        origin = (start or Path.cwd()).expanduser().resolve()
        root = _find_root(origin)
        if root is None:
            raise BuildError(
                f"not inside the CodeGuardian repository: no ancestor of "
                f"{origin} contains all of {', '.join(_MARKERS)}"
            )
        override = _first_env("CARGO_TARGET_DIR")
        target = (
            Path(override).expanduser().resolve()
            if override
            else Path.home().joinpath(*_DEFAULT_TARGET_SUBPATH).resolve()
        )
        bin_dir = _venv_bin(root)
        python = _resolve_python(root)
        # The interpreter's own bin directory is searched too: a venv
        # outside the repository still has maturin installed beside it.
        tool_dir = bin_dir or python.parent
        return cls(
            repo_root=root,
            rust_manifest=root / "rust" / "Cargo.toml",
            target_dir=target,
            wheel_dir=target / "wheels",
            native_path=root / "python" / "codeguardian" / "_native.abi3.so",
            python_source=root / "python",
            toolchain=Toolchain(
                python=python,
                cargo=_resolve_tool("cargo", tool_dir),
                maturin=_resolve_tool("maturin", tool_dir),
                mkdocs=_resolve_tool("mkdocs", tool_dir),
            ),
        )

    def cargo_env(self) -> dict[str, str]:
        """Return the process environment with the target dir made explicit."""
        payload = dict(os.environ)
        payload["CARGO_TARGET_DIR"] = str(self.target_dir)
        return payload

    def probe_env(self) -> dict[str, str]:
        """Return an environment where ``python/`` shadows site-packages."""
        payload = dict(os.environ)
        existing = payload.get("PYTHONPATH", "")
        parts = [str(self.python_source)]
        if existing:
            parts.append(existing)
        payload["PYTHONPATH"] = os.pathsep.join(parts)
        payload.pop("PYTHONHOME", None)
        return payload

    def describe(self) -> str:
        """Return a one-line summary for a build log."""
        absent = self.toolchain.missing()
        suffix = f" (missing: {', '.join(absent)})" if absent else ""
        return (
            f"root={self.repo_root} target={self.target_dir} "
            f"python={self.toolchain.python}{suffix}"
        )
