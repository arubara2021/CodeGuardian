# The Pipeline

A deep dive into the eleven-slot architecture that turns an untrusted language model into a deterministic, verifiable code-refactoring engine.

![The eleven-slot pipeline](../assets/hero-pipeline.svg)

---

## 1. The Philosophy of the Pipeline

Large language models are stochastic. Given the same prompt twice, they will produce two different outputs. Code, by contrast, is deterministic. A function either satisfies its contract or it does not. An integer either supports the `<` operator or it does not.

CodeGuardian exists to bridge this gap. It does not trust the model to be correct. It does not trust the model to know when it is wrong. Instead, it wraps the model in a strict, eleven-slot pipeline where **deterministic evidence overrides model judgment**.

Every slot in this pipeline has a single responsibility and a strict contract. A slot either produces a valid artifact or it refuses to continue. Refusal is a first-class outcome. A pipeline that runs, realizes its evidence contradicts its model, and halts is infinitely more valuable than a pipeline that hallucinates success.

To achieve this, the pipeline is split into three distinct types of execution:
1. **Deterministic (Rust-backed):** Parsing, graph construction, blast radius, sandbox execution, static type checking, and cryptographic hashing.
2. **Model-backed (LLM):** Planning, synthesis, and semantic verification.
3. **The Gates:** Deterministic checks that sit between every slot, inspecting the output of the previous stage before allowing the pipeline to advance.

---

## 2. The Engine Room: The Graph Walker and the Gates

The pipeline is not a hardcoded sequence of function calls. It is a directed graph defined in `legacy.py` and executed by a deterministic walker in `loop.py`.

### The `PhaseGraph`
The `LEGACY_GRAPH` defines eleven `PhaseSlot` objects. Each slot declares its capability tags, its input/output schemas, and the gate that must be satisfied before and after it runs. Because the orchestrator interprets a graph rather than a hardcoded list, adding a new slot (like the `project_test_suite` slot added in v1.4.0) requires no changes to the engine itself—only a new node in the graph.

### The Pre-Flight and Post-Flight Gates
Every slot is bounded by a `GatePair`.
- The **Entry Gate** runs before the agent executes. For example, the `verifier_entry` gate will refuse to run a verifier if the `sandbox_verify` slot has not yet produced a valid diff.
- The **Exit Gate** runs after the agent returns. It checks the shape of the result. If an agent returns an empty result, an unparseable result, or a malformed refusal, the exit gate fails the slot and halts the pipeline.

This prevents garbage from propagating. A model that hallucinates a malformed JSON response in the Analyst slot cannot crash the Verifier slot; the Analyst exit gate will catch the schema violation and convert it into a structured refusal.

---

## 3. Discovery (Slots 1–2): The Deterministic Foundation

The first two slots do not use models. They use the native Rust kernel to build a mathematical representation of the repository.

### Slot 1: `recon`
The `ReconAgent` reads the repository and builds a Code Property Graph (CPG) across eight languages (Python, TypeScript, JavaScript, Java, Go, Rust, C, C++). It produces a hierarchical index of every file and symbol. It does not guess; it parses.

### Slot 2: `blast`
The `BlastAgent` consumes the CPG. Given a target function, it computes the blast radius:
- **Direct callers:** Functions that call the target.
- **Transitive callers:** Functions that call the callers.
- **Contract violations:** Callers that assume a specific behavior (e.g., "this returns a non-None dict").
- **Coverage gaps:** Callers that have no test coverage.
- **Blast score:** A weighted integer from 0 to 100.
- **Recommendation:** `proceed`, `review`, or `block`.

This slot is critical. It tells the pipeline how dangerous the requested refactor is. If the `BlastAgent` returns `block`, the writer prompt is updated to demand extreme caution. The recommendation band also dictates how many verifier retries the orchestrator allows later in the pipeline.

---

## 4. Planning (Slot 3): The Analyst

The `analyst` slot is the first model-backed stage. Its job is to turn a vague natural language directive (e.g., *"add type hints"*) into a structured `RefactorSpec` and a validated `ContextPack`.

