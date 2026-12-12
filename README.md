# CodeGuardian

![The eleven-slot pipeline](./docs/assets/hero-pipeline.svg)

![tests](https://img.shields.io/badge/tests-2081%20passing-success)
![version](https://img.shields.io/badge/version-1.4.0-blue)
![python](https://img.shields.io/badge/python-3.12%2B-blue)
![rust](https://img.shields.io/badge/rust-native%20kernel-orange)
![pipeline](https://img.shields.io/badge/pipeline-11%20slots-purple)
![audit](https://img.shields.io/badge/audit-6%2F6%20closed-brightgreen)
![license](https://img.shields.io/badge/license-Apache--2.0-lightgrey)

**An autonomous code-refactoring agent that refuses to certify its own work when its evidence disagrees with its models.**

Every refactor runs through an eleven-slot pipeline. A native Rust kernel builds a Code Property Graph and computes the blast radius. A characterization test locks in behavior before any code changes. A bubblewrap sandbox verifies the candidate with pytest and mypy. Three independent verifiers drawn from a different model family review the diff. Every decision lands in a SHA-256 hash-chained audit log that both the Python writer and the Rust verifier can recompute.

The pipeline ends in success, an honest refusal, or a paused interrupt that asks the operator a clarifying question. Refusal is a first-class outcome at every model-backed stage. Deterministic evidence always overrides model judgment.

---

## The central guarantee

When a model's verdict and a deterministic tool disagree, the tool wins.

The correctness verifier runs a pre-scan over the sandbox result before it asks the model anything. If the test result starts with `FAIL`, and the model still returns `pass`, the verdict is downgraded to `uncertain`. The model does not get to overrule mypy. The model does not get to overrule pytest. This guarantee fired on real data during the v1.4.0 audit: a model returned `pass` with 0.95 confidence on a candidate that failed its type check, and the pipeline refused to certify it.

![The pre-scan veto in action](./docs/assets/pre-scan-veto.svg)

---

## Demo

```text
$ cg run --repo ~/cgsmall --target calc.py:clamp "add type hints"

codeguardian v1.4.0
✔ recon calc.py:clamp                 250ms
✔ blast                                 3ms
✔ plan                              11.81s
✔ swarm 6 workers                    100% [1v][2v][3v][4v]
  ✔ patcher writer completed         9.80s
  ✔ verifier sandbox_verify completed 4.88s
  ✔ correctness correctness_verifier completed 561ms
  ✔ security security_verifier completed 523ms
  ✔ contract contract_verifier completed 516ms
  ✔ auditor skill_curator completed  3.20s
✔ output                             3.74s
audit log sealed · run id=run-8266f5d6a8b7
Next: cg state run-8266f5d6a8b7
```

```text
$ cg audit run-8266f5d6a8b7
Audit Chain: SEALED (SHA-256 VERIFIED) | entries=20 | 10ms
  Genesis Hash: 83e53d2e…94a80be5
  Chain Tip:    a7695344…4a2cde8f
```

---

## What makes it different

| Dimension | Typical coding agent | CodeGuardian |
|---|---|---|
| **Order of operations** | May refactor first and test later | Must pass the characterization test on unmodified code first |
| **Type safety** | Runtime only | Deterministic mypy gate inside the sandbox; a type-incorrect candidate cannot be certified |
| **Verification** | Same model reviews its own output | Three verifiers on a different model family, enforced by the router from runtime state |
| **Failure handling** | Retries until it "works" | Refuses honestly at every model-backed stage |
| **Reproducibility** | Run history lives in text logs | Every decision lands in a hash-chained audit log, verifiable offline |
| **Cross-file awareness** | Discovers breakage after the fact | Blast radius engine resolves callers across files before any code is touched |

---

## Install

```bash
git clone https://github.com/arubara2021/CodeGuardian.git
cd CodeGuardian
just install && just build && cg config doctor
```

The full install guide covers system prerequisites, the Rust toolchain, and the sandbox dependencies. See `docs/getting-started/install.md`.

---

## Documentation

- **[Getting started](./docs/getting-started/quickstart.md)** - Run an end-to-end refactor in five minutes.
- **[How the pipeline works](./docs/concepts/the-pipeline.md)** - The eleven slots, the gates between them, and what each one produces.
- **[The audit](./docs/the-audit/README.md)** - Six defects the test suite missed, and the artifact that proved each one.
- **[Architecture](./docs/architecture/overview.md)** - The Rust kernel, the Python engine, and the provider-agnostic model layer.
- **[Decisions](./docs/decisions/)** - Five architectural decision records.
- **[Contributing](./docs/contributing/CONTRIBUTING.md)** - The contribution contract and the pull request gates.

---

## Status

CodeGuardian is at **v1.4.0** and under active development. The eleven-slot pipeline runs end to end against local repositories, produces type-checked candidate diffs, and seals a verifiable audit chain on every run.

The 6 defects found in the post-completion audit are closed. They are documented in `docs/the-audit/` with the before and after artifact that proves each one. The pipeline's central guarantee is exercised end-to-end on real data, not just in the test suite.

Known limitations are documented in `docs/the-audit/lessons.md`. The honest list includes incomplete cross-file resolution for import aliasing and `__init__.py` re-exports, the absence of an LSP semantic layer, and a write-back UI that is deferred. The pipeline's guarantees apply to the scope it claims, no further.

---

**License:** Apache-2.0 · **Repository:** [github.com/arubara2021/CodeGuardian](https://github.com/arubara2021/CodeGuardian)
