# Development Guide

This document is the definitive guide for developers working on the core CodeGuardian engine. It explains how the system is structured, how the build pipeline operates, how the test hierarchy is organized, and how to debug failures when a run goes wrong.

CodeGuardian is a hybrid system. It is not a standard Python application. It consists of a Python orchestration engine that communicates with a native Rust kernel. This architecture provides memory safety, deterministic execution, and high performance, but it introduces significant complexity during development. This guide exists to navigate that complexity.

## 1. The Three Layers

CodeGuardian is split into three distinct layers. Understanding the boundary between these layers is the first prerequisite for contributing to the codebase.

### 1.1 The Rust Kernel
The Rust kernel is responsible for all structural analysis, sandbox execution, and cryptographic hashing. It operates entirely on data. It does not know anything about language models, prompts, or the orchestration graph.

The kernel is compiled into a dynamic shared object (`.so` on Linux, `.dylib` on macOS) and loaded by the Python engine. The Rust code guarantees memory safety when parsing untrusted repository files. It also guarantees deterministic output: the same repository parsed twice will produce byte-identical Code Property Graph (CPG) structures.

### 1.2 The Python Engine
The Python engine is the orchestrator. It implements the phase graph walker, the agent registry, the prompt rendering, the model routing, and the checkpointing system. It manages the state machine and handles all interactions with external systems.

Python was chosen because the AI ecosystem is Python-first. Iteration speed on prompts, model routing, and schema validation matters more than raw execution speed. The Python codebase is highly asynchronous, relying heavily on `asyncio` to manage concurrent model calls and WebSocket connections.

### 1.3 The Bridges
The layers communicate via two distinct bridges, each chosen based on the trust level and performance requirements of the specific operation.

**The PyO3 Bridge (In-Process):**
Used for parsing, graph queries, and blast radius calculations. These operations are trusted and latency-sensitive. The Python engine calls the Rust extension directly in-process. The primary interface is the `PyCPG` class, which holds the deserialized graph in Rust memory while Python holds a reference.

**The JSON-RPC Bridge (Out-of-Process):**
Used for sandbox execution and audit log writing. These operations involve untrusted code and require absolute isolation. The Python engine spawns a separate Rust daemon (`codeguardian-rpcd`) and communicates with it over Standard Input and Output (stdio) using line-delimited JSON-RPC 2.0.

## 2. The Build System (`cgbuild`)

Building the native extension is the most fragile part of the development loop. To make it robust, CodeGuardian uses a custom build orchestrator located at `scripts/cgbuild/native.py`.

### 2.1 Why `maturin develop` is Banned
The standard way to build a PyO3 extension is to run `maturin develop`. This command compiles the Rust code, builds a wheel, and installs it into the virtual environment.

However, `maturin develop` replaces the editable install (`pip install -e .`). Once it runs, any subsequent changes to the Python source code are ignored until you manually reinstall the package. This silently breaks the development loop.

### 2.2 The Atomic Place and Verify Pattern
The `cgbuild` script performs a strict, fail-safe procedure:

1. **Build**: It runs `maturin build --release` to compile the workspace.
2. **Extract**: It unzips the resulting wheel and extracts the extension file (for example, `codeguardian_native.so`).
3. **Stage**: It writes the extracted file to a temporary staging path next to the target.
4. **Verify**: It spawns a subprocess, imports the staged extension, and verifies that it exports every symbol the Python bridge expects (such as `build_graph`, `compute_blast`, and `load_grammar`).
5. **Atomic Replace**: If the verification passes, it moves the staged file into `python/codeguardian/_native.so` using `os.replace`.
6. **Rollback**: If the verification fails, it deletes the staged file and leaves the previous working extension untouched.

This pattern ensures that a bad build never leaves your environment in a broken state. You can run `just build` repeatedly, and if the Rust code fails to compile, your existing Python tests will continue to run against the previous valid binary.

### 2.3 The Cargo Fallback
If `maturin` is missing or fails to produce a valid wheel, the script falls back to running `cargo build --workspace --release` directly. It then copies the `libcodeguardian_native.so` from the target directory and performs the same place-and-verify procedure.

