"""Tests for the project test suite agent."""

from __future__ import annotations

from pathlib import Path

import pytest
from codeguardian.core.agents._verifier_common import ExecutionOutcome
from codeguardian.core.agents.project_test_suite import (
    ProjectTestSuiteAgent,
    ProjectTestSuiteInput,
    _parse_passed_count,
)


class _FakeSandbox:
    """SandboxExecutor with a queue of pre-baked outcomes."""

    def __init__(self) -> None:
        self._queue: list[ExecutionOutcome] = []
        self.calls: list[list[str]] = []

    def queue(self, exit_code: int, stdout: str = "", stderr: str = "") -> None:
        self._queue.append(
            ExecutionOutcome(exit_code=exit_code, stdout=stdout, stderr=stderr)
        )

    def run(self, argv: list[str], *, timeout_s: float = 120.0) -> ExecutionOutcome:
        self.calls.append(list(argv))
        if not self._queue:
            raise RuntimeError("fake sandbox has no queued outcome")
        return self._queue.pop(0)


@pytest.fixture
def sandbox() -> _FakeSandbox:
    return _FakeSandbox()


def _input(sandbox: _FakeSandbox, **overrides) -> ProjectTestSuiteInput:
    defaults = {
        "clone_root": Path("/tmp"),
        "test_roots": (),
        "test_command": None,
        "sandbox_executor": sandbox,
        "timeout_s": 60.0,
    }
    defaults.update(overrides)
    return ProjectTestSuiteInput(**defaults)


class TestRefusals:
    async def test_no_sandbox_refuses(self) -> None:
        result = await ProjectTestSuiteAgent().run(
            _input(_FakeSandbox(), sandbox_executor=None)
        )
        assert result.refused is True
        assert result.passed is False
        assert result.refusal_reason == "sandbox_unavailable"
        assert result.exit_code is None

    async def test_unsupported_runner_refuses(self, sandbox: _FakeSandbox) -> None:
        result = await ProjectTestSuiteAgent().run(
            _input(sandbox, test_command="npm test")
        )
        assert result.refused is True
        assert result.refusal_reason == "unsupported_test_runner"
        assert sandbox.calls == []

    async def test_executor_raise_refuses(self) -> None:
        class _RaisingSandbox:
            def run(self, argv, *, timeout_s=120.0):
                raise RuntimeError("boom")

        result = await ProjectTestSuiteAgent().run(
            _input(_RaisingSandbox())  # type: ignore[arg-type]
        )
        assert result.refused is True
        assert result.refusal_reason == "sandbox_exec_failed"


class TestOutcomes:
    async def test_passing_suite(self, sandbox: _FakeSandbox) -> None:
        sandbox.queue(exit_code=0, stdout="3 passed in 0.21s")
        result = await ProjectTestSuiteAgent().run(_input(sandbox))
        assert result.passed is True
        assert result.refused is False
        assert result.exit_code == 0
        assert result.total_tests == 3
        assert "passed" in result.summary

    async def test_failing_suite(self, sandbox: _FakeSandbox) -> None:
        sandbox.queue(
            exit_code=1,
            stdout="1 passed, 1 failed",
            stderr="AssertionError: assert 1 == 2",
        )
        result = await ProjectTestSuiteAgent().run(_input(sandbox))
        assert result.passed is False
        assert result.refused is False
        assert result.exit_code == 1
        assert "failed" in result.summary
        assert "AssertionError" in result.stderr_tail

    async def test_test_roots_are_forwarded(self, sandbox: _FakeSandbox) -> None:
        sandbox.queue(exit_code=0, stdout="5 passed")
        await ProjectTestSuiteAgent().run(_input(sandbox, test_roots=("tests", "src")))
        assert len(sandbox.calls) == 1
        argv = sandbox.calls[0]
        assert "tests" in argv
        assert "src" in argv

    async def test_default_runner_used_when_command_none(
        self, sandbox: _FakeSandbox
    ) -> None:
        sandbox.queue(exit_code=0, stdout="1 passed")
        await ProjectTestSuiteAgent().run(_input(sandbox, test_command=None))
        assert sandbox.calls[0][:3] == ["python3", "-m", "pytest"]

    async def test_pytest_alias_accepted(self, sandbox: _FakeSandbox) -> None:
        sandbox.queue(exit_code=0, stdout="1 passed")
        await ProjectTestSuiteAgent().run(_input(sandbox, test_command="pytest"))
        assert sandbox.calls[0][:3] == ["python3", "-m", "pytest"]


class TestParsePassedCount:
    def test_parses_single_digit(self) -> None:
        assert _parse_passed_count("3 passed in 0.21s") == 3

    def test_parses_with_other_counts(self) -> None:
        assert _parse_passed_count("5 passed, 1 failed") == 5

    def test_returns_none_when_absent(self) -> None:
        assert _parse_passed_count("no tests ran") is None

    def test_returns_none_on_empty(self) -> None:
        assert _parse_passed_count("") is None
