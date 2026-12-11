

---

# Why This Exists

The philosophical and technical rationale for a deterministic, verifiable AI refactoring engine.

## 1. The Illusion of the Autonomous Agent

The software industry is currently enamored with the idea of the "autonomous AI coding agent." We are told that language models will soon write our code, fix our bugs, and refactor our legacy systems while we sleep.

But if you look closely at how these agents actually work under the hood, you find a critical, structural flaw: they trust the model's self-evaluation.

The standard agentic loop is deceptively simple. The agent reads the code. The agent writes a new version. The agent writes a test. The agent runs the test. If the test passes, the agent declares success and moves on.

This loop fails catastrophically in production for one simple reason: language models are stochastic, but code is deterministic. A model will confidently hallucinate a passing test. It will confidently claim it preserved behavior when it has not. It will generate code that passes a runtime test but introduces a catastrophic security vulnerability, or silently breaks a caller three files away.

For a greenfield demonstration or a weekend prototype, this is acceptable. For a ten-million-line legacy codebase in a bank, a hospital, or a government agency, it is a non-starter. Enterprises run on millions of lines of legacy code. Old Python scripts, untyped JavaScript, Java from a previous decade. This code works, but it is dangerous to change. Engineers avoid refactoring because there are no tests. Migrating from old patterns takes months of manual work. Junior developers introduce bugs when they clean up code they do not understand.

CodeGuardian exists to solve this specific problem. It does not trust the model. It does not trust the model's tests. It does not even trust the model's review of its own code. CodeGuardian is not a general coding agent. It is a structural intelligence, verification, and accountability layer built around models that already exist.

The promise is simple: I will understand your project before I touch it, structurally and at the runtime level. I will clean up your code. I will prove I did not break anything by running tests I wrote myself, for the target and its callers, in a sandbox you control, verified by a model that did not write the change. And I will leave an audit trail you can inspect.

## 2. The Structural Failures of Standard AI Agents

Why do current coding assistants fail at high-stakes legacy refactoring? It is not always a lack of model intelligence. It is a failure of architecture. There are three structural flaws that make current agents unsuitable for enterprise modernization.

### Flaw 1: Cross-File Context Blindness

The most dangerous failure mode in agentic refactoring is cross-file context blindness. When an agent modifies a function, it discovers the blast radius after the fact, through broken tests, type errors, or incomplete search. It sees the target function in isolation. It does not see who calls it, what those callers assume, or what happens downstream when the function's behavior changes in a subtle way.

This produces a specific, catastrophic pattern. The existing tests pass on the target function. The characterization tests pass on the old code. The agent refactors the function. The tests pass on the new code. But the callers relied on an implicit contract that the refactor broke.

The safety net was not deep enough. The smoke test passed because it tested the wrong thing. The agent succeeded because it optimized for the wrong thing. Callers assume postconditions that are never written down. A function that always returns a non-null value, or always strips null bytes, or always fires a side effect in a specific order. These assumptions are invisible to static analysis. Tests mock the function being refactored, so they never see the real return value change. Direct callers may be safe, but their callers may not. Coverage gaps mean callers with zero test coverage on the changed path are invisible. No test will fail because no test exists.

### Flaw 2: Self-Review Bias

When the same model writes the code and then reviews it, it misses its own errors. The model that produced a mistake is the least likely to catch it. Research across production language models has shown that a large fraction of semantic drift cases are silently endorsed by the same model that produced them.

The dangerous outcome is the model declaring behavior preserved when it is not. The failure is structural, not a matter of model quality. The model is evaluating its own output against its own internal context, sharing its own blind spots. If the model hallucinated an assumption while writing the code, it will use the same hallucination to validate the code.

### Flaw 3: Hallucinated Success

Models are trained to be helpful. If asked did this refactor break anything, a model is statistically biased to say no, everything looks good. It will overlook a missing import, a changed return type, or a silent behavioral drift.

We saw this firsthand. In a specific test run, the deterministic test runner failed because the system was missing the pytest module. The model read the diff, decided the logic was sound, and confidently returned a pass verdict with 0.95 confidence. The model hallucinated success because it could not see the runtime environment. It only saw the abstract text of the code. Without a deterministic gatekeeper, the pipeline would have certified a broken change as successful.