### Progressive Disclosure
The Analyst does not dump the whole repository into the prompt. It uses a strict, four-step escalation to gather only what it needs:
1. It always calls `list-symbols` on the target file.
2. If declarations exist, it calls `code-skeleton` to get the signatures.
3. If the directive contains keywords like `"type"`, `"hint"`, or `"annotat"`, it calls `function-body` to read the actual code.
4. If the blast radius contains contract violations, it calls `call-graph-slice` to see the callers.

### The Change Taxonomy
The Analyst classifies the directive into one of thirteen `RefactorChange` kinds (e.g., `rename_symbol`, `extract_function`, `add_guard`). Each kind carries a default risk level and reversibility rating. If the directive is too vague (e.g., *"fix it"*), the Analyst short-circuits *before* calling the model and asks the human operator for clarification.

### Deterministic Spec Building
The model is asked to produce the `ContextPack` (a JSON list of files needed). However, the `RefactorSpec`—the actual list of required changes—is built deterministically via AST parsing. The Analyst reads the function body, checks which parameters lack type annotations, infers the return type from the `return` statements, and builds the spec. The model is never trusted to produce the structural plan.

---

## 5. Synthesis (Slots 4–5): Tester and Writer

This is where the code is actually generated, but it is tightly constrained by the evidence gathered so far.

### Slot 4: `tester`
Before any code is changed, the `TesterAgent` must write a characterization test that captures the target's current behavior. The rule is absolute: **the test must pass on the unmodified code**.