## 3. The Development Environment

### 3.1 Initial Setup
The `justfile` contains the installation recipe.
```bash
just install
```
This installs the package in editable mode, installs the dev dependencies (`ruff`, `mypy`, `pytest`), and installs the pre-commit hooks.

### 3.2 Pre-Commit Hooks
CodeGuardian uses `pre-commit` to enforce formatting and basic hygiene before every commit. The hooks are defined in `.pre-commit-config.yaml`.

The hooks include:
- `trailing-whitespace` and `end-of-file-fixer`: Modifies files in place and exits non-zero so you can review the fix.
- `check-yaml`, `check-toml`, `check-json`: Validates syntax.
- `ruff`: Lints and formats Python code.
- `mypy`: Runs strict type checking on the `python/codeguardian` directory.
- `cargo fmt` and `cargo clippy`: Enforce Rust formatting and lint rules.

Some hooks are declared in the `manual` stage. This is because they depend on tools that are installed later in the build order. For example, `mypy` was in the manual stage until the first typed modules were written. `cargo fmt` was manual until the first Rust crate had real content. If a hook is in the manual stage, it will not run on commit, but you can run it manually with `pre-commit run <hook-id> --all-files`.

## 4. The Test Hierarchy

The test suite is organized into four distinct categories. Each serves a different purpose.

### 4.1 Unit Tests (`tests/unit/`)
These tests evaluate a single module or class in isolation. They mock the network, the filesystem, and the language models. They are designed to run in milliseconds. This is where the majority of the logic testing occurs.

### 4.2 Contract Tests (`tests/contracts/`)
These tests ensure that interface implementations satisfy their Protocol. For example, `test_model_contract.py` ensures that every class implementing the `ModelProvider` protocol handles errors correctly and returns the expected shape. If you add a new provider (like a Gemini adapter), you must ensure it passes the contract tests.

### 4.3 Integration Tests (`tests/integration/`)
These tests verify that two or more components work together. For example, `test_pyo3_bridge.py` verifies that the Python orchestrator can correctly pass data into the Rust extension and receive the output back.

### 4.4 End-to-End Tests (`tests/e2e/`)
These tests run the entire pipeline from start to finish. They use a real SQLite database, a real orchestrator, and the real agent registry.

To keep the E2E tests deterministic and zero-cost, they substitute two components:
1. **The Model Router**: They inject a `FakeProvider` that returns pre-baked responses based on the prompt content. No network calls are made.
2. **The Sandbox Opener**: They inject a `fake_sandbox_scope` that simulates sandbox execution without requiring `bwrap` or the `rpcd` daemon.

The E2E tests prove that the state machine walks from `recon` to `output`, the audit chain seals correctly, and the database persists the run state.

## 5. Phase-Boundary Discipline

The project is built according to the rules in `BUILD_ORDER.md`. These rules dictate how code is tested.

### 5.1 The Three-Phase Test Loop
Do not test after every file. Do not test after every block. Test at the phase boundary.

When a phase is complete, you must run the three-test loop:
1. **Isolation**: Run only the tests for the new phase.
2. **Chain**: Run every test file from every phase written so far.
3. **Regression**: Run the full suite plus the cross-phase integration sweep.

### 5.2 The Cross-Phase Sweep
The integration sweep is executed via `scripts/integration_phase.py`. It contains 17 distinct sections, one for each phase of the build.

If you modify a public API in Phase 5, and that API is used in Phase 10, the Phase 10 section of the integration sweep will fail. This catches drift between phases that unit tests cannot see.

## 6. The Check System (`cgcheck`)

CodeGuardian uses a custom check system to verify the environment and the build integrity. The code lives in `scripts/cgcheck/`.

The system is organized around a registry.

```python
# scripts/cgcheck/registry.py
_SECTIONS: dict[str, Callable[[], bool]] = {}

def register(name: str) -> Callable:
    def decorator(func: Callable[[], bool]) -> Callable:
        _SECTIONS[name] = func
        return func
    return decorator
```