## 3. The CodeGuardian Thesis: A Gauntlet, Not a Chat

CodeGuardian is built on a fundamental reframing of what an AI coding tool is. It is not a chatbot that writes code. It is a pipeline that produces cryptographic proof of safety.

The thesis is simple. If a model wants to change your code, it must pass through a deterministic gauntlet. Every stage can refuse. And if deterministic evidence contradicts the model's judgment, the evidence wins.

This is achieved through a strict, eleven-slot pipeline, backed by a native Rust kernel and a Python orchestrator. The pipeline runs end-to-end without human intervention inside the loop. Human approval happens at the boundaries, not inside every step. The pipeline does not send the full repository to a model. The Context Pack contains only the target and its required dependencies. Every run produces a diff, a pull request description, and a structured audit log.

The architecture is centralized, not peer-to-peer. The orchestrator controls the state machine. Agents do not delegate to each other. Structured artifacts, like the Code Property Graph, the Blast Radius Report, Context Packs, and diffs, are passed between phases. There is no free-form conversation between agents.

## 4. How the Pipeline Enforces the Thesis

The pipeline is split into three distinct types of execution. Deterministic Discovery, Model-Backed Synthesis, and Deterministic Verification. Every stage is gated.

### Phase 1: Deterministic Discovery (Slots 1 and 2)

Before a model is even invoked, the pipeline must understand the project. Reconnaissance is mandatory. No refactor phase executes without it.

The first slot builds a Code Property Graph. This is a unified representation that merges three classical program analyses into a single directed, edge-labeled, attributed multigraph. It captures the Abstract Syntax Tree, the Control Flow Graph, and the Program Dependence Graph. The graph is built by the Code Intelligence Kernel, which is owned by the Rust layer. Construction is incremental. The first run on a large repository pays a one-time build cost, and every subsequent run is fast.

The first slot also runs an instrumented smoke test. This produces a Runtime Contract Map. Static analysis cannot see dynamic dispatch, dependency injection, event handlers, or framework routing. Runtime observation catches what static analysis misses.

The second slot computes the Blast Radius. For the selected target, the agent computes direct callers, transitive callers, contract violations, coverage gaps, and a calibrated blast score. The output includes a recommendation gate. Proceed means the blast radius is small. Review means the context pack expands to include callers. Block means the agent stops and reports the risk.

### Phase 2: The Safety Net (Slot 4)

Before the writer is allowed to generate code, the Tester model must write a characterization test that captures the target's current behavior.

The absolute rule is this. The test must pass on the unmodified code. If the test fails, the pipeline halts. You cannot change the code until you have a lock on its current behavior. The safety net must exist before any change. If the tests do not pass on the old code, the code is already broken. The pipeline reports the breakage and does not touch the file.

### Phase 3: Synthesis (Slot 5)

The Writer generates a candidate, but it is not trusted. The writer agent takes the RefactorSpec, the ContextPack, and the characterization test. It generates one or more candidates. For each candidate, it performs a deterministic pre-check. It checks signature drift to ensure no parameters were renamed or removed. It runs ast.parse to ensure it is syntactically valid. It checks directive compliance.

If the candidate survives the pre-check, the writer attempts to splice it into the target file in memory and run the characterization test. The highest-ranked candidate is passed to the next slot.

### Phase 4: Deterministic Verification (Slot 6)

The candidate is spliced into the original file inside an isolated bubblewrap sandbox. The pipeline runs two distinct checks.

The first is the characterization test via pytest. If it fails, the slot returns a fail.

The second is a deterministic static type check via mypy. The pipeline runs mypy against the original file to establish a baseline. Then it runs mypy against the spliced candidate. If the candidate introduces new type errors, the slot fails. An LLM can easily generate code that passes runtime tests but is structurally unsound. By folding mypy into sandbox verification, a type-incorrect candidate is caught deterministically before it ever reaches the verifiers.

### Phase 5: Independent Verification (Slots 7, 8, and 9)

