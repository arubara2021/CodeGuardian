"""Pre-release verification. Refuses a dirty tree, a version drift, or a red gate.

Check-only by default: it prints the tag it *would* create and creates
nothing. ``--tag`` is the explicit opt-in, and it is still refused when any
check fails. A release script that tags on a red gate is worse than no
release script, because the tag is the artifact people trust.

The gate is real, not asserted. It runs ruff and the cross-phase sweep in
this process and reads their exit codes. ``--full-gate`` adds the pytest
suite. A skipped section is reported; ``--strict`` makes it fatal.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from cgbuild import BuildError, Environment

__all__ = ["build_parser", "main"]

_VERSION_RE = re.compile(r'^version\s*=\s*"([^"]+)"', re.MULTILINE)
_DUNDER_RE = re.compile(r'__version__\s*=\s*"([^"]+)"')


def _run(argv: Sequence[str], cwd: Path, timeout: float = 900.0) -> tuple[int, str]:
    """Run a command and return its exit code and merged output tail."""
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    merged = "\n".join(p.strip() for p in (proc.stdout, proc.stderr) if p.strip())
    return int(proc.returncode), "\n".join(merged.splitlines()[-25:])


def _versions(root: Path) -> dict[str, str | None]:
    """Read the declared version from every authoritative location."""
    found: dict[str, str | None] = {}
    version_py = root / "python" / "codeguardian" / "version.py"
    if version_py.is_file():
        match = _DUNDER_RE.search(version_py.read_text(encoding="utf-8"))
        found["version.py"] = match.group(1) if match else None
    else:
        found["version.py"] = None
    for label, relative in (
        ("pyproject.toml", "pyproject.toml"),
        ("python/pyproject.toml", "python/pyproject.toml"),
        ("rust/Cargo.toml", "rust/Cargo.toml"),
    ):
        path = root / relative
        if not path.is_file():
            found[label] = None
            continue
        match = _VERSION_RE.search(path.read_text(encoding="utf-8"))
        found[label] = match.group(1) if match else None
    return found


def build_parser() -> argparse.ArgumentParser:
    """Construct the release checker's argument parser."""
    parser = argparse.ArgumentParser(
        prog="codeguardian-release",
        description="Verify release readiness. Check-only unless --tag is passed.",
    )
    parser.add_argument(
        "--tag",
        action="store_true",
        help="Create the annotated tag if every check passes.",
    )
    parser.add_argument(
        "--full-gate", action="store_true", help="Also run the pytest suite."
    )
    parser.add_argument(
        "--strict", action="store_true", help="Treat a skipped section as fatal."
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Permit an uncommitted tree. Never implied by --tag.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Verify release readiness and optionally tag; return an exit code."""
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        env = Environment.detect()
    except BuildError as exc:
        sys.stderr.write(f"release: {exc}\n")
        return 2
    root = env.repo_root
    checks: list[dict[str, object]] = []

    code, out = _run(["git", "status", "--porcelain"], root, timeout=30)
    dirty = bool(out.strip())
    checks.append(
        {
            "check": "clean-tree",
            "ok": code == 0 and (not dirty or args.allow_dirty),
            "detail": out.strip()[:400] or "clean",
        }
    )

    versions = _versions(root)
    distinct = {v for v in versions.values() if v}
    version_ok = len(distinct) == 1 and None not in versions.values()
    checks.append(
        {
            "check": "version-consistency",
            "ok": version_ok,
            "detail": json.dumps(versions, sort_keys=True),
        }
    )

    changelog = root / "CHANGELOG.md"
    checks.append(
        {
            "check": "changelog",
            "ok": changelog.is_file() and changelog.stat().st_size > 0,
            "detail": str(changelog),
        }
    )

    code, out = _run(
        [sys.executable, "-m", "ruff", "check", "python/", "tests/", "scripts/"], root
    )
    checks.append({"check": "ruff", "ok": code == 0, "detail": out})

    sweep = [sys.executable, str(root / "scripts" / "integration_phase.py")]
    if args.strict:
        sweep.append("--strict")
    code, out = _run(sweep, root)
    checks.append({"check": "cross-phase", "ok": code == 0, "detail": out})

    if args.full_gate:
        code, out = _run(
            [sys.executable, "-m", "pytest", "tests/", "-q"], root, timeout=3600
        )
        checks.append({"check": "pytest", "ok": code == 0, "detail": out})

    ok = all(bool(item["ok"]) for item in checks)
    tag = f"v{next(iter(distinct))}" if len(distinct) == 1 else None
    payload: dict[str, object] = {
        "ok": ok,
        "tag": tag,
        "tagged": False,
        "checks": checks,
    }
    if args.tag:
        if not ok or tag is None:
            payload["detail"] = (
                "refusing to tag: a check failed or the version is ambiguous"
            )
        else:
            code, out = _run(
                ["git", "tag", "-a", tag, "-m", f"CodeGuardian {tag}"], root, timeout=60
            )
            payload["tagged"] = code == 0
            payload["detail"] = out
            ok = ok and code == 0
            payload["ok"] = ok
    if args.as_json:
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    else:
        for item in checks:
            state = "ok  " if item["ok"] else "FAIL"
            sys.stderr.write(f"  {state} {item['check']}\n")
            if not item["ok"]:
                sys.stderr.write(f"       {item['detail']}\n")
        sys.stderr.write(
            f"release: {'READY' if ok else 'BLOCKED'}"
            + (f" (tag {tag})" if tag else "")
            + (" [tagged]" if payload["tagged"] else " [check-only]")
            + "\n"
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
