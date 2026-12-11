# The Audit: How a Green Test Suite Hid Six Defects

> **Snapshot date:** 2026-12-08 · **Tests:** 2,060 passing · **Pipeline:** 10/11 slots complete · **Status:** Declared "Phase 16 Complete"
>
> **Audit date:** 2026-12-09 · **Tests:** 2,081 passing · **Pipeline:** 11/11 slots complete · **Status:** Six defects fixed

On December 8, 2026, the CodeGuardian build was declared complete. The test suite was green. The CLI gate passed 13 out of 13 checks. The cross-phase integration sweep ran 17 out of 17 successfully. A full pipeline run against a local repository walked ten of eleven slots, returned `passed: true`, and sealed a verifiable audit chain.

The system worked.

The next day, an audit was run. Not against the test suite — against the **artifacts** the pipeline actually produced. It found six defects. None of them caused a test failure. All of them affected the pipeline's ability to do its job honestly.

This document is the record of those six defects, the artifacts that proved them, and the fixes that closed them.

---

## 1. What a Green Test Suite Actually Proves

A passing test suite proves that the code does what the tests expect. It does not prove that the code does what the *system* needs.

In CodeGuardian, this gap was literal. The `SandboxVerifyAgent` had a test asserting that it correctly spliced a candidate and ran pytest. That test passed. What the test did **not** assert was that the agent also ran a static type check. It didn't. A candidate with invalid type annotations was certified as clean.

The test suite was green because the test suite was asking the wrong questions.

> **The audit rule:** Trust the artifact, not the test. An artifact is what the pipeline actually produced. A test is what a developer thought to ask.

---

## 2. The Audit Method

The audit followed a strict four-step loop. Every defect in this document followed it.

1. **Search** — Read the code, form a hypothesis about where the guarantee might be weaker than claimed.
2. **Prove** — Run the pipeline, capture the artifact, verify the hypothesis with real data, not code reading.
3. **Fix** — Make the smallest change that closes the gap.
4. **Verify** — Run the pipeline again, capture the new artifact, prove the gap is closed.

The four-step loop was applied seven times. The first six were the planned defects. The seventh was discovered by accident during the audit itself.

![The fix loop](../assets/fix-loop.svg)

---

## 3. The Defect Summary

| # | Defect | Impact | Proof |
|---|---|---|---|
| **4.1** | No static type check in verification | A type-incorrect candidate is certified `pass`. | `run-76fa3f459f18` |
| **4.2** | Skill curator exhausts token budget | The cheapest model returns empty text; the run fails. | `run-db7b47d4e785` |
| **4.3** | Tester sandbox validation is inert | The "must pass on original code" check silently skips. | `run-fa0107b3ecb0` |
| **4.4** | Cross-file blast scope was a lie | The pipeline under-reports the blast radius. | `run-93ae0d6f5d4d` |
| **4.5** | Terminal slot never runs | The project's own tests are never executed. | `run-8eb23705d09b` |
| **4.6** | Writer defaults to `object` | The output is syntactically valid but useless. | `run-8eb23705d09b` |
| **T13** | Writer uses a nonexistent test runner | Candidate verification always returns `tests_pass=False`. | `run-1c01dc869de9` |

---

## 4. Defect 4.1 — The Missing Static Type Check

**The claim:** The `sandbox_verify` slot verifies the candidate before it is shown to the verifiers. If the candidate is broken, the slot catches it.

**The artifact:** In `run-76fa3f459f18`, the pipeline evaluated a candidate with the signature `def clamp(value: object, low: object, high: object) -> object:`.
The characterization test passed (it only checked runtime behavior).
The `sandbox_verify` slot returned `test_result: "PASS"`.
The correctness verifier returned `verdict: "pass"`.

**The diagnosis:** `object` is a valid Python type. The pytest characterization test asserted that `clamp(0, 1, 10) == 1`. Because integers are objects, the test passed. But the function body does `if value < low:`. Mypy rejects this: `Unsupported left operand type for < ("object")`. The `SandboxVerifyAgent` only ran `pytest`. It never ran a type checker.

