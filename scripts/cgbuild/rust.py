"""Cargo workspace build with streamed output and a typed result.

Streaming is not a nicety. A workspace release build with thin LTO and
one codegen unit takes minutes, and a build that prints nothing for four
minutes is indistinguishable from a hang. Every line cargo emits is
forwarded as it arrives.

Output goes to **stderr**. Stdout is reserved for a machine-readable
result, so a caller can pipe ``--json`` output without cargo's progress
lines corrupting it.

A non-zero exit is a value, not an exception. The caller decides whether
a failed compile is fatal, and a strategy chain needs to inspect the
failure before trying another path.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass

from .env import Environment

__all__ = ["BuildResult", "build_workspace"]

_TAIL_LINES = 60


@dataclass(frozen=True, slots=True)
class BuildResult:
    """The outcome of one command invocation.

    Attributes:
        command: The argv that ran, for the log and for reproduction.
        exit_code: Process exit status. ``127`` means the tool could not
            be spawned, which is a missing prerequisite rather than a
            compile error.
        duration_ms: Wall-clock duration.
        output_tail: The last lines of merged stdout and stderr. Bounded
            so a long build does not accumulate its whole log in memory.
        detail: Why the command could not run, when it could not run.
    """

    command: tuple[str, ...]
    exit_code: int
    duration_ms: int
    output_tail: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        """True when the command exited zero."""
        return self.exit_code == 0

    def describe(self) -> str:
        """Return a one-line summary for a build log."""
        state = "ok" if self.ok else f"exit {self.exit_code}"
        return f"{state} in {self.duration_ms}ms: {' '.join(self.command)}"


def _run_streamed(
    argv: tuple[str, ...], *, cwd: str, env: dict[str, str]
) -> BuildResult:
    """Run ``argv``, forwarding output live and keeping a bounded tail."""
    started = time.monotonic()
    tail: deque[str] = deque(maxlen=_TAIL_LINES)
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        return BuildResult(
            command=argv,
            exit_code=127,
            duration_ms=int((time.monotonic() - started) * 1000),
            detail=f"could not spawn {argv[0]}: {exc}",
        )
    if proc.stdout is not None:
        for line in proc.stdout:
            sys.stderr.write(line)
            tail.append(line.rstrip("\n"))
        proc.stdout.close()
    exit_code = proc.wait()
    return BuildResult(
        command=argv,
        exit_code=int(exit_code),
        duration_ms=int((time.monotonic() - started) * 1000),
        output_tail="\n".join(tail),
    )


def build_workspace(
    env: Environment, *, locked: bool = False, profile: str = "release"
) -> BuildResult:
    """Build the whole Cargo workspace and return a typed result.

    Cargo decides whether any work is needed. Its fingerprint accounts for
    source content, dependency versions, features, and compiler version,
    so a no-op build is genuinely a no-op and a stale artifact is genuinely
    rebuilt. This function does not second-guess that decision.

    Args:
        env: The resolved environment.
        locked: Pass ``--locked`` so a stale ``Cargo.lock`` fails loudly
            instead of being silently rewritten.
        profile: ``release`` or ``dev``. The extension a user imports is
            the release one; ``dev`` exists for a fast local iteration.

    Returns:
        A ``BuildResult``. A missing cargo is reported as exit ``127``
        with a detail naming the tool, never as an exception.
    """
    cargo = env.toolchain.cargo
    if cargo is None:
        return BuildResult(
            command=("cargo",),
            exit_code=127,
            duration_ms=0,
            detail="cargo was not found on PATH or in the virtual environment",
        )
    argv = [
        str(cargo),
        "build",
        "--manifest-path",
        str(env.rust_manifest),
        "--workspace",
    ]
    if profile == "release":
        argv.append("--release")
    elif profile != "dev":
        return BuildResult(
            command=tuple(argv),
            exit_code=2,
            duration_ms=0,
            detail=f"unknown cargo profile {profile!r}; expected release or dev",
        )
    if locked:
        argv.append("--locked")
    return _run_streamed(tuple(argv), cwd=str(env.repo_root), env=env.cargo_env())
