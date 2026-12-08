"""An in-process sandbox stand-in: no rpcd, no bubblewrap, no Docker.

The real sandbox path spawns ``codeguardian-rpcd`` and confines it with
bubblewrap or Docker. A CI runner has neither, and a gate that requires
them is a gate that cannot run in CI. This module provides a recorder
that executes nothing and reports what it was asked to do, plus a
context manager shaped like the wiring layer's ``open_sandbox`` so a test
can substitute it without touching a settled production file.

**What it is and is not.** It is a recorder, not an executor. A command
returns a configured result; it does not run. That makes it correct for
proving the pipeline's *plumbing* — that a diff reaches the sandbox
stage, that a verdict is requested, that a rollback is recorded — and
wrong for proving that a patch actually passes a test suite. The
deep test in ``sandtest/`` does the latter against a real sandbox.

The method surface follows what the pipeline and the deep test are
observed to call: ``run(command, cwd=..., timeout_ms=...)`` returning a
result with ``exit_code``, ``stdout``, and ``stderr``. The full
``WritableSandboxExecutor`` protocol is not held here, so a caller that
needs another method supplies it through ``extra``. That limit is stated
rather than papered over with invented methods.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "FakeSandbox",
    "SandboxCommand",
    "SandboxResult",
    "fake_sandbox_scope",
]


@dataclass(frozen=True, slots=True)
class SandboxCommand:
    """One command the pipeline asked the sandbox to run."""

    command: str
    cwd: str = ""
    timeout_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"command": self.command, "cwd": self.cwd, "timeout_ms": self.timeout_ms}


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """The outcome a recorded command reports back."""

    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        """True when the command reported success."""
        return self.exit_code == 0 and not self.timed_out


class FakeSandbox:
    """A recording sandbox that executes nothing.

    Args:
        root: The directory file operations resolve against.
        results: Command substring mapped to the result it should
            return. The first substring found in a command wins, so a
            caller can make a pytest invocation fail while a syntax
            check passes.
        default_result: Result for a command no key matches.
        extra: Additional attributes bound onto the instance, for a
            caller that needs a method this class does not define.
    """

    def __init__(
        self,
        root: Path,
        *,
        results: Mapping[str, SandboxResult] | None = None,
        default_result: SandboxResult | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        self.root = Path(root)
        self._results = dict(results or {})
        self._default = default_result or SandboxResult()
        self.commands: list[SandboxCommand] = []
        self.writes: list[str] = []
        self.closed = False
        for name, value in (extra or {}).items():
            setattr(self, name, value)

    def _result_for(self, command: str) -> SandboxResult:
        for needle, result in self._results.items():
            if needle in command:
                return result
        return self._default

    def run(
        self,
        command: str,
        *,
        cwd: str = "",
        timeout_ms: int = 0,
        **kwargs: Any,
    ) -> SandboxResult:
        """Record a command and return its configured result."""
        del kwargs
        self.commands.append(
            SandboxCommand(command=command, cwd=cwd, timeout_ms=timeout_ms)
        )
        return self._result_for(command)

    def write_file(self, path: str, content: str, **kwargs: Any) -> None:
        """Write into the fake root and record the path."""
        del kwargs
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8", newline="\n")
        self.writes.append(path)

    def read_file(self, path: str, **kwargs: Any) -> str:
        """Read from the fake root."""
        del kwargs
        return (self.root / path).read_text(encoding="utf-8")

    def close(self) -> None:
        """Mark the session closed. Idempotent."""
        self.closed = True

    def commands_matching(self, needle: str) -> tuple[str, ...]:
        """Return recorded commands containing ``needle``, in order."""
        return tuple(c.command for c in self.commands if needle in c.command)


@contextmanager
def fake_sandbox_scope(
    root: Path,
    *,
    results: Mapping[str, SandboxResult] | None = None,
    default_result: SandboxResult | None = None,
    extra: Mapping[str, Any] | None = None,
) -> Iterator[FakeSandbox]:
    """Yield a recording sandbox, shaped like ``open_sandbox``.

    A test substitutes this for the wiring layer's sandbox opener::

        monkeypatch.setattr(wiring, "open_sandbox", fake_sandbox_scope)

    The signature accepts the same positional root, so the substitution
    needs no adapter. On exit the session is marked closed, which lets a
    test assert that cleanup ran.
    """
    sandbox = FakeSandbox(
        root, results=results, default_result=default_result, extra=extra
    )
    try:
        yield sandbox
    finally:
        sandbox.close()
