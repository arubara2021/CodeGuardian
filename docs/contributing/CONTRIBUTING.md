# Contributing to CodeGuardian

CodeGuardian is not a weekend prototype or a demonstration repository. It is a production-grade, autonomous code-refactoring engine that executes untrusted code, manipulates real Git repositories, and produces cryptographic audit logs. Because of the high stakes involved in autonomous code modification, the contribution bar is correspondingly high.

This document serves as the definitive contract for anyone contributing to the CodeGuardian project. It outlines the rules of engagement, the required development environment, the exact gates your code must pass, and the architectural philosophy you must respect.

If you are looking for a casual project where you can drop in a quick fix or an experimental feature, this is not the right project. If you are looking to build a robust, production-ready system with strict safety invariants, you are in the right place.

## 1. The Contribution Contract

Before you write a single line of code, you must understand the contribution contract. These rules are not suggestions. They are enforced during code review.

### 1.1 Output Full Files Only
Never submit a diff, a patch, or a partial file. Every file you modify must be complete and ready to save. Do not use placeholders like `... rest of the code stays the same`. If a file is 500 lines long, you must provide the complete 500 lines. This ensures that the reviewer and the automated tooling can parse the exact final state of the file without context switching.

### 1.2 Do Not Guess
If you are missing information, ask. Do not guess the implementation of a function, the shape of a schema, or the behavior of a third-party API. If the design document does not specify how a specific edge case should be handled, stop and ask for clarification.

### 1.3 Phase Discipline and Escalation
The project is built in sequential phases. Once a phase is declared "green" (meaning it passes all tests and gates), its files are settled. You must not rewrite a settled file unless you have explicit approval.

You must stop and ask before doing any of the following:
- Adding a new runtime dependency.
- Changing an existing public interface or function signature.
- Adding a new schema field.
- Adding a new error code that affects the public contract.
- Modifying a file outside your assigned phase.
- Rewriting a file that has already been accepted.

### 1.4 Strict Code Quality
Inside a file, use your full engineering skill. Use the right data structures, handle the relevant error paths, and make the internal implementation robust. Across files, stay minimal. Do not build speculative helpers, future-phase abstractions, or parameters that no caller uses.

Every error path must be handled with a typed domain error from `codeguardian.core.errors`. Never use bare `except` blocks. Never swallow an error. Every public function and class must have a clear docstring describing its contract.

## 2. Development Environment Setup

Before contributing, you must set up the local development environment. The system is a hybrid application requiring both a Python engine and a native Rust kernel.

### 2.1 Prerequisites
Ensure the following tools are installed on your system:
- Python 3.12 or higher
- Rust `stable` toolchain
- `just` (the command runner)
- System-level `pytest` and `mypy` (required for the sandbox)

On Ubuntu or WSL2, you can install the system dependencies with:
```bash
sudo apt-get update
sudo apt-get install -y build-essential python3.12 python3.12-venv python3-pytest mypy bubblewrap
```

### 2.2 Environment Initialization
Clone the repository and initialize the virtual environment.

```bash
git clone https://github.com/arubara2021/CodeGuardian.git
cd CodeGuardian
python3.12 -m venv .venv
source .venv/bin/activate
```

Run the installation recipe to set up the Python package and the development tools.

```bash
just install
```

This command installs the package in editable mode, installs all dev dependencies (including `ruff`, `mypy`, and `pre-commit`), and configures the pre-commit hooks.

### 2.3 Building the Native Extension
You must compile the Rust kernel. We use a custom build script that manages the compilation and verifies the artifact.

```bash
just build
```

Do not use `maturin develop`. The `just build` recipe invokes a script (`scripts/cgbuild/native.py`) that compiles the extension, extracts the `.so` file, verifies that it exports every required symbol, and atomically places it in the package directory. If the build fails, it rolls back to the previous working artifact.

## 3. The Git Workflow

CodeGuardian follows a strict Git workflow. The `main` branch is protected. All work must be done on a feature or bugfix branch.

### 3.1 Branch Naming
Branches must follow this format:
- `feature/phase-<number>-<short-description>` (e.g., `feature/phase-15-mcp-server`)
- `fix/<issue-number>-<short-description>` (e.g., `fix/42-blast-scope-metadata`)
- `docs/<short-description>` (e.g., `docs/update-readme`)

### 3.2 Commit Messages
Commit messages must follow the Conventional Commits specification. This allows us to automatically generate changelogs and understand the history at a glance.

Format: `<type>(<scope>): <subject>`

Types:
- `feat`: A new feature
- `fix`: A bug fix
- `docs`: Documentation changes
- `style`: Code style changes (formatting, missing semicolons)
- `refactor`: Code changes that neither fix a bug nor add a feature
- `perf`: Performance improvements
- `test`: Adding or fixing tests
- `chore`: Changes to the build process or auxiliary tools

Example:
```text
feat(orchestrator): add checkpointing to the phase graph walker
fix(sandbox): enforce network isolation during execution phase
docs(contributing): add plugin proposal requirements
```

## 4. The Pull Request Gate

Every Pull Request must pass a series of strict gates. The `.github/PULL_REQUEST_TEMPLATE.md` contains the checklist. You are expected to run the commands locally before requesting a review.

### 4.1 The Required Commands

Run the following commands and paste the actual output into your PR description. A checkbox marked "done" without evidence is not acceptable.