To add a new check (for example, a new environment verification for Phase 16), you add a new function to `sections.py` and decorate it with `@register("new-check-name")`. You do not need to edit the runner. This makes adding checks zero-friction.

## 7. Debugging the Pipeline

When a run fails, the error message in the terminal is often not enough to diagnose the problem. You must inspect the artifacts.

### 7.1 The Artifact Directory
Every run writes its artifacts to `~/.codeguardian/artifacts/repos/<repo_hash>/runs/<run_id>/slots/`.

The most important files for debugging are:
- `blast.json`: The blast radius report. Check the `recommendation` and the `direct_callers`.
- `tester.json`: The characterization test. Check `is_valid` and `attempts`.
- `writer.json`: The generated candidates. Check the `verification` block to see if they passed the in-memory tests.
- `sandbox_verify.json`: The deterministic gate. Check `test_result` and `summary`. If `mypy` failed, the string will start with `FAIL: mypy:`.

### 7.2 The Audit Chain
If a run completes but you are unsure if it executed correctly, verify the hash chain.

```bash
cg audit <run_id>
```
If the chain is broken, the verifier will tell you exactly which line was tampered with or truncated.

### 7.3 The Native Extension
If the pipeline raises `SYS_NOT_IMPLEMENTED`, the native extension is missing or corrupt.

You can manually verify the extension by running:
```bash
python -c "from codeguardian import _native; print(_native.kernel_version())"
```
If this fails, run `just build` and check the output for symbol verification failures.

## 8. Running the Sandbox Locally

The sandbox is executed via `bubblewrap` (`bwrap`). You can manually invoke it to test if a specific command works inside the sandbox environment.

```bash
bwrap \
  --ro-bind / / \
  --tmpfs /tmp \
  --bind ~/cg-demo ~/cg-demo \
  --proc /proc \
  --dev /dev \
  --unshare-all \
  --clearenv \
  --setenv PATH /usr/local/bin:/usr/bin:/bin \
  python3 -m pytest ~/cg-demo/test_calc.py
```

**Critical Note**: The sandbox uses `/usr/bin/python3`, not your virtual environment. If you run this command and it fails with `No module named pytest`, you must install `pytest` at the system level:
```bash
sudo apt-get install python3-pytest
```

## 9. CI Pipeline

The CI pipeline is defined in `.github/workflows/ci.yml`. Every Pull Request must pass the CI gate before it can be merged.

The CI runs on a clean Ubuntu VM. It performs the following steps:
1. Checks out the repository.
2. Installs the Rust toolchain (using the pinned version in `rust-toolchain.toml`).
3. Installs the system dependencies (`bubblewrap`, `python3-pytest`, `mypy`).
4. Builds the native extension (`just build`).
5. Runs the linters (`just lint`).
6. Runs the unit and contract tests (`just test`).
7. Runs the E2E tests (`just test-e2e`).
8. Runs the cross-phase integration sweep (`just integration`).
9. Validates all JSON schemas against the meta-schema (`just validate-schemas`).

If any step fails, the PR is blocked. You must fix the failure and push a new commit.

## 10. Cross-Platform Notes

### 10.1 WSL2 on Windows
WSL2 is the primary development environment for Windows users.
- **Line Endings**: You must configure Git to use LF line endings. The `.gitattributes` file handles this, but you must also set `git config --global core.autocrlf false`.
- **Cargo Target Directory**: Compiling the Rust workspace inside the WSL filesystem (rather than the Windows mount) is significantly faster. The `justfile` sets `CARGO_TARGET_DIR` to `$HOME/.cache/codeguardian-target` to ensure this.

### 10.2 macOS
On macOS, the sandbox backend uses `seatbelt`. You must install the `bubblewrap` package via Homebrew only if you are running tests that explicitly require it. The `backend_selector.py` will automatically prefer `seatbelt` on macOS.

### 10.3 Docker
If you are running the pipeline inside a Docker container (for example, in a CI environment), you must use the `docker` sandbox backend. The `bubblewrap` backend requires kernel namespaces that are not available inside a standard Docker container.
