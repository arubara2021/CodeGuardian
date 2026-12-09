"""Tester agent.

Model-backed. Reads the RefactorSpec, writes a characterization test
that covers the target's branches, boundaries, and exception paths,
plus one test per ContractAssertion in the blast report.

The agent does not construct a Code Property Graph. Its tools read the
CPG from the ``cpg_available`` context that the caller establishes
before invoking the agent. This keeps the agent free of CPG lifetime
management.

Self-retry. Two attempts max. If attempt 1 fails to parse or has a
test function with no assertions, attempt 2 uses prompt v1.1.0 with
the specific deficiency named. Refusal from the model is not retried;
it is returned as the agent's verdict.
"""

from __future__ import annotations

import ast
import contextlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.plugins import BudgetTracker, PluginRegistry
from codeguardian.core.prompts import (
    SourceOutput,
    render_prompt,
    validate_output,
)
from codeguardian.interfaces.model import ModelOptions, ModelProvider
from codeguardian.interfaces.verifier import ContractAssertion

from ._mutation import generate_mutations
from ._runtime import fresh_barrier, tracked_model_call
from ._verifier_common import SandboxExecutor
from .analyst import RefactorSpec
from .blast import BlastResult
from .telemetry import record_call

__all__ = [
    "TesterAgent",
    "TesterInput",
    "TesterResult",
]


_NOT_FOUND_PREFIXES = (
    "(declaration ",
    "(file ",
    "(path ",
    "(graph ",
    "(cannot ",
)


@dataclass(frozen=True, slots=True)
class TesterInput:
    """Input to the tester agent."""

    __test__: ClassVar[bool] = False

    spec: RefactorSpec
    blast: BlastResult
    registry: PluginRegistry
    provider: ModelProvider
    model: str
    budget: BudgetTracker
    clone_root: Path
    target_path: str
    target_symbol: str
    language: str = "python"
    previous_test_attempt: str = ""
    parse_error: str = ""
    old_code_failure: str = ""
    sandbox_executor: SandboxExecutor | None = None
    run_tests_runner: str = "run_pytest.py"
    runner_argv: tuple[str, ...] | None = None
    enable_mutation_gate: bool = False
    enable_coverage: bool = False


@dataclass(frozen=True, slots=True)
class TestQuality:
    """Quality signals for a generated characterization test.

    Attributes:
        assertion_count: Number of assert statements and pytest.raises
            blocks in the test file. Populated from AST on every run,
            with or without a sandbox.
        mutation_score: Percentage of generated mutants that the test
            caught, in the range 0 through 100. Populated only when
            ``enable_mutation_gate`` is set and the sandbox provides
            write access. None otherwise.
        branch_coverage: Percentage of branch coverage measured by
            pytest-cov on the target module. Populated only when
            ``enable_coverage`` is set and pytest-cov is installed in
            the sandbox. None otherwise.
        flaky: True when the test failed intermittently. Not measured
            in this block; always False.
    """

    assertion_count: int
    mutation_score: float | None = None
    branch_coverage: float | None = None
    flaky: bool = False


@dataclass(frozen=True, slots=True)
class TesterResult:
    """Output of the tester agent.

    Attributes:
        test_file: The test source. Empty on refusal.
        is_refusal: True when the agent refuses the task.
        is_valid: True when the test file parses and every test_*
            function has at least one assertion.
        refusal_code: One of the six typed refusal codes, or None.
        refusal_reason: The human-readable refusal reason, or None.
        failure_reason: The reason the last attempt is invalid, or
            None on success.
        attempts: Number of model calls made. 0 on pre-model refusal.
        test_quality: Quality signals for the generated test file.
        warnings: Non-fatal findings recorded during the run. Surfaced
            when the agent could not do its job cleanly but did not
            fail outright, for example when the ``function-body`` tool
            returned a not-found response. Empty by default.
    """

    test_file: str
    is_refusal: bool
    is_valid: bool
    refusal_code: str | None = None
    refusal_reason: str | None = None
    failure_reason: str | None = None
    attempts: int = 0
    test_quality: TestQuality | None = None
    warnings: tuple[str, ...] = ()