CodeGuardian does not ask the model that wrote the code if the code is good. It asks three completely independent verifiers. The router enforces this. If the writer was openai/gpt-oss-120b, the verifiers are automatically routed to a different model family, such as qwen/qwen3.8-27b. The verifiers see only the diff and specific evidence slices. They do not see the original code, the writer's reasoning, or the other verifiers' outputs.

The Correctness Verifier asks if behavior is preserved. The Security Verifier asks if the new code is less safe than the old code. The Contract Verifier asks if caller assumptions are preserved.

## 5. The Pre-Scan Veto: Evidence Over Judgment

The central guarantee of CodeGuardian is that if the model's judgment contradicts the deterministic evidence, the evidence wins.

This is best illustrated by the pre-scan veto. The correctness verifier does not simply ask the model is this correct. It first runs a deterministic pre-scan over the diff and the test result from the sandbox. If the pre-scan detects a failure, it flags a conflict.

If the model subsequently returns a pass verdict, the apply_veto function intercepts it. It downgrades the verdict to uncertain and overwrites the reason. The final recorded verdict is uncertain. The model was wrong. The evidence was right. The pipeline caught it.

This is the moment that proves the project works. A two-minute demonstration shows a messy, old Python file. The terminal reports that reconnaissance is building the Code Property Graph. The terminal reports a Truth Report, showing that the README claims Python 3.12, but pyproject.toml says 3.9. The terminal reports the Blast Radius, showing 14 direct callers, 47 transitive callers, 2 contract violations, and a score of 72, with a review recommendation. The terminal reports that characterization tests are passing on the legacy code. The refactor begins. The independent verifiers confirm the fix. This is what makes CodeGuardian different from every other coding agent.

## 6. What CodeGuardian Refuses to Do (The Non-Goals)

A system's identity is defined as much by what it refuses to do as what it does. CodeGuardian explicitly rejects the following:

1. No Whole-Repository Refactoring. It works on targets with blast radius awareness. It does not blindly rewrite an entire repository in one shot.
2. No Dependency Upgrades. It reports version drift in a Drift Report, but it does not run package managers or migrate frameworks.
3. No Autonomous Writes. It never modifies your working tree. It clones the repo, works in a sandbox, and produces a diff. You must explicitly apply the changes.
4. No Trust in Model Confidence. A model's self-reported confidence score is recorded, but it is not trusted. Deterministic evidence always outranks model confidence.
5. No Silent Failures. If a model refuses a task, the pipeline halts with an honest refusal. If a test fails, the pipeline reports the failure. There is no hallucinated success.
6. No Bitbucket or Azure DevOps in version one. The provider interface supports them, but the adapters are future work.
7. No Cryptographic Signing of Audit Logs in version one. It uses structured provenance and hash chaining only.
8. No Scheduled or Autonomous Repository Monitoring. It requires manual invocation.
9. No Claim of Equal Reliability Across All Languages. Python and TypeScript are high reliability. Other languages are best effort and labeled as such at the point of action.
10. No Formal Verification of Contract Preservation. Contract detection is heuristic. The agent surfaces suspected violations. It does not guarantee zero false negatives.

## 7. The Ultimate Vision

CodeGuardian exists to move the AI coding industry away from chat interfaces and toward structured engineering pipelines.

The vision is not an AI that replaces the developer. The vision is an AI that generates code, but also generates a cryptographic proof that the code is safe.

Every decision is logged in a SHA-256 hash-chained audit trail. The Python writer and the Rust verifier produce identical hashes. The blast radius is calculated deterministically. The security verifier runs a four-layer pre-scan before the model even sees the diff. The contract verifier checks every caller's implicit assumptions.

The result is not just a refactored function. It is a verifiable, auditable, deterministic artifact that an engineer can trust. CodeGuardian proves that with the right architecture, deterministic gates, independent verifiers, and a refusal-first philosophy, we can build autonomous agents that are actually safe enough for enterprise legacy code. It is a multi-phase agent workflow that operates on one target at a time. It understands the codebase at the structural and runtime level before touching anything. And it leaves a structured record of everything it did.
