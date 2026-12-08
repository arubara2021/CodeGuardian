"""Build and place the Python extension, with verification and rollback.

Two strategies produce the artifact; both end at the same contract.

**maturin** is primary. ``maturin build --release`` writes a wheel and
installs nothing. The extension is extracted from that wheel and placed
into the package tree. ``maturin develop`` is deliberately never called:
it installs the wheel and *replaces the editable install*, after which
edits to Python source stop taking effect without a reinstall. That
quietly breaks the development loop, and it is the reason the manual
cargo-plus-copy path became the habit on this project.

**cargo** is the fallback. ``cargo build --workspace --release`` produces
``libcodeguardian_native.so``; the file is copied to the import name. The
rename is sound because pyo3 emits ``PyInit__native`` from the module
function regardless of the crate's library name, and Python resolves that
symbol from either ``_native.so`` or ``_native.abi3.so``.

Placement is atomic and reversible. The previous bytes are held, the new
file is written beside the target and moved into place with ``os.replace``,
and the contract is verified. A failed verification restores the previous
artifact, so a bad build never leaves the tree worse than it found it.

One narrow use of modification time is deliberate and bounded: selecting
the wheel maturin *just* wrote. Maturin overwrites the same filename, so
"newest by name" cannot distinguish a fresh wheel from a stale one. A
wheel older than the build's start is rejected outright. This is choosing
among produced outputs, not guessing whether source changed — the latter
is cargo's job and is never done here.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .artifacts import ArtifactVerdict, newest_wheel, verify_native
from .env import Environment
from .rust import BuildResult, build_workspace

__all__ = ["NativeOutcome", "install_native"]

_MATURIN_TIMEOUT_S = 1800.0
_CARGO_LIB_NAME = "libcodeguardian_native.so"
_STRATEGIES = ("auto", "maturin", "cargo")


@dataclass(frozen=True, slots=True)
class NativeOutcome:
    """The result of one install attempt, including which path produced it.

    Attributes:
        strategy: ``maturin`` or ``cargo`` — the path that produced the
            final artifact, not the path that was tried first.
        build: The build command's result, when a build ran.
        verdict: The artifact contract's verdict.
        placed: Whether a new artifact was moved into the tree.
        restored: Whether a failed verification rolled back to the
            previous artifact.
        detail: Evidence, including a rejected strategy's failure.
    """

    strategy: str
    verdict: ArtifactVerdict
    build: BuildResult | None = None
    placed: bool = False
    restored: bool = False
    detail: str = ""

    @property
    def ok(self) -> bool:
        """True when the artifact is verified and in place."""
        return self.verdict.ok

    def describe(self) -> str:
        """Return a one-line summary for a build log."""
        state = "ok" if self.ok else "FAILED"
        note = " (rolled back)" if self.restored else ""
        return f"{state} via {self.strategy}{note}: {self.verdict.describe()}"


def _run_capture(
    argv: tuple[str, ...], *, cwd: str, env: dict[str, str], timeout: float
) -> BuildResult:
    """Run a command, stream its output, and keep a bounded tail."""
    started = time.monotonic()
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
    lines: list[str] = []
    if proc.stdout is not None:
        for line in proc.stdout:
            sys.stderr.write(line)
            lines.append(line.rstrip("\n"))
        proc.stdout.close()
    try:
        exit_code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return BuildResult(
            command=argv,
            exit_code=124,
            duration_ms=int((time.monotonic() - started) * 1000),
            output_tail="\n".join(lines[-60:]),
            detail=f"timed out after {timeout:.0f}s",
        )
    return BuildResult(
        command=argv,
        exit_code=int(exit_code),
        duration_ms=int((time.monotonic() - started) * 1000),
        output_tail="\n".join(lines[-60:]),
    )


def _place_and_verify(
    env: Environment, payload: bytes, *, source_label: str
) -> tuple[ArtifactVerdict, bool, bool]:
    """Atomically place ``payload``, verify it, and roll back on failure.

    Returns ``(verdict, placed, restored)``. The previous bytes are held
    in memory rather than written to a backup file so a crash cannot leave
    a stray artifact beside the real one.
    """
    target = env.native_path
    previous: bytes | None = None
    if target.is_file():
        with contextlib.suppress(OSError):
            previous = target.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_suffix(f".{os.getpid()}.staging")
    try:
        staging.write_bytes(payload)
        os.replace(staging, target)
    except OSError as exc:
        with contextlib.suppress(OSError):
            staging.unlink()
        return (
            ArtifactVerdict(path=target, detail=f"could not place artifact: {exc}"),
            False,
            False,
        )
    verdict = verify_native(env, expected=payload, source_label=source_label)
    if verdict.ok or previous is None:
        return verdict, True, False
    with contextlib.suppress(OSError):
        target.write_bytes(previous)
    return verdict, True, True


def _extract_extension(wheel: Path) -> tuple[bytes | None, str]:
    """Read the single extension member out of a built wheel."""
    try:
        with zipfile.ZipFile(wheel) as archive:
            members = [name for name in archive.namelist() if name.endswith(".so")]
            if len(members) != 1:
                return None, (
                    f"{wheel.name} carries {len(members)} extension members; "
                    "expected exactly one"
                )
            return archive.read(members[0]), members[0]
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        return None, f"could not read {wheel.name}: {exc}"


def _via_maturin(env: Environment) -> NativeOutcome:
    """Build a wheel with maturin, extract the extension, place, verify."""
    maturin = env.toolchain.maturin
    if maturin is None:
        return NativeOutcome(
            strategy="maturin",
            verdict=ArtifactVerdict(path=env.native_path),
            detail="maturin was not found on PATH or in the virtual environment",
        )
    started = time.time()
    build = _run_capture(
        (str(maturin), "build", "--release"),
        cwd=str(env.repo_root),
        env=env.cargo_env(),
        timeout=_MATURIN_TIMEOUT_S,
    )
    if not build.ok:
        return NativeOutcome(
            strategy="maturin",
            verdict=ArtifactVerdict(path=env.native_path),
            build=build,
            detail=build.detail or "maturin build failed",
        )
    wheel, reason = newest_wheel(env.wheel_dir, not_before=started)
    if wheel is None:
        return NativeOutcome(
            strategy="maturin",
            verdict=ArtifactVerdict(path=env.native_path),
            build=build,
            detail=reason,
        )
    payload, label = _extract_extension(wheel)
    if payload is None:
        return NativeOutcome(
            strategy="maturin",
            verdict=ArtifactVerdict(path=env.native_path),
            build=build,
            detail=label,
        )
    verdict, placed, restored = _place_and_verify(
        env, payload, source_label=f"{wheel.name}:{label}"
    )
    return NativeOutcome(
        strategy="maturin",
        verdict=verdict,
        build=build,
        placed=placed,
        restored=restored,
        detail=verdict.detail,
    )


def _via_cargo(env: Environment, *, locked: bool) -> NativeOutcome:
    """Build the workspace with cargo, copy the extension, place, verify."""
    build = build_workspace(env, locked=locked)
    if not build.ok:
        return NativeOutcome(
            strategy="cargo",
            verdict=ArtifactVerdict(path=env.native_path),
            build=build,
            detail=build.detail or "cargo workspace build failed",
        )
    produced = env.target_dir / "release" / _CARGO_LIB_NAME
    if not produced.is_file():
        return NativeOutcome(
            strategy="cargo",
            verdict=ArtifactVerdict(path=env.native_path),
            build=build,
            detail=f"cargo produced no {_CARGO_LIB_NAME} in {produced.parent}",
        )
    try:
        payload = produced.read_bytes()
    except OSError as exc:
        return NativeOutcome(
            strategy="cargo",
            verdict=ArtifactVerdict(path=env.native_path),
            build=build,
            detail=f"could not read {produced}: {exc}",
        )
    verdict, placed, restored = _place_and_verify(
        env, payload, source_label=str(produced)
    )
    return NativeOutcome(
        strategy="cargo",
        verdict=verdict,
        build=build,
        placed=placed,
        restored=restored,
        detail=verdict.detail,
    )


def install_native(
    env: Environment, *, strategy: str = "auto", locked: bool = False
) -> NativeOutcome:
    """Produce, place, and verify the Python extension.

    Args:
        env: The resolved environment.
        strategy: ``auto`` tries maturin and falls back to cargo;
            ``maturin`` or ``cargo`` forces one path.
        locked: Pass ``--locked`` to cargo. Maturin is not given the flag
            because its cargo passthrough differs across versions; cargo
            honours ``Cargo.lock`` by default in either case, and
            ``--locked`` only asserts that it is unchanged.

    Returns:
        A ``NativeOutcome`` naming the strategy that produced the final
        artifact. Success is reported only when the artifact contract
        passed; a rejected strategy's failure is preserved in ``detail``.

    Raises:
        ValueError: When ``strategy`` is not a recognised name. This is a
            caller error, not an environment condition.
    """
    if strategy not in _STRATEGIES:
        raise ValueError(
            f"unknown strategy {strategy!r}; expected one of {', '.join(_STRATEGIES)}"
        )
    if strategy == "maturin":
        return _via_maturin(env)
    if strategy == "cargo":
        return _via_cargo(env, locked=locked)
    first = _via_maturin(env)
    if first.ok:
        return first
    sys.stderr.write(
        f"cgbuild: maturin path did not produce a verified artifact "
        f"({first.detail or first.verdict.describe()}); trying cargo\n"
    )
    second = _via_cargo(env, locked=locked)
    combined = f"maturin: {first.detail or first.verdict.describe()}"
    if second.detail:
        combined = f"{combined}; cargo: {second.detail}"
    return NativeOutcome(
        strategy=second.strategy,
        verdict=second.verdict,
        build=second.build,
        placed=second.placed,
        restored=second.restored or first.restored,
        detail=combined,
    )