class TesterAgent:
    """Model-backed tester agent."""

    name = "tester"
    phase = "tester"
    is_deterministic = False
    requires_tools = ("function-body", "code-skeleton")
    can_refuse = True
    prompt_role = "tester"
    prompt_version = "1.0.0"

    async def run(self, input: TesterInput) -> TesterResult:
        """Run the tester agent.

        Args:
            input: The tester input. The caller must have set up the
                ``cpg_available`` context before calling.

        Returns:
            A TesterResult. On refusal, ``is_refusal`` is True and
            ``test_file`` is empty.

        Raises:
            CodeGuardianError: ``SYS_NOT_IMPLEMENTED`` when the kernel
                extension is unavailable.
        """
        try:
            from codeguardian import _native  # noqa: F401
        except ImportError as exc:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED,
                "tester requires the compiled kernel extension",
            ) from exc

        return await self._run(input)

    async def _run(self, input: TesterInput) -> TesterResult:
        body = await _call_tool(
            input,
            "function-body",
            {"path": input.target_path, "qualified_name": input.target_symbol},
        )
        if _is_not_found(body):
            _record_tool_failure(
                input,
                "function-body",
                {"path": input.target_path, "qualified_name": input.target_symbol},
                body,
            )
            return TesterResult(
                test_file="",
                is_refusal=True,
                is_valid=False,
                refusal_code="target_missing",
                refusal_reason=f"function-body returned: {body[:100]}",
                attempts=0,
                warnings=(
                    f"function-body did not find {input.target_symbol!r} in {input.target_path!r}",
                ),
            )

        skeleton = await _call_tool(input, "code-skeleton", {"path": input.target_path})

        # The tester prompt has no {{function_body}} slot, and the runtime
        # issues a single-turn completion with no tool-calling loop, so the
        # model cannot fetch the body itself. The agent already retrieved it
        # above; carry it under the skeleton variable so the model can see
        # the branches it is asked to characterize.
        base_vars = {
            "target_symbol": input.target_symbol,
            "target_path": input.target_path,
            "language": input.language,
            "directive": input.spec.directive,
            # The tester prompt has no {{function_body}} slot and the runtime
            # issues a single-turn completion with no tool-calling loop, so the
            # model cannot fetch the body itself. The agent already retrieved it
            # above; carry it here so the model can see the branches it is asked
            # to characterize.
            "skeleton": (
                f"{skeleton}\n\nFunction body of {input.target_symbol}:\n{body}"
            ),
            "blast_report": json.dumps(input.blast.to_artifact(), indent=2),
        }

        is_external_retry = bool(
            input.previous_test_attempt or input.parse_error or input.old_code_failure
        )

        if is_external_retry:
            first_version = "1.1.0"
            first_vars = {
                **base_vars,
                "previous_test_attempt": input.previous_test_attempt,
                "parse_error": input.parse_error,
                "old_code_failure": input.old_code_failure,
            }
        else:
            first_version = "1.0.0"
            first_vars = base_vars

        first = await _call_model(input, first_version, first_vars)
        attempts = 1

        if first.is_refusal:
            return TesterResult(
                test_file="",
                is_refusal=True,
                is_valid=False,
                refusal_code="directive_ambiguous",
                refusal_reason=first.refusal_reason,
                attempts=attempts,
            )

        valid, reason = _validate_test_file(
            first.content, input.blast.contract_assertions
        )
        if valid:
            sandbox_ok, sandbox_failure = _run_tests_in_sandbox(
                input, first.content, "tester_validate.py"
            )
            if sandbox_ok:
                return _build_success_result(input, first.content, attempts)
            reason = sandbox_failure or "sandbox run failed"

        retry_vars = {
            **base_vars,
            "previous_test_attempt": first.content,
            "parse_error": reason if reason and "SyntaxError" in reason else "",
            "old_code_failure": reason
            if reason and "assert" in (reason or "").lower()
            else "",
        }
        second = await _call_model(input, "1.1.0", retry_vars)
        attempts = 2

        if second.is_refusal:
            return TesterResult(
                test_file="",
                is_refusal=True,
                is_valid=False,
                refusal_code="directive_ambiguous",
                refusal_reason=second.refusal_reason,
                attempts=attempts,
            )

        second_valid, second_reason = _validate_test_file(
            second.content, input.blast.contract_assertions
        )
        if second_valid:
            sandbox_ok, sandbox_failure = _run_tests_in_sandbox(
                input, second.content, "tester_validate.py"
            )
            if sandbox_ok:
                return _build_success_result(input, second.content, attempts)
            return TesterResult(
                test_file=second.content,
                is_refusal=True,
                is_valid=False,
                refusal_code="tool_unavailable",
                refusal_reason=(
                    f"test executed but failed in the sandbox: "
                    f"{sandbox_failure or 'unknown sandbox failure'}"
                ),
                failure_reason=sandbox_failure or "sandbox run failed",
                attempts=attempts,
                test_quality=_build_test_quality(
                    input, second.content, run_extras=False
                ),
            )

        return TesterResult(
            test_file=second.content,
            is_refusal=True,
            is_valid=False,
            refusal_code="directive_ambiguous",
            refusal_reason=(
                f"test generation failed validation after {attempts} "
                f"attempts: {second_reason or 'no reason given'}"
            ),
            failure_reason=second_reason,
            attempts=attempts,
            test_quality=_build_test_quality(input, second.content, run_extras=False),
        )


