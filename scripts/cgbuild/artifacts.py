"""The artifact contract: what "built" means, asserted rather than assumed.

A build that runs cargo and exits zero has not proved anything about the
file a user will import. This module owns four assertions:

1. the artifact exists at the path the package imports from;
2. it loads in the interpreter that will actually use it;
3. it exports every symbol the Python bridge calls;
4. its bytes match the artifact the build just produced.

The third is the one usually skipped and the one that catches the worst
class of bug. A ``.so`` can exist, load, and be missing a symbol because
it was built from an older commit or a different feature set. The bridge
then fails deep inside a run with an AttributeError that says nothing
about the build. Checking the exported names here turns that into a
clear failure at the moment the mistake was made.

**Freshness is not decided here.** Cargo already tracks source content,
dependency versions, features, and compiler version, and its own
fingerprint knows when a rebuild is needed. Two cheaper keys were tried
and both are wrong: modification time is bumped by ``cargo fmt`` on files
whose compiled output is identical, and a whitespace-stripped source hash
is tripped by rustfmt removing a trailing comma when it collapses a
multi-line construct — a token change with no effect on codegen. So the
build asks cargo to build, and this module verifies the result.

**Loading is checked in a subprocess.** An extension already imported by
this process is cached in ``sys.modules``; replacing the file on disk and
re-importing would return the old module and report success. A fresh
interpreter is the only honest way to prove the new artifact loads.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .env import Environment

__all__ = [
    "NATIVE_MODULE",
    "NATIVE_SYMBOLS",
    "NATIVE_TARGET_NAME",
    "ArtifactVerdict",
    "newest_wheel",
    "verify_native",
]

NATIVE_MODULE = "codeguardian._native"
NATIVE_TARGET_NAME = "_native.abi3.so"

NATIVE_SYMBOLS: frozenset[str] = frozenset(
    {
        "KernelError",
        "PyCPG",
        "build_graph",
        "check_plugin_permissions",
        "check_sandbox_spec",
        "compute_blast",
        "detect_host_limits",
        "echo",
        "graph_summary",
        "kernel_version",
        "list_languages",
        "load_grammar",
    }
)
"""Every name the Python bridge calls across the PyO3 boundary.

A superset is fine: a new binding does not break an old caller. A missing
name is a broken bridge, so the check is containment, not equality.
"""

_PROBE_TIMEOUT_S = 60.0
_PROBE = """
import importlib, json
mod = importlib.import_module("codeguardian._native")
print(json.dumps({
    "file": mod.__file__ or "",
    "symbols": sorted(n for n in dir(mod) if not n.startswith("_")),
}))
"""


@dataclass(frozen=True, slots=True)
class ArtifactVerdict:
    """The outcome of every assertion, named individually.

    A bare boolean cannot tell an operator which of four checks failed,
    so each is a field and ``detail`` carries the evidence.

    Attributes:
        path: The artifact that was checked.
        exists: Whether the file is present.
        loads: Whether a fresh interpreter imported it successfully.
        symbols: The public names the loaded module exported.
        missing_symbols: Expected names the module did not export.
        matches_source: Byte equality against the produced artifact, or
            ``None`` when no produced artifact was supplied. ``None`` is
            not a pass; it means the check did not run.
        loaded_from: The file the interpreter actually imported, which is
            how a shadowing site-packages install becomes visible.
        detail: Human-readable evidence, including a probe's stderr.
    """

    path: Path
    exists: bool = False
    loads: bool = False
    symbols: tuple[str, ...] = ()
    missing_symbols: tuple[str, ...] = ()
    matches_source: bool | None = None
    loaded_from: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        """True only when every assertion that ran passed."""
        if not self.exists or not self.loads or self.missing_symbols:
            return False
        return self.matches_source is not False

    def describe(self) -> str:
        """Return a one-line summary naming the first failed assertion."""
        if not self.exists:
            return f"absent: {self.path}"
        if not self.loads:
            return f"does not load: {self.detail or 'no probe output'}"
        if self.missing_symbols:
            return f"missing symbols: {', '.join(self.missing_symbols)}"
        if self.matches_source is False:
            return "bytes differ from the artifact the build produced"
        return f"verified: {len(self.symbols)} symbols, {self.path.name}"


def newest_wheel(directory: Path, *, not_before: float) -> tuple[Path | None, str]:
    """Return the wheel a build just produced, rejecting a stale one.

    Maturin and pip both overwrite the same filename, so "newest by name"
    cannot distinguish a fresh wheel from a leftover. Modification time is
    the right signal here and the wrong one for source freshness: this
    selects among produced outputs, it does not guess whether source
    changed. One second of tolerance covers filesystem timestamp
    granularity.

    Returns ``(path, reason)``. Exactly one is meaningful.
    """
    if not directory.is_dir():
        return None, f"no wheel directory at {directory}"
    wheels = sorted(
        directory.glob("*.whl"), key=lambda item: item.stat().st_mtime, reverse=True
    )
    if not wheels:
        return None, f"no wheel was produced in {directory}"
    newest = wheels[0]
    if newest.stat().st_mtime < not_before - 1.0:
        return None, (
            f"newest wheel {newest.name} predates this build; "
            "refusing to place a stale artifact"
        )
    return newest, ""


def _tail(text: str, limit: int = 1200) -> str:
    """Return the last ``limit`` characters of a probe's stderr."""
    stripped = text.strip()
    return stripped if len(stripped) <= limit else stripped[-limit:]


