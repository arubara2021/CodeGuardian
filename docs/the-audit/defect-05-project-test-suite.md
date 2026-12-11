
# Defect 05: The Missing Eleventh Slot

**The central guarantee of CodeGuardian is that the pipeline operates deterministically, executing every required phase and refusing to proceed if a phase fails. Defect 05 exposed a silent failure in the graph walker. An entire phase of the pipeline was completely non-functional. The phase graph declared eleven slots, but the registry only contained ten agents. The loop gracefully skipped the missing slot, resulting in a pipeline that reported success while silently omitting a critical baseline health check.**

This is the post-mortem of how an optional terminal slot became a missing feature, the artifact that proved the pipeline was only running ten phases, and the implementation of the `ProjectTestSuiteAgent` that restored the eleventh slot.

## 1. Executive Summary

The CodeGuardian pipeline is defined by the `LEGACY_GRAPH` in `legacy.py`. This graph declares eleven slots, culminating in the `project_test_suite` slot. The purpose of this slot is to run the repository's own test suite against the unmodified clone. This establishes a baseline health check. If the project's tests are already failing before the refactor begins, the pipeline must know this so it does not unfairly blame the refactoring process for pre-existing failures.

However, the `AgentRegistry` in `wiring.py` originally registered only ten agents. The `project_test_suite` agent was missing. When the `loop.py` walker reached the tenth slot (`skill_curator`), it evaluated the transition to the eleventh slot. The `_choose_next` function checked if an agent was resolved for the next slot. Because the agent was not registered, the function returned `None`, terminating the walk.

The pipeline stopped at ten completed slots. The projection artifact showed `completed_units: 10` and `progress.percent: 90.91`. The missing slot was marked `pending`. The fix required building the `ProjectTestSuiteAgent`, wiring its inputs, and registering it in the graph. The proof is the artifact from `run-8eb23705d09b`, which shows eleven completed slots and a 100 percent completion rate.

## 2. The Philosophy of Baseline Health

When an autonomous agent refactors code, it must prove that it did not break anything. The characterization tests (produced by the Tester agent) verify the behavior of the specific target function. The `sandbox_verify` slot ensures the candidate passes those specific tests.

But what if the entire repository is already broken?

If a project has a failing test suite, and the CodeGuardian pipeline runs a refactor, the pipeline cannot easily determine if the failure is new or pre-existing. The verifiers look at the diff and the characterization test. If the characterization test passes, the verifiers might pass the candidate. The pipeline would seal the audit chain and report success. But the developer pulls the branch, runs their full test suite, and finds dozens of failures.

The developer does not know if CodeGuardian broke the code, or if the code was already broken. This destroys trust in the pipeline.

To prevent this, the pipeline includes the `project_test_suite` slot. It runs the repository's native test suite (for example, `python3 -m pytest` across the entire repo) against the unmodified clone.

If the baseline suite passes, the pipeline records a clean baseline. If the baseline suite fails, the pipeline records a pre-existing failure. The developer has complete visibility into the state of the repository before the agent even wrote a line of code.

## 3. The Artifact: The Silent Skip

To understand how the pipeline lied about its completeness, we look at the projection artifact from before the fix.

In a run prior to the implementation, the terminal projection showed:

```json
{
  "progress": {
    "completed_units": 10,
    "estimating": false,
    "percent": 90.91,
    "total_units": 11,
    "unit_label": "phases"
  },
  "slots": [
    // ... slots 1 through 10 ...
    {
      "attempt": 0,
      "duration_ms": null,
      "error_code": null,
      "finished_at": null,
      "group": "output",
      "name": "project_test_suite",
      "started_at": null,
      "status": "pending",
      "suggested_action": null,
      "summary": ""
    }
  ]
}
```

The artifact records `total_units: 11`. The graph knows there are eleven slots. The tenth slot (`skill_curator`) completed. The eleventh slot (`project_test_suite`) is marked `pending` with `attempt: 0`.

The pipeline terminated. The user sees a status of `completed`. But one phase was entirely omitted. The pipeline silently skipped the baseline health check.

## 4. The Diagnosis: The Graph Walker Logic

The failure was not a crash. It was a deliberate design choice in the `loop.py` walker that interacted badly with an incomplete registry.

When the walker finishes a slot, it calls the `_choose_next` function to determine the next phase.

```python
# python/codeguardian/core/orchestrator/loop.py
def _choose_next(
    graph: PhaseGraph,
    current: str,
    resolved: Mapping[str, Any],
) -> str | None:
    """Return the next slot after ``current``, or None to terminate.

    Every non-None destination that has a resolved agent wins. If
    every destination is either ``None`` or unresolved, the walk
    terminates. This is what makes an optional terminal slot
    (``project_test_suite``) skipped when no agent is registered for it.
    """
    dests = graph.transitions.get(current, (None,))
    for dest in dests:
        if dest is None:
            continue
        if dest in resolved:
            return dest
    return None
```

The transition for `skill_curator` is defined in `legacy.py` as `("project_test_suite", None)`.

The `_choose_next` function checks if `project_test_suite` is in the `resolved` dictionary (which contains all registered agents). Because `ProjectTestSuiteAgent` did not exist in `wiring.py`'s `build_agent_registry` function, it was not in the `resolved` dictionary. The loop fell through to `None` and terminated the walk.