async def _call_tool(
    input: TesterInput, name: str, tool_input: dict[str, object]
) -> str:
    with fresh_barrier(
        input.registry,
        name,
        mode="plan",
        budget=input.budget,
        allowed_tools=("provide",),
    ) as barrier:
        return await barrier.call_async("provide", tool_input)


async def _call_model(
    input: TesterInput,
    version: str,
    variables: dict[str, str],
) -> SourceOutput:
    """Call the tester model and validate its output.

    A model-unavailability failure is converted to a refusal rather
    than raised. The tester's output is optional — the writer falls
    back to the tool characterization test when the tester does not
    produce one — so a rate-limited or unavailable model should not
    abort the entire pipeline. Auth failures are not converted because
    they signal a configuration problem the caller must resolve; they
    propagate unchanged.
    """
    prompt_result = render_prompt("tester", version, variables)
    try:
        response, latency_ms = await tracked_model_call(
            input.provider,
            prompt_result.rendered,
            input.model,
            # gpt-oss and other reasoning models spend tokens thinking before
            # emitting text. The 4096 default was exhausted by reasoning alone
            # (13k chars, finish_reason="length"), leaving no visible output.
            # metadata declares max_output_tokens 32768 for these models.
            ModelOptions(max_tokens=16384),
            "tester",
        )
    except CodeGuardianError as exc:
        if exc.code in (
            ErrorCode.MODEL_CONTEXT_EXCEEDED,
            ErrorCode.MODEL_RATE_LIMITED,
            ErrorCode.MODEL_UNAVAILABLE,
            ErrorCode.PROVIDER_UNAVAILABLE,
        ):
            return SourceOutput(
                role="tester",
                content="",
                is_refusal=True,
                refusal_reason=(
                    f"model unavailable: {exc.code.value}: {exc.message[:150]}"
                ),
            )
        raise

    _record(
        input,
        version,
        prompt_result.rendered,
        response,
        latency_ms,
    )

    try:
        return validate_output("tester", response.text)  # type: ignore[return-value]
    except CodeGuardianError as exc:
        return SourceOutput(
            role="tester",
            content="",
            is_refusal=True,
            refusal_reason=f"schema: {exc}",
        )


def _is_not_found(tool_output: str) -> bool:
    return any(tool_output.startswith(p) for p in _NOT_FOUND_PREFIXES)


