# CodeGuardian

**An autonomous code-refactoring agent that refuses to certify its own work when its evidence disagrees with its models.**

Every refactor runs through an eleven-slot pipeline: a Rust kernel that builds the Code Property Graph, a deterministic blast-radius engine, a model-backed planner, a characterization test that must pass before any code changes, a bubblewrap sandbox that runs the candidate in isolation, and three independent verifiers drawn from a model family the writer did not use. Every decision lands in a SHA-256 hash-chained audit log that both the Python writer and the Rust verifier can recompute.

The pipeline ends in one of three states: success, an honest refusal, or a paused interrupt that asks the operator a clarifying question. Refusal is a first-class outcome at every model-backed stage. Deterministic evidence always overrides model judgment.

![The eleven-slot pipeline](./assets/hero-pipeline.svg)

---

## Start here

| | | |
|---|---|---|
| **[Getting started](./getting-started/quickstart.md)**<br>Run an end-to-end refactor in five minutes. | **[How the pipeline works](./concepts/the-pipeline.md)**<br>The eleven slots, the gates between them, and what each one produces. | **[The audit](./the-audit/README.md)**<br>Six defects the test suite missed — and the artifact that proved each one. | **[Architecture](./architecture/overview.md)**<br>The Rust kernel, the Python engine, and the provider-agnostic model layer. |

---

## What it does

Given a target function and a directive such as `add type hints`, an eleven-slot pipeline runs end to end:

- **Reconnaissance** — a deterministic Rust pass builds a Code Property Graph across eight languages and produces a hierarchical index of every file and symbol.
- **Blast radius** — a deterministic engine ranks callers, extracts contract assertions, detects coverage gaps, and produces a weighted score with a `proceed` / `review` / `block` recommendation.
- **Planning** — an analyst model produces a structured refactor specification with a validated context pack. The analyst may ask for clarification or refuse.
- **Characterization** — a tester model writes tests that capture the target's current behavior. Those tests must pass on the unmodified code before any refactor proceeds. A test that fails on the original refuses.
- **Synthesis** — a writer model produces one or more candidate refactors. Each candidate is spliced into the target file and re-run against the characterization test before ranking.
- **Sandbox verification** — the spliced candidate runs inside bubblewrap. pytest first, then a mypy static-type pass, then a unified diff. A failure at any step downgrades the verdict.
- **Independent verification** — three verifiers, drawn from a model family the writer did not use, review the diff for correctness, security, and contract preservation. Cross-family exclusion is enforced by the router from runtime state, not by configuration.
- **Output** — the skill curator distills the run into a reusable pattern (or refuses when the pattern is not clean); the project test suite runs against the unmodified clone to confirm the baseline was healthy.

Every stage is gated. A stage that produces unusable output refuses to continue rather than passing garbage downstream. The correctness verifier's deterministic pre-scan runs before the model sees the diff, and a mismatch between the pre-scan and the model's verdict downgrades `pass` to `uncertain`.

---

## Why it is different

| | A general coding agent | CodeGuardian |
|---|---|---|
| **Order of operations** | May refactor first and test later | Must pass the characterization test on unmodified code first |
| **Evidence** | Produces new code | Produces a test that proves behavior is preserved |
| **Type safety** | Runtime-only | Deterministic mypy gate inside the sandbox; a type-incorrect candidate cannot be certified |
| **Verification** | Same model reviews its own output | Three verifiers on a different model family, enforced by the router from runtime state |
| **Failure handling** | Retries until it "works" | Refuses honestly at every model-backed stage |
| **Reproducibility** | Run history lives in log files | Every decision lands in a hash-chained audit log, verifiable offline |

The central guarantee: **deterministic evidence beats model judgment**. The pipeline has been observed firing on real data — a pre-scan that contradicted a model's `pass` verdict, and the verdict was downgraded to `uncertain` in the audit record.

![The pre-scan veto in action](./assets/pre-scan-veto.svg)

---

## At a glance

| Metric | Value |
|---|---|
| **Test suite** | 2,081 passing across unit, contract, integration, and end-to-end |
| **Pipeline slots** | 11 — recon, blast, analyst, tester, writer, sandbox_verify, three verifiers, skill_curator, project_test_suite |
| **Verifier independence** | 3 verifiers, on a model family excluded from the writer's family at runtime |
| **Languages supported** | Python, TypeScript, JavaScript, Java, Go, Rust, C, C++ |
| **Sandbox backends** | bubblewrap (Linux, default), Seatbelt (macOS), Docker (fallback), Firecracker (planned) |
| **Audit chain** | SHA-256 hash-chained; the Python writer and the Rust verifier produce identical hashes |
| **Model providers** | OpenAI, Anthropic, DeepSeek, Groq, and any OpenAI-compatible endpoint |
| **License** | Apache-2.0 |

---

## Documentation

| Section | Covers |
|---|---|
| **[Concepts](./concepts/)** | Why CodeGuardian exists, how the pipeline works, the design invariants, the audit chain |
| **[Architecture](./architecture/)** | The three layers, the Rust kernel, the Python engine, the model layer, the sandbox |
| **[The audit](./the-audit/)** | The six defects found after the test suite went green — and what each one taught |
| **[Decisions](./decisions/)** | Five architectural decisions recorded as ADRs |
| **[Getting started](./getting-started/)** | Install, quickstart, and the anatomy of a first run |
| **[Contributing](./contributing/)** | Development setup and contribution guide |

---

## Status

CodeGuardian is at **v1.4.0** and under active development. The eleven-slot pipeline runs end to end against local repositories, produces type-checked candidate diffs, and seals a verifiable audit chain on every run.

Known limitations are documented in the [audit lessons](./the-audit/lessons.md) — the honest list includes cross-file resolution gaps for import aliasing and dynamic dispatch, the absence of an LSP semantic layer, and a write-back UI that is deferred. The pipeline's guarantees apply to the scope it claims, no further.

---

**License:** Apache-2.0 · **Repository:** [github.com/arubara2021/CodeGuardian](https://github.com/arubara2021/CodeGuardian)
