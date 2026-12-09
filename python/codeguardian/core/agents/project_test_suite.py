"""Project test suite agent.

Deterministic. Runs the project's own test suite inside the sandbox
after the pipeline completes. A failing baseline means the project was
already broken before the refactor; a passing baseline means the
project is healthy and the refactor is safe to apply.

Scope (Option 1, baseline health check): the suite runs against the
unmodified clone. sandbox_verify already covers the spliced candidate
via the characterization test. Running project tests against the
spliced candidate is a future phase (Option 2) that requires the
`apply` flag to be plumbed through the daemon.

Python/pytest only. Non-Python test runners refuse with
`unsupported_test_runner`; a later phase widens the surface.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from codeguardian.core.agents._verifier_common import (
    ExecutionOutcome,
    SandboxExecutor,
)

__all__ = [
    "ProjectTestSuiteAgent",
    "ProjectTestSuiteInput",
    "ProjectTestSuiteResult",
]


_PYTEST_ALIASES = frozenset({"pytest", "python -m pytest", "python3 -m pytest"})

_IGNORE_FLAGS = (
    "--ignore=cg_characterization_test.py",
    "--ignore=tester_validate.py",
)

_TEST_COUNT_RE = re.compile(r"(\d+)\s+passed", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ProjectTestSuiteInput:
    """Input to the project test suite agent.

    Attributes:
        clone_root: The clone root the sandbox is bound to.
        test_roots: Directories or files to run pytest against, as
            discovered by recon. Empty means "run from the clone root".
        test_command: The command string recon detected, or None when
            no framework was identified. Python/pytest aliases are
            accepted; anything else refuses with
            ``unsupported_test_runner``.
        sandbox_executor: The sandbox executor to run the suite in.
            Required; when None the agent refuses with
            ``sandbox_unavailable``.
        timeout_s: Wall-clock budget for the pytest run.
    """

    clone_root: Path
    test_roots: tuple[str, ...] = ()
    test_command: str | None = None
    sandbox_executor: SandboxExecutor | None = None
    timeout_s: float = 300.0


@dataclass(frozen=True, slots=True)
class ProjectTestSuiteResult:
    """Output of the project test suite agent.

    Attributes:
        passed: True when the suite exited cleanly.
        refused: True when the agent could not run the suite.
        exit_code: The process exit code, or None on refusal.
        summary: One-line human-readable summary.
        stdout_tail: Last 1000 characters of stdout, or empty.
        stderr_tail: Last 1000 characters of stderr, or empty.
        total_tests: The number of tests pytest reported as passed,
            parsed from its output, or None when not detectable.
        refusal_reason: A stable identifier when ``refused`` is True.
    """

    passed: bool
    refused: bool
    exit_code: int | None
    summary: str
    stdout_tail: str = ""
    stderr_tail: str = ""
    total_tests: int | None = None
    refusal_reason: str | None = None


class ProjectTestSuiteAgent:
    """Deterministic project test suite agent."""

    name = "project_test_suite"
    phase = "project_test_suite"
    is_deterministic = True
    requires_tools: tuple[str, ...] = ()
    can_refuse = True
    prompt_role: str | None = None
    prompt_version: str | None = None

    async def run(self, input: ProjectTestSuiteInput) -> ProjectTestSuiteResult:
        """Run the project's test suite inside the sandbox."""
        if input.sandbox_executor is None:
            return ProjectTestSuiteResult(
                passed=False,
                refused=True,
                exit_code=None,
                summary="no sandbox available; cannot run project test suite",
                refusal_reason="sandbox_unavailable",
            )

        if input.test_command is not None and input.test_command not in _PYTEST_ALIASES:
            return ProjectTestSuiteResult(
                passed=False,
                refused=True,
                exit_code=None,
                summary=f"unsupported test runner: {input.test_command!r}",
                refusal_reason="unsupported_test_runner",
            )

        argv = [
            "python3",
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            *_IGNORE_FLAGS,
            *input.test_roots,
        ]

        try:
            outcome = input.sandbox_executor.run(argv, timeout_s=input.timeout_s)
        except Exception as exc:
            return ProjectTestSuiteResult(
                passed=False,
                refused=True,
                exit_code=None,
                summary=f"sandbox execution failed: {exc}",
                refusal_reason="sandbox_exec_failed",
            )

        return _classify_outcome(outcome)


def _classify_outcome(outcome: ExecutionOutcome) -> ProjectTestSuiteResult:
    """Translate a pytest outcome into the result shape."""
    exit_code = outcome.exit_code
    passed = exit_code == 0
    stdout = (outcome.stdout or "").strip()
    stderr = (outcome.stderr or "").strip()
    total_tests = _parse_passed_count(stdout)
    if passed:
        summary = f"project test suite passed ({total_tests or '?'} tests)"
    else:
        summary = f"project test suite failed (exit={exit_code})"
    return ProjectTestSuiteResult(
        passed=passed,
        refused=False,
        exit_code=exit_code,
        summary=summary,
        stdout_tail=stdout[-1000:],
        stderr_tail=stderr[-1000:],
        total_tests=total_tests,
        refusal_reason=None,
    )


def _parse_passed_count(stdout: str) -> int | None:
    """Return the integer in the first 'N passed' summary line, or None."""
    match = _TEST_COUNT_RE.search(stdout)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None