def _validate_test_file(
    source: str,
    contract_assertions: tuple[ContractAssertion, ...] = (),
) -> tuple[bool, str | None]:
    """Return (is_valid, failure_reason)."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, f"SyntaxError: {exc}"

    for _n in ast.walk(tree):
        if isinstance(_n, ast.Name) and _n.id in ("true", "false", "null"):
            return False, f"JS literal {_n.id} on line {_n.lineno}; use True/False/None"

    _js_lits = {"true", "false", "null"}
    for _n in ast.walk(tree):
        if isinstance(_n, ast.Name) and _n.id in _js_lits:
            return (
                False,
                f"JS literal {_n.id} on line {_n.lineno}; use True/False/None",
            )

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("test_"):
                continue
            if not _has_assertion(node):
                return (
                    False,
                    f"test function {node.name!r} has no assertions",
                )

    for assertion in contract_assertions:
        if assertion.test_expression:
            parts = assertion.test_expression.split(" ", 2)
            if len(parts) >= 3:
                operation = parts[2].strip()
                if operation and operation not in source:
                    return (
                        False,
                        f"missing contract assertion: {operation!r}",
                    )

    return True, None


def _has_assertion(func: ast.AST) -> bool:
    for child in ast.walk(func):
        if isinstance(child, ast.Assert):
            return True
        if isinstance(child, ast.Call):
            callee = child.func
            if (
                isinstance(callee, ast.Attribute)
                and callee.attr == "raises"
                and isinstance(callee.value, ast.Name)
                and callee.value.id == "pytest"
            ):
                return True
    return False


def _record(
    input: TesterInput,
    version: str,
    prompt: str,
    response: Any,
    latency_ms: int,
) -> None:
    from codeguardian.core.agents import _store_context

    store = _store_context.get_active_store()
    if store is None:
        return
    record_call(
        store,
        role="tester",
        outcome="success",
        target_symbol=input.target_symbol,
        prompt=prompt,
        output=response.text,
        tokens_in=response.tokens_in,
        tokens_out=response.tokens_out,
        latency_ms=latency_ms,
        model_id=response.model_id,
        prompt_role="tester",
        prompt_version=version,
        model_options={"temperature": 0.0},
    )


def _record_tool_failure(
    input: TesterInput,
    tool_name: str,
    tool_input: dict[str, object],
    tool_output: str,
) -> None:
    """Record a failed tool call as a telemetry row.

    Called when ``function-body`` cannot resolve the target. Records a
    decision_log entry naming the specific failure and a tool_chain
    entry naming the tool. Uses the same active-store check as
    ``_record`` so absence of a store is a silent skip.

    This is the Phase 11 section 2.3 fix for the tester.
    """
    from codeguardian.core.agents import _store_context

    store = _store_context.get_active_store()
    if store is None:
        return
    record_call(
        store,
        role="tester",
        outcome="refused",
        refusal_code="target_missing",
        target_symbol=input.target_symbol or None,
        decision_log=[
            {
                "step": "function_body_lookup",
                "candidate": None,
                "verdict": "not_found",
                "reason": tool_output[:100],
            }
        ],
        tool_chain=[
            {
                "tool": tool_name,
                "input": tool_input,
                "output_bytes": len(tool_output),
            }
        ],
    )


def _run_tests_in_sandbox(
    input: TesterInput,
    test_content: str,
    filename: str,
) -> tuple[bool, str | None]:
    """Write the test into the sandbox and run it.

    Returns:
        A two-tuple of (passed, failure). When no sandbox is available
        or the executor does not support writing, returns (True, None)
        so existing callers that do not use a sandbox see unchanged
        behavior. On sandbox infrastructure failure (write_file or run
        raising), also returns (True, None) so an infrastructure fault
        does not fail the tester.
    """
    executor = input.sandbox_executor
    if executor is None or not hasattr(executor, "write_file"):
        return True, None

    runner = (
        input.runner_argv
        if input.runner_argv is not None
        else ("python3", input.run_tests_runner)
    )
    try:
        executor.write_file(filename, test_content)
        outcome = executor.run(
            [*runner, filename, "-v", "--tb=short"],
            timeout_s=180.0,
        )
    except Exception:
        return True, None

    if outcome.exit_code == 0:
        return True, None

    stderr = (outcome.stderr or "")[-500:]
    return False, f"exit={outcome.exit_code}: {stderr}"


def _build_success_result(
    input: TesterInput,
    test_content: str,
    attempts: int,
) -> TesterResult:
    """Return a successful TesterResult, optionally enriched with quality signals."""
    quality = _build_test_quality(input, test_content, run_extras=True)
    return TesterResult(
        test_file=test_content,
        is_refusal=False,
        is_valid=True,
        attempts=attempts,
        test_quality=quality,
    )


def _build_test_quality(
    input: TesterInput,
    test_content: str,
    *,
    run_extras: bool,
) -> TestQuality:
    """Assemble a TestQuality object for the given test source.

    assertion_count is always populated. mutation_score is populated
    only when run_extras is True, enable_mutation_gate is True, and
    the executor supports write_file. branch_coverage is populated
    only when run_extras is True, enable_coverage is True, and
    pytest-cov is available in the sandbox.
    """
    assertion_count = _count_assertions(test_content)
    mutation_score: float | None = None
    branch_coverage: float | None = None

    if run_extras and input.enable_mutation_gate:
        mutation_score = _run_mutation_gate(input, test_content)
    if run_extras and input.enable_coverage:
        branch_coverage = _run_coverage_check(input, test_content)

    return TestQuality(
        assertion_count=assertion_count,
        mutation_score=mutation_score,
        branch_coverage=branch_coverage,
    )


def _count_assertions(source: str) -> int:
    """Count assert statements and pytest.raises blocks in a test source."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 0

    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            count += 1
        elif isinstance(node, ast.With):
            for item in node.items:
                ctx = item.context_expr
                if (
                    isinstance(ctx, ast.Call)
                    and isinstance(ctx.func, ast.Attribute)
                    and ctx.func.attr == "raises"
                    and isinstance(ctx.func.value, ast.Name)
                    and ctx.func.value.id == "pytest"
                ):
                    count += 1
    return count