def verify_native(
    env: Environment, *, expected: bytes | None = None, source_label: str = ""
) -> ArtifactVerdict:
    """Assert the placed extension exists, loads, exports, and matches.

    Args:
        env: The resolved environment. Its ``python`` is the interpreter
            the artifact must load in, and ``python/`` is prepended to
            PYTHONPATH so the check sees the tree, not site-packages.
        expected: The bytes the build produced. When supplied, byte
            equality is asserted. This is a comparison against a known
            output, not a guess about source freshness.
        source_label: Where ``expected`` came from, for the log.

    Returns:
        A verdict with every assertion recorded. Never raises: a probe
        that cannot run is a failed assertion with evidence, because a
        build script must report rather than crash.
    """
    path = env.native_path
    if not path.is_file():
        return ArtifactVerdict(
            path=path,
            detail="no artifact at the import path; run the native build",
        )
    try:
        proc = subprocess.run(
            [str(env.toolchain.python), "-c", _PROBE],
            cwd=str(env.repo_root),
            env=env.probe_env(),
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ArtifactVerdict(
            path=path,
            detail=f"import probe timed out after {_PROBE_TIMEOUT_S:.0f}s",
        )
    except OSError as exc:
        return ArtifactVerdict(
            path=path, detail=f"could not run {env.toolchain.python}: {exc}"
        )
    if proc.returncode != 0:
        return ArtifactVerdict(
            path=path, exists=True, detail=_tail(proc.stderr) or "probe failed"
        )
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return ArtifactVerdict(
            path=path,
            exists=True,
            detail=f"probe emitted non-JSON output: {_tail(proc.stdout)}",
        )
    symbols = tuple(str(name) for name in payload.get("symbols", ()))
    missing = tuple(sorted(NATIVE_SYMBOLS.difference(symbols)))
    matches: bool | None = None
    detail = ""
    if expected is not None:
        try:
            matches = path.read_bytes() == expected
        except OSError as exc:
            matches = False
            detail = f"could not read placed artifact: {exc}"
        if matches is False and not detail:
            detail = f"placed bytes differ from {source_label or 'the build output'}"
    return ArtifactVerdict(
        path=path,
        exists=True,
        loads=True,
        symbols=symbols,
        missing_symbols=missing,
        matches_source=matches,
        loaded_from=str(payload.get("file", "")),
        detail=detail,
    )
