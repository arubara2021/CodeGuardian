"""Build a distributable wheel and prove it installs and imports cleanly.

Two artifacts, two backends, no injection:

* **platform** (default) — ``maturin build --release`` produces a wheel
  tagged for this interpreter and platform with the compiled extension
  already inside. This is the distributable.
* **pure** (``--pure``) — hatchling builds ``python/`` into a
  ``py3-none-any`` wheel with no extension. Useful for a Python-only
  install; native features are unavailable and the proof says so.

Injecting the ``.so`` into the hatchling wheel was considered and
rejected. A ``py3-none-any`` filename and ``Tag:`` field assert the wheel
runs anywhere; a platform-specific extension makes that assertion false,
and an installer would accept it on a platform it cannot run on. Maturin
already produces the correctly tagged artifact, so there is nothing to
inject.

**The proof is the point.** A wheel that exists is not a wheel that
works. A missing extension member, a wrong package layout, or an omitted
data file all produce a file that looks correct and fails on a user's
machine. This module creates a throwaway virtual environment, installs
the wheel into it, and imports the package there. That costs seconds and
catches every one of those.

The proof installs with ``--no-deps`` by default, because the question
being answered is "does this wheel contain and expose the extension",
not "does the dependency tree resolve". A missing third-party import is
reported as its own outcome rather than as a pass or a crash.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .artifacts import newest_wheel
from .env import Environment
from .rust import BuildResult

__all__ = ["WheelOutcome", "build_wheel"]

_MATURIN_TIMEOUT_S = 1800.0
_PIP_TIMEOUT_S = 900.0
_VENV_TIMEOUT_S = 300.0
_PROBE_TIMEOUT_S = 120.0

_NATIVE_PROBE = """
import importlib, json
mod = importlib.import_module("codeguardian._native")
print(json.dumps({
    "file": mod.__file__ or "",
    "symbols": sorted(n for n in dir(mod) if not n.startswith("_")),
}))
"""

_PURE_PROBE = """
import importlib, importlib.util, json
importlib.import_module("codeguardian")
spec = importlib.util.find_spec("codeguardian._native")
print(json.dumps({"native_present": spec is not None}))
"""


@dataclass(frozen=True, slots=True)
class WheelOutcome:
    """The result of building a wheel and proving it in a clean environment.

    Attributes:
        kind: ``platform`` or ``pure``.
        wheel: The produced wheel path, or ``None`` when none was built.
        build: The build command's result.
        proof: One of ``ok``, ``deps_missing``, ``failed``, ``skipped``.
            ``deps_missing`` is not a pass: the wheel installed but a
            third-party import failed, so the extension was not reached.
        proof_detail: Evidence for the proof outcome, including the
            missing module name when one was identified.
        symbols: Public names the installed extension exported.
    """

    kind: str
    wheel: Path | None = None
    build: BuildResult | None = None
    proof: str = "skipped"
    proof_detail: str = ""
    symbols: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """True when a wheel was built and its proof passed."""
        return self.wheel is not None and self.proof == "ok"

    def describe(self) -> str:
        """Return a one-line summary for a build log."""
        name = self.wheel.name if self.wheel is not None else "no wheel"
        return f"{self.kind}: {name} (proof={self.proof})"


def _run(
    argv: tuple[str, ...],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: float = _PIP_TIMEOUT_S,
    stream: bool = False,
) -> BuildResult:
    """Run a short command, optionally forwarding its output live."""
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=str(cwd),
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
            if stream:
                sys.stderr.write(line)
            lines.append(line.rstrip("\n"))
        proc.stdout.close()
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return BuildResult(
            command=argv,
            exit_code=124,
            duration_ms=int((time.monotonic() - started) * 1000),
            output_tail="\n".join(lines[-40:]),
            detail=f"timed out after {timeout:.0f}s",
        )
    return BuildResult(
        command=argv,
        exit_code=int(code),
        duration_ms=int((time.monotonic() - started) * 1000),
        output_tail="\n".join(lines[-40:]),
    )


def _build_platform(env: Environment) -> tuple[Path | None, BuildResult, str]:
    """Build the platform wheel with maturin."""
    maturin = env.toolchain.maturin
    if maturin is None:
        return (
            None,
            BuildResult(
                command=("maturin",),
                exit_code=127,
                duration_ms=0,
                detail="maturin was not found; run: pip install 'maturin>=1.7,<2'",
            ),
            "maturin unavailable",
        )
    started = time.time()
    result = _run(
        (str(maturin), "build", "--release"),
        cwd=env.repo_root,
        env=env.cargo_env(),
        timeout=_MATURIN_TIMEOUT_S,
        stream=True,
    )
    if not result.ok:
        return None, result, result.detail or "maturin build failed"
    wheel, reason = newest_wheel(env.wheel_dir, not_before=started)
    return wheel, result, reason


def _build_pure(
    env: Environment, out_dir: Path
) -> tuple[Path | None, BuildResult, str]:
    """Build the pure-Python wheel from ``python/`` with hatchling via pip."""
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    result = _run(
        (
            str(env.toolchain.python),
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--wheel-dir",
            str(out_dir),
            str(env.python_source),
        ),
        cwd=env.repo_root,
        timeout=_MATURIN_TIMEOUT_S,
        stream=True,
    )
    if not result.ok:
        return None, result, result.detail or "hatchling wheel build failed"
    wheel, reason = newest_wheel(out_dir, not_before=started)
    return wheel, result, reason


def _prove(
    env: Environment, wheel: Path, *, kind: str, with_deps: bool
) -> tuple[str, str, tuple[str, ...]]:
    """Install the wheel into a throwaway venv and import it there."""
    import json

    workspace = Path(tempfile.mkdtemp(prefix="cgbuild-proof-"))
    try:
        venv_dir = workspace / "venv"
        created = _run(
            (str(env.toolchain.python), "-m", "venv", str(venv_dir)),
            cwd=env.repo_root,
            timeout=_VENV_TIMEOUT_S,
        )
        if not created.ok:
            return "failed", created.detail or created.output_tail, ()
        interp = venv_dir / "bin" / "python"
        if not interp.is_file():
            interp = venv_dir / "Scripts" / "python.exe"
        if not interp.is_file():
            return "failed", f"no interpreter in {venv_dir}", ()
        install_argv = [str(interp), "-m", "pip", "install", "--quiet"]
        if not with_deps:
            install_argv.append("--no-deps")
        install_argv.append(str(wheel))
        installed = _run(
            tuple(install_argv), cwd=workspace, timeout=_PIP_TIMEOUT_S, stream=True
        )
        if not installed.ok:
            return "failed", installed.detail or installed.output_tail, ()
        probe = _run(
            (str(interp), "-c", _NATIVE_PROBE if kind == "platform" else _PURE_PROBE),
            cwd=workspace,
            timeout=_PROBE_TIMEOUT_S,
        )
        if not probe.ok:
            tail = probe.output_tail
            marker = "No module named "
            if marker in tail:
                missing = tail.split(marker, 1)[1].strip().splitlines()[0]
                detail = (
                    f"installed, but a runtime dependency is absent: {missing}. "
                    "Re-run with --with-deps for a full proof."
                )
                return "deps_missing", detail, ()
            return "failed", tail or "import probe failed", ()
        try:
            payload = json.loads(probe.output_tail.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return "failed", f"probe emitted non-JSON output: {probe.output_tail}", ()
        if kind == "pure":
            if payload.get("native_present"):
                return (
                    "failed",
                    "pure wheel unexpectedly contains the native extension",
                    (),
                )
            return "ok", "pure wheel imports; native features unavailable", ()
        symbols = tuple(str(name) for name in payload.get("symbols", ()))
        return "ok", str(payload.get("file", "")), symbols
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def build_wheel(
    env: Environment,
    *,
    pure: bool = False,
    prove: bool = True,
    with_deps: bool = False,
    out_dir: Path | None = None,
) -> WheelOutcome:
    """Build a wheel and, unless disabled, prove it in a clean environment.

    Args:
        env: The resolved environment.
        pure: Build the hatchling ``py3-none-any`` wheel instead of the
            maturin platform wheel.
        prove: Install into a throwaway venv and import. Skipping this
            reports ``proof="skipped"``, which is not a pass.
        with_deps: Install the full dependency tree during the proof.
        out_dir: Where a pure wheel is written. Defaults to the cargo
            target's wheel directory.

    Returns:
        A ``WheelOutcome``. Success requires both a produced wheel and a
        passed proof; a built wheel with a skipped proof is not ``ok``.
    """
    kind = "pure" if pure else "platform"
    if pure:
        target_dir = out_dir or env.wheel_dir
        wheel, build, reason = _build_pure(env, target_dir)
    else:
        wheel, build, reason = _build_platform(env)
    if wheel is None:
        return WheelOutcome(kind=kind, build=build, proof="failed", proof_detail=reason)
    if not prove:
        return WheelOutcome(
            kind=kind,
            wheel=wheel,
            build=build,
            proof="skipped",
            proof_detail="proof disabled; the wheel was not installed anywhere",
        )
    proof, detail, symbols = _prove(env, wheel, kind=kind, with_deps=with_deps)
    return WheelOutcome(
        kind=kind,
        wheel=wheel,
        build=build,
        proof=proof,
        proof_detail=detail,
        symbols=symbols,
    )