**The fix:** A deterministic `mypy` step was added to `sandbox_verify`, running against both the original file and the spliced candidate. If mypy fails, the slot returns `test_result: "FAIL: mypy: ..."`.

**The proof:** In the fixed pipeline, the exact same `object` candidate triggers mypy. The slot returns `test_result: "FAIL: mypy: calc.py:3: error: Unsupported left operand type for < ("object")"`.

The correctness verifier's deterministic pre-scan reads this `FAIL` prefix, and the veto fires.

---

## 5. Defect 4.2 — The Token Budget

**The claim:** The skill curator extracts a reusable pattern from the completed run.

**The artifact:** In `run-db7b47d4e785`, the skill curator returned `is_refusal: True` with `refusal_reason: "invalid JSON: Expecting value: line 1 column 1 (char 0)"`. Cost: `$0.00`. Latency: `422 ms`.

**The diagnosis:** The skill curator was routed to a reasoning model with a default `max_tokens` of 4096. The model spent its entire budget on internal reasoning (thinking) and emitted zero visible text. The empty string `""` was passed to `json.loads()`, which raised an error at character 0. The refusal message was technically true but entirely misleading.

**The fix:** The `ModelOptions` were updated to `max_tokens=16384`. A new refusal path was added: `MODEL_CONTEXT_EXCEEDED` is now caught and converted to a proper refusal, and empty responses are labeled honestly as `"empty model response"`.

**The proof:** In `run-db7b47d4e785` (post-fix), the slot took `3052 ms`, cost `$0.0007`, and produced `has_proposal: True`. The model had enough headroom to finish reasoning and emit the JSON.

---

## 6. Defect 4.3 — The Inert Sandbox

**The claim:** The tester writes a characterization test, runs it in the sandbox against the *unmodified* code, and only passes the test to the writer if it succeeds.

**The artifact:** In the early runs, the tester returned `is_valid: True, attempts: 1`. But the writer's verification showed `tests_pass: False`.

**The diagnosis:** The `TesterInput` was missing the `sandbox_executor` field. In `tester.py`, `_run_tests_in_sandbox` had a fallback: if `sandbox_executor is None`, it returned `(True, None)` — treating a missing sandbox as a passing test. The tester never actually ran the characterization test; it just assumed it passed.

**The fix:** The sandbox is now opened in `wiring.py` before the tester runs and passed into `TesterInput`. The `runner_argv` field was added to explicitly call `python3 -m pytest`.

**The proof:** In `run-fa0107b3ecb0`, the tester took `11445 ms` (sandbox creation + pytest run). The artifact shows `attempts: 2`. The first test generated by the model failed in the sandbox, so the tester rejected it, forced a retry, and accepted the second test. The inert check became real.

---

## 7. Defect 4.4 — The Cross-File Blast Lie

**The claim:** The blast radius engine computes which callers depend on the target function.

**The artifact:** The `blast_scope` field in every language plugin was hardcoded to `"same-file"`. In the `problem.md` document, this was listed as a known limitation. When running `cg blast calc.py:clamp`, the artifact returned `direct_callers: []`. `blast_score: 0`. `recommendation: proceed`.

**The diagnosis:** This was not a kernel limitation. It was a test fixture failure. The test file `test_calc.py` (which contained three calls to `clamp`) had never been `git add`-ed. The `LocalProvider` uses `git clone` to build the sandbox. Because `test_calc.py` was untracked, it was excluded from the clone. The CPG never saw it. The blast engine correctly reported zero callers.

**The fix:** The `blast_scope` was flipped to `"cross-file"` (which is what the schema defined it as). A regression test was added to prove cross-file resolution.

**The proof:** In `run-93ae0d6f5d4d`, the `test_calc.py` file was committed. The blast artifact showed `direct_callers: 3` (the three test functions). The `blast_score` rose from `0` to `18`. The recommendation shifted from `proceed` to `review`.

---