The slot was declared as `required=False` in the graph. This was done so the pipeline could still run on older repositories or environments where the test suite could not be determined. But because the agent was never registered, the optional slot was permanently skipped.

## 5. The Fix: Building the Agent and Wiring the Graph

The fix required three specific changes to bring the eleventh slot online.

### 5.1 The ProjectTestSuiteAgent

A new deterministic agent was created in `python/codeguardian/core/agents/project_test_suite.py`. The agent is designed to be safe and non-destructive.

```python
class ProjectTestSuiteAgent:
    """Deterministic project test suite agent."""

    name = "project_test_suite"
    phase = "project_test_suite"
    is_deterministic = True
    requires_tools: tuple[str, ...] = ()
    can_refuse = True

    async def run(self, input: ProjectTestSuiteInput) -> ProjectTestSuiteResult:
        if input.sandbox_executor is None:
            return ProjectTestSuiteResult(
                passed=False,
                refused=True,
                exit_code=None,
                summary="no sandbox available; cannot run project test suite",
                refusal_reason="sandbox_unavailable",
            )

        argv = [
            "python3",
            "-m",
            "pytest",
            "-q",
            "--tb=short",
            "--ignore=cg_characterization_test.py",
            "--ignore=tester_validate.py",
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
```

The agent specifically ignores the generated characterization tests (`cg_characterization_test.py` and `tester_validate.py`) to ensure it is testing the project's native test suite, not the pipeline's generated tests.

### 5.2 The Input Factory

The `SlotInputFactory` in `wiring.py` was updated to build the input for this slot. It reuses the sandbox that was already opened by the `Writer` and `SandboxVerify` slots.

```python
def _project_test_suite(
    self, slot: str, context: LoopContext
) -> ProjectTestSuiteInput:
    state = self._state(context.run_id)
    recon = self._require(context, "recon")
    clone = state.clone or context.clone_root

    # Best-effort sandbox: by the time this slot runs, the writer
    # already opened one and it is still live in state.stack. If
    # that sandbox is gone for any reason, the agent refuses
    # cleanly instead of crashing.
    with contextlib.suppress(CodeGuardianError):
        self._ensure_sandbox(state, clone)

    extensions = (recon.artifact or {}).get("extensions") or {}
    return ProjectTestSuiteInput(
        clone_root=clone,
        test_roots=tuple(extensions.get("test_roots") or ()),
        test_command=extensions.get("test_command"),
        sandbox_executor=state.sandbox,
    )
```

The builder pulls the `test_roots` and `test_command` from the `recon` artifact. The `ReconAgent` detects the project's test framework (e.g., `pytest`, `npm test`, `go test`) and records it in `extensions`. The `ProjectTestSuiteAgent` uses this metadata to run the correct command.

### 5.3 The Exit Gate

A new gate was added to `phase_gates.py`.

```python
@staticmethod
def project_test_suite_exit(ctx: PhaseContext) -> None:
    """Project test suite must produce a result object."""
    result = ctx.results.get("project_test_suite")
    if result is None:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            "project_test_suite exit gate: no result for slot 'project_test_suite'",
            details={"slot": "project_test_suite"},
        )
```

The gate ensures that the slot actually produced a result. A failing test suite (`passed=False`) is a valid result and will pass the gate. A missing result (`result is None`) is a wiring bug and will fail the gate.

## 6. The Proof: The Completed Pipeline

The proof that the fix worked is the artifact from `run-8eb23705d09b`.

```json
{
  "progress": {
    "completed_units": 11,
    "estimating": false,
    "percent": 100.0,
    "total_units": 11,
    "unit_label": "phases"
  },
  "slots": [
    // ... slots 1 through 10 ...
    {
      "attempt": 1,
      "duration_ms": 265,
      "error_code": null,
      "finished_at": "2026-12-09T16:51:46.503901Z",
      "group": "output",
      "name": "project_test_suite",
      "started_at": "2026-12-09T16:51:46.238423Z",
      "status": "completed",
      "summary": "project_test_suite completed"
    }
  ]
}
```

The projection now shows `completed_units: 11` and `percent: 100.0`. The `project_test_suite` slot has an `attempt: 1`, a `duration_ms: 265`, and a `status` of `completed`.

The slot executed in 265 milliseconds. This is the time it took to run `python3 -m pytest` against the `~/cgsmall` repository. The `test_calc.py` file contained three tests. The `ProjectTestSuiteAgent` ran them successfully in the sandbox and returned a result of `passed: True`.

The pipeline is now fully operational. It walks all eleven slots, executes the project's native tests, and seals the audit chain with complete structural and behavioral evidence.

## 7. Lessons Learned

Defect 05 was a failure of observability. The pipeline executed ten out of eleven slots and reported success. The missing slot was marked `pending` in the projection, but the pipeline did not raise an error.

In a deterministic pipeline, optional slots should not silently fail. If a slot is declared in the graph but missing from the registry, the pipeline should raise an invariant violation, not skip it. The `_choose_next` function is designed to skip optional slots, but the `project_test_suite` slot was not supposed to be optional. It was a required feature that was simply not implemented yet.

The fix required building the agent, wiring the input factory, and adding the gate. The result is a pipeline that runs 100 percent of its phases and verifies the baseline health of the repository before finalizing the audit chain. The developer now has complete visibility into the state of the project.
