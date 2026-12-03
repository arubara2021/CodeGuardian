"""Preflight gate for the CodeGuardian Python control plane.

Run before restarting the daemon or installing the Rust binary:

    python scripts/preflight.py

Three checks, in failure-cost order:
1. Syntax   - every module under python/codeguardian must parse. Catches
              IndentationError-class defects before a detached daemon
              spawn hides them inside a log file.
2. Contract - every declared runtime dependency must import. Catches
              ad-hoc venv drift where PYTHONPATH masks missing installs.
3. Wiring   - the daemon composition root and every provider adapter
              must import. Defuses the lazy-import landmine where the
              first real API key would crash inside a worker thread.

Exit code 0 means all checks passed; 1 means at least one failed.
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = REPO_ROOT / "python" / "codeguardian"
sys.path.insert(0, str(REPO_ROOT / "python"))

REQUIRED_MODULES = [
    "anthropic",
    "openai",
    "langgraph",
    "langsmith",
    "mcp",
    "tomli_w",
    "keyring",
    "yaml",
    "sqlite_vec",
    "httpx",
    "jsonschema",
]

WIRING_MODULES = [
    "codeguardian.cli.rpc",
    "codeguardian.cli.wiring",
    "codeguardian.cli.daemon",
    "codeguardian.cli.main",
    "codeguardian.core.providers.anthropic_model",
    "codeguardian.core.providers.openai_model",
    "codeguardian.core.providers.deepseek_model",
    "codeguardian.core.providers.openai_compatible",
]


def check_syntax() -> list[str]:
    """Parse every package module; return one line per syntax failure."""
    failures: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        try:
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            failures.append(f"{path.relative_to(REPO_ROOT)}:{exc.lineno}: {exc.msg}")
    return failures


def check_imports(modules: list[str]) -> list[str]:
    """Import each module; return one line per import failure."""
    failures: list[str] = []
    for name in modules:
        try:
            importlib.import_module(name)
        except Exception as exc:
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
    return failures


def main() -> int:
    ok = True
    for label, failures in (
        ("syntax", check_syntax()),
        ("runtime contract", check_imports(REQUIRED_MODULES)),
        ("daemon wiring", check_imports(WIRING_MODULES)),
    ):
        if failures:
            ok = False
            print(f"FAIL {label}")
            for line in failures:
                print(f"  {line}")
        else:
            print(f"PASS {label}")
    print("preflight:", "OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