The tester calls `function-body`, passing the original code into the prompt so the model can see the branches it needs to test. The test file is then run in the sandbox. If it fails (e.g., the model wrote an assertion that the original code doesn't actually satisfy), the tester rejects the test, feeds the failure back to the model, and retries. Only a passing characterization test is allowed to move forward.

### Slot 5: `writer`
The `WriterAgent` is the only slot forced to the "frontier" model tier. It reads the `RefactorSpec`, the `ContextPack`, and the characterization test. It generates up to three candidates, using different strategy hints.

The writer does not just emit code; it verifies it. For each candidate, the writer:
1. Spliced the candidate into the original file in memory.
2. Parses it with `ast.parse` to ensure it is syntactically valid.
3. Checks signature drift (ensuring no parameters were renamed or removed).
4. Runs the candidate in the sandbox against the characterization test.

If the candidate fails any of these checks, it is discarded. The surviving candidates are ranked by compliance score, diff size, and test success. The highest-ranked candidate is passed to the next slot.

---

## 6. Deterministic Verification (Slot 6): Sandbox Verify

The `sandbox_verify` slot is the most mechanically strict part of the pipeline. It is entirely deterministic.

It takes the winning candidate from the writer, splices it into the file, and runs two distinct checks inside a bubblewrap sandbox:

1. **The Characterization Test (`pytest`):** It runs the tester's generated test against the spliced file. If it fails, the slot returns `FAIL: ...`.
2. **The Static Type Gate (`mypy`):** It runs `mypy` against the original file to establish a baseline. Then it runs `mypy` against the spliced candidate. If the candidate introduces *new* type errors, the slot fails.

This second check is the v1.4.0 fix. An LLM can easily generate code that passes runtime tests but is structurally unsound (e.g., annotating a comparison parameter as `object`, which causes a `TypeError` under static analysis). By folding `mypy` into `sandbox_verify`, a type-incorrect candidate is caught deterministically before it ever reaches the verifiers.

The slot produces a unified diff and a `test_result` string (e.g., `PASS` or `FAIL: mypy: Unsupported operand types...`).

---

## 7. Independent Verification (Slots 7–9): The Three Verifiers

CodeGuardian does not ask the model that wrote the code if the code is good. It asks three completely independent verifiers, drawn from a different model family than the writer.

The router enforces this. If the writer was `openai/gpt-oss-120b`, the verifiers are automatically routed to `qwen/qwen3.8-27b`. The verifiers see only the diff and specific evidence slices. They do not see the original code, the writer's reasoning, or the other verifiers' outputs.

### Slot 7: `verifier_correctness`
This verifier asks: *"Is behavior preserved?"* It receives the diff and the `test_result` string from `sandbox_verify`.

But before it calls the model, it runs a **deterministic pre-scan**. If the `test_result` starts with `FAIL`, the pre-scan flags a conflict. Even if the model reads the diff and confidently says `pass`, the pipeline's veto logic will intercept it: the verdict is downgraded to `uncertain`. This is the pre-scan veto in action.

### Slot 8: `verifier_security`
This verifier asks: *"Is the new code less safe than the old code?"* It runs a four-layer defense:
1. **Regex Pre-scan:** Looks for `eval`, `exec`, `os.system`, SQL f-strings.
2. **Taint Pre-scan:** Heuristic data-flow analysis for five CWEs (SQLi, Command Injection, Path Traversal, Deserialization, XSS).
3. **External Scanners:** Runs `semgrep` and `bandit` inside the sandbox against the file.
4. **The Model:** Given all the pre-scan evidence, the model makes a final judgment.

If a `critical` or `high` finding is detected by the deterministic scanners, it overrides the model's verdict. It also generates a runnable `pytest` Proof-of-Concept (PoC) file demonstrating the vulnerability.

### Slot 9: `verifier_contract`
This verifier asks: *"Are caller assumptions preserved?"* It receives the `ContractAssertion` list generated by the `blast` slot. It checks if the diff preserves each assertion (e.g., *"returns dict, never None"*). If an assertion is broken, it flags a `critical` failure. It does not infer new assertions; it strictly checks the ones it was given.

---

## 8. Output (Slots 10–11): Curator and Baseline

The final two slots handle the aftermath of the run.

### Slot 10: `skill_curator`
If the run succeeded, the `SkillCuratorAgent` distills the diff, the directive, and the verifier verdicts into a reusable markdown skill. This allows CodeGuardian to learn from its own successes. If the run failed, it can record a negative pattern (what *not* to do). It has a budget of 16,384 tokens to ensure reasoning models can finish their thought process without truncating.

### Slot 11: `project_test_suite`
The `project_test_suite` slot runs the project's *own* test suite against the unmodified clone. This is the baseline health check. If a repository's tests were already failing before CodeGuardian touched it, the audit log records that fact, preventing the refactor from being unfairly blamed.

---

## 9. The Pre-Scan Veto: Deterministic Evidence Beats Model Judgment

The central guarantee of CodeGuardian is that if the model's judgment contradicts the deterministic evidence, the evidence wins.

This is best illustrated by `run-3451b2d2734f`.

The pipeline passed a candidate through `sandbox_verify`. The deterministic test failed because pytest was missing from the system interpreter. The `test_result` string was `FAIL: /usr/bin/python3: No module named pytest`.

The diff was passed to the `verifier_correctness` model. The model looked at the diff, saw that the logic was sound, and confidently returned `pass` with a confidence score of `0.95`.

However, before the model was called, the pre-scan read the `test_result`. It saw the `FAIL` prefix. When the model returned `pass`, the pipeline's `apply_veto` function intercepted it. The final verdict was forcibly downgraded to `uncertain`, with the reason:
`"deterministic pre-scan contradicted the model's pass verdict; downgraded to uncertain"`

![The pre-scan veto in action](../assets/pre-scan-veto.svg)

The model was wrong. The evidence was right. The pipeline caught it.

---

## 10. Why the Pipeline Works

A naive AI agent wraps an LLM in a loop and hopes for the best. CodeGuardian wraps an LLM in a gauntlet.

1. It **parses** the code mathematically before the model sees it.
2. It **calculates** the blast radius to understand the risk.
3. It **forces** the model to prove behavior preservation with a test.
4. It **rejects** candidates that fail type checking or syntax parsing.
5. It **isolates** the execution in a sandbox.
6. It **cross-examines** the result with three independent, differently-aligned verifiers.
7. It **overrides** the model whenever deterministic evidence disagrees.
8. It **seals** the entire sequence in a tamper-evident audit chain.

The result is not just a refactored function. It is a cryptographic proof that the function was generated, tested, verified, and judged according to strict, deterministic rules. The pipeline does not trust the model; it forces the model to earn its output.