1. **`just lint-python`**: Runs `ruff check` and `ruff format --check`.
2. **`just lint-rust`**: Runs `cargo fmt --check` and `cargo clippy -- -D warnings`.
3. **`python scripts/preflight.py`**: Checks syntax, the runtime contract, and daemon wiring.
4. **`just test-python`**: Runs the unit, contract, and integration tests.
5. **`just test-rust`**: Runs the Rust workspace tests.
6. **`just integration`**: Runs the cross-phase public API sweep (17 sections).
7. **`just validate-schemas`**: Validates the JSON schemas against draft 2020-12.
8. **`bash scripts/cli_gate.sh`**: Runs the 13 CLI behavior checks.

Or simply run the full gate:
```bash
just ci
```

### 4.2 The Test Boundary

When submitting a PR, you must record the exact test boundary (the number of passing, skipped, xfailed, and xpassed tests).

```text
before: 2060 passed, 14 skipped, 7 xfailed, 5 xpassed
after:  2081 passed, 14 skipped, 8 xfailed, 5 xpassed
```

A known-gap test that starts passing unexpectedly (an xpassed) is a signal, not a bonus. It means the underlying limitation was fixed and the test should be promoted to a strict pass. You must explain every change in the counts.

### 4.3 Honesty Checks

The project has shipped and fixed specific classes of bugs. Your PR must prove it does not reintroduce them.

- **No assertion that cannot fail.** Do not use `assert X or True`, do not assert that `isinstance(sorted(...), list)`, and do not query for a value the schema's `CHECK` constraint forbids. An assertion that cannot fail is worse than no assertion.
- **No placeholder that exits zero.** An empty script succeeds silently. A new script either does its job or exits non-zero.
- **No fabricated value.** If an artifact is unreadable, report a reason, not a zero. If a cost is unpriced, say unpriced, not pending.
- **No silent substitution.** A test that patches a production name must use `raising=True`, so a typo in the name fails loudly instead of becoming a no-op.

## 5. Adding a Plugin

CodeGuardian uses a plugin architecture. Languages, providers, tools, verifiers, reporters, and sandbox backends are all plugins. If you are proposing a new plugin, you must read the `.github/ISSUE_TEMPLATE/plugin_proposal.md` template carefully.

### 5.1 The Manifest Schema

Every plugin must have a manifest that validates against `schemas/plugin-manifest.json` (version 1.2). The schema is strict (`additionalProperties: false`).

```json
{
  "name": "your-plugin-name",
  "version": "1.0.0",
  "type": "language",
  "interface_version": "1.0",
  "description": "What your plugin does.",
  "permissions": {
    "filesystem": "read_only",
    "network": false
  }
}
```

### 5.2 The `blast_scope` Rule

If you are adding a language plugin, you must declare a `blast_scope`. This field tells the Blast Radius Engine what it can actually resolve.

Every bundled language plugin currently ships with `"same-file"` because the Rust kernel's cross-file call resolution is incomplete. If you declare `"cross-file"`, you must prove that the kernel can resolve imports across file boundaries for your language. If the kernel cannot do this, declaring `"cross-file"` will cause the Blast Radius Engine to silently under-report callers, which lowers the risk score and breaks the safety pipeline.

Read the ADR-005 document on Blast Scope Honesty before proposing a language plugin.

### 5.3 The `kernel_extensible` Rule

If your language is compiled into the kernel (Python, TypeScript, JavaScript, Java, Go, Rust, C, C++), set `kernel_extensible` to `false`.

If you are adding a language that the kernel does not ship (for example, Ruby or PHP), set `kernel_extensible` to `true` and provide the `grammar_path`. You are responsible for shipping platform-specific wheels for the tree-sitter grammar.

## 6. Reporting Bugs

If you find a bug, use the `.github/ISSUE_TEMPLATE/bug_report.md` template.

The most important fields are the **Typed Error Code** and the **Reproduction Steps**. CodeGuardian does not throw generic exceptions. Every failure is a `CodeGuardianError` with a specific `ErrorCode`. If the pipeline fails, the CLI will output something like `[MODEL_RATE_LIMITED] provider rate limited the request`. Paste that exact code.

Additionally, please report if a command exits with status `0` while doing nothing. This is a known bug class in the pipeline. An empty script or a tautological assertion can cause the system to report success without actually performing the work.

## 7. Code Ownership and Review

The `.github/CODEOWNERS` file defines the review requirements. The default owner for the entire repository is the project maintainer. However, specific safety-critical paths require explicit review.

The following directories and files have a dedicated owner line:
- `/python/codeguardian/core/plugins/permissions.py`
- `/python/codeguardian/core/orchestrator/capability_attenuation.py`
- `/rust/crates/codeguardian-sandbox/`
- `/rust/crates/codeguardian-audit/`
- `/rust/crates/codeguardian-policy/`
- `/schemas/`
- `/python/codeguardian/interfaces/`

A change to these files alters what the pipeline is allowed to do, what it records, or how it isolates execution. You cannot merge a change to these files without the maintainer's approval.

## 8. Security Policy

If you discover a security vulnerability, do not open a public issue. Send an email to the maintainer with the details. We will acknowledge the report within 48 hours and work with you to patch the vulnerability before disclosing it publicly.

Security issues in CodeGuardian include:
- Sandbox escapes (executing code outside the bubblewrap namespace).
- Path traversal in the `PyCPG` file reader.
- Hash collisions in the audit chain.
- Prompt injection that causes the pipeline to bypass a deterministic gate.

## 9. Final Thoughts

Contributing to CodeGuardian is a commitment to engineering rigor. The system is designed to be deterministic, auditable, and safe. Every line of code you write must uphold those invariants.

If you are unsure about a design decision, ask. If you find a bug in the core pipeline, report it with the exact typed error code and the artifact that proved it. If you are adding a plugin, ensure the manifest is accurate and the `blast_scope` is honest.

Welcome to the project.
