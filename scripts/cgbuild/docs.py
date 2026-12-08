"""Documentation build with a typed result and an actionable missing-tool path.

``mkdocs build --strict`` is the only invocation. Strict mode matters:
a documentation build that warns about a broken internal link and exits
zero is a false green, and this project has several of those already in
the form of empty scripts.

A missing ``mkdocs`` is reported as exit 127 with the command that
installs it, not as a traceback. The tool is an optional dev extra, so
its absence is an environment condition the operator can act on.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from .env import Environment
from .rust import BuildResult

__all__ = ["build_docs"]

_MKDOCS_TIMEOUT_S = 600.0
_CONFIG_NAME = "mkdocs.yml"


def build_docs(
    env: Environment, *, site_dir: Path | None = None, clean: bool = False
) -> BuildResult:
    """Build the documentation site and return a typed result.

    Args:
        env: The resolved environment.
        site_dir: Output directory. Defaults to ``site/`` at the repo root.
        clean: Pass ``--clean`` so a stale page cannot survive a rename.

    Returns:
        A ``BuildResult``. Exit 127 means mkdocs is absent; exit 2 means
        the configuration file is missing; any other non-zero is mkdocs's
        own failure, with its output preserved in ``output_tail``.
    """
    config = env.repo_root / _CONFIG_NAME
    if not config.is_file():
        return BuildResult(
            command=("mkdocs", "build"),
            exit_code=2,
            duration_ms=0,
            detail=f"{_CONFIG_NAME} not found at {config}",
        )
    mkdocs = env.toolchain.mkdocs
    if mkdocs is None:
        return BuildResult(
            command=("mkdocs", "build", "--strict"),
            exit_code=127,
            duration_ms=0,
            detail="mkdocs was not found; run: just install-docs",
        )
    argv = [str(mkdocs), "build", "--strict"]
    if clean:
        argv.append("--clean")
    if site_dir is not None:
        argv.extend(["--site-dir", str(site_dir)])
    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(env.repo_root),
            capture_output=True,
            text=True,
            timeout=_MKDOCS_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return BuildResult(
            command=tuple(argv),
            exit_code=124,
            duration_ms=int((time.monotonic() - started) * 1000),
            detail=f"mkdocs timed out after {_MKDOCS_TIMEOUT_S:.0f}s",
        )
    except OSError as exc:
        return BuildResult(
            command=tuple(argv),
            exit_code=127,
            duration_ms=int((time.monotonic() - started) * 1000),
            detail=f"could not spawn {mkdocs}: {exc}",
        )
    merged = "\n".join(
        part.strip() for part in (proc.stdout, proc.stderr) if part.strip()
    )
    if merged:
        sys.stderr.write(merged + "\n")
    return BuildResult(
        command=tuple(argv),
        exit_code=int(proc.returncode),
        duration_ms=int((time.monotonic() - started) * 1000),
        output_tail="\n".join(merged.splitlines()[-40:]),
    )