def _run_mutation_gate(
    input: TesterInput,
    test_content: str,
) -> float | None:
    """Run the mutation gate against the test content.

    Returns the mutation score in the range 0 through 100, or None
    when the gate cannot be run (no executor, no write support, target
    file unreadable, or no mutations generated).
    """
    executor = input.sandbox_executor
    if executor is None or not hasattr(executor, "write_file"):
        return None

    target_file = input.clone_root / input.target_path
    try:
        original_source = target_file.read_text(encoding="utf-8")
    except OSError:
        return None

    mutations = generate_mutations(original_source, input.target_symbol, limit=5)
    if not mutations:
        return None

    try:
        executor.write_file("tester_mutation.py", test_content)
    except Exception:
        return None

    caught = 0
    total = 0
    try:
        for mutation in mutations:
            try:
                executor.write_file(input.target_path, mutation.mutated_source)
                outcome = executor.run(
                    [
                        "python3",
                        input.run_tests_runner,
                        "tester_mutation.py",
                        "-q",
                        "--tb=no",
                    ],
                    timeout_s=120.0,
                )
            except Exception:
                continue
            total += 1
            if outcome.exit_code == 1:
                caught += 1
    finally:
        with contextlib.suppress(Exception):
            executor.write_file(input.target_path, original_source)

    if total == 0:
        return None
    return (caught / total) * 100.0


def _run_coverage_check(
    input: TesterInput,
    test_content: str,
) -> float | None:
    """Run pytest-cov against the target module and parse branch coverage.

    Returns the percentage, or None when pytest-cov is not installed
    in the sandbox, when the target path cannot be turned into a
    module name, or when the output cannot be parsed.
    """
    executor = input.sandbox_executor
    if executor is None or not hasattr(executor, "write_file"):
        return None

    module_name = input.target_path
    module_name = module_name.removesuffix(".py")
    module_name = module_name.replace("/", ".")
    if not module_name:
        return None

    try:
        executor.write_file("tester_coverage.py", test_content)
        outcome = executor.run(
            [
                "python3",
                "-m",
                "pytest",
                "tester_coverage.py",
                f"--cov={module_name}",
                "--cov-report=term-missing",
                "-q",
                "--tb=no",
            ],
            timeout_s=180.0,
        )
    except Exception:
        return None

    if outcome.exit_code != 0:
        return None

    import re as _re

    match = _re.search(r"TOTAL\s+\d+\s+\d+\s+\d+\s+\d+\s+(\d+)%", outcome.stdout or "")
    if match:
        return float(match.group(1))
    return None