## 8. Defect 4.5 — The Missing Slot

**The claim:** The pipeline has eleven slots. The tenth slot is `skill_curator`. The eleventh slot is `project_test_suite`.

**The artifact:** The `project_test_suite` slot status was always `pending`. The run finished with `completed_units: 10`.

**The diagnosis:** The slot was gated behind `--apply`, but the apply path had never been built. More importantly, the `ProjectTestSuiteAgent` class did not exist. The loop's `_choose_next` function correctly skipped the slot because no agent was registered for it.

**The fix:** A deterministic `ProjectTestSuiteAgent` was written. It runs the project's own test suite inside the sandbox, against the unmodified clone. It is wired into `SlotInputFactory` and registered in `build_agent_registry`.

**The proof:** In `run-8eb23705d09b`, the slot ran for `265 ms` and returned `status: "completed"`. The pipeline hit `completed_units: 11`.

---

## 9. Defect 4.6 — The `object` Default

**The claim:** When asked to "add type hints", the writer infers appropriate types from the code and the characterization test.

**The artifact:** The writer produced `def clamp(value: object, low: object, high: object) -> object:`.

**The diagnosis:** The model was being conservative. The characterization test used `clamp(0, 1, 10)`, but the prompt did not explicitly tell the writer to infer types from the test values. The model chose the safest possible type (`object`) that wouldn't cause a runtime error, missing the entire point of adding type hints.

**The fix:** The prompt was bumped to `v1.2.0`. A new section was added explicitly instructing the model: *"If the test calls the function with integer literals (`clamp(0, 1, 10)`), annotate the parameter `int`."* Another section was added: *"Do not use `object` on a parameter the function body compares."*

**The proof:** In `run-8eb23705d09b`, the writer produced `def clamp(value: int, low: int, high: int) -> int:`. Mypy passed it. The verifiers accepted it.

---

## 10. Defect T13 — The Nonexistent Runner

**The claim:** The writer verifies each candidate by running the characterization test against it in the sandbox.

**The artifact:** In `run-1c01dc869de9`, the writer's candidate verification showed `tests_pass: False`, while the `sandbox_verify` slot later ran the exact same file and returned `test_result: PASS`.

**The diagnosis:** The writer's `_verify_candidate` function was calling `["python3", "run_pytest.py", ...]`. But `run_pytest.py` lives in the gitignored `sandtest/` directory and is never cloned. The writer's check was failing instantly because the file didn't exist. The `sandbox_verify` slot had already been fixed to use `["python3", "-m", "pytest", ...]`, but the writer's copy of the logic was missed.

**The fix:** Changed the writer's call from `run_pytest.py` to `-m pytest`.

**The proof:** In subsequent runs, the writer correctly generated candidates, verified them with `-m pytest`, and ranked the passing ones first. The false negative was eliminated.

---

## 11. What the Audit Could Not Prove

An honest audit does not just list what was found. It lists what was not.

- **The `apply` path.** The consent gate and write-back mechanism exist in the interfaces, but the full `--apply` flow has not been exercised end-to-end.
- **The LSP semantic layer.** The kernel parses eight languages, but the Language Server Protocol layer for semantic rename and find-references is not built.
- **Dynamic dispatch.** The cross-file blast resolution is exact for static imports. A call to `getattr(obj, 'foo')()` is not resolved.

---

## 12. What the Audit Taught

The 2060 tests were not wrong. They were just answering the wrong questions. A test can only assert what the developer thought to assert.

The audit added 21 new tests. But more importantly, it added a **discipline**: when a slot produces a verdict, the artifact must be read, not the test.

The pipeline's central guarantee — *deterministic evidence overrides model judgment* — is proven by the veto firing on real data. A pre-scan that saw `FAIL`, a model that saw `pass`, and a router that correctly forced the final verdict to `uncertain`.

That behavior is not a test assertion. It is a recorded artifact.

---

*Continue to [Lessons](./lessons.md) for the takeaways, or read the [Architecture](../architecture/overview.md) to see how the pipeline is built.*
