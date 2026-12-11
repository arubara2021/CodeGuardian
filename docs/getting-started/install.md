# Installation Guide

This document provides the definitive, step-by-step instructions for installing CodeGuardian from source. CodeGuardian is a hybrid application. It consists of a Python engine that orchestrates the pipeline and a native Rust kernel that handles structural parsing, sandbox execution, and cryptographic hashing.

Because of this dual-language architecture, the installation process is more involved than a standard Python package. You are not just installing a library. You are building the native extension that links Python to the Rust safety engine, installing the Rust CLI binary, and configuring the system-level sandbox dependencies that isolate untrusted code.

This guide is designed to be exhaustive. It assumes you are starting from a fresh terminal session and walks through every prerequisite, command, and verification step required to achieve a fully functional CodeGuardian installation.

## 1. System Requirements

Before attempting the installation, ensure your machine meets the following baseline requirements.

### 1.1 Operating System
CodeGuardian is designed for Unix-like environments.
- **Linux:** Ubuntu 22.04 or 24.04 (WSL2 on Windows is fully supported and tested).
- **macOS:** Apple Silicon or Intel (macOS 13 or newer).
- **Windows:** Native Windows is not supported. You must use Windows Subsystem for Linux (WSL2).

### 1.2 Hardware
- **Memory:** 8 GB of RAM minimum. 16 GB is recommended if you are running local models.
- **Storage:** 5 GB of free disk space for the Rust compilation artifacts and the Python virtual environment.

### 1.3 Core Toolchains
You must have the following tools installed and available on your `PATH`:
- **Python:** Version 3.12 or higher.
- **Rust:** The `stable` toolchain. (The exact version is pinned in the repository's `rust-toolchain.toml` file).
- **Git:** For cloning the repository.
- **`just`:** A command runner used to orchestrate the build process.

## 2. Installing System Prerequisites

CodeGuardian executes untrusted code inside a sandbox. On Linux, this sandbox is powered by Bubblewrap (`bwrap`). Furthermore, the sandbox uses the system Python interpreter (`/usr/bin/python3`) rather than your virtual environment. Therefore, you must install the testing and type-checking tools at the system level.

Open your terminal and run the following command.

### For Ubuntu / Debian (including WSL2):
```bash
sudo apt-get update
sudo apt-get install -y \
    build-essential \
    pkg-config \
    libssl-dev \
    python3.12 \
    python3.12-venv \
    python3-pip \
    python3-pytest \
    mypy \
    bubblewrap \
    git
```

### For macOS (using Homebrew):
```bash
brew install python@3.12 openssl pkg-config bubblewrap just git
```
*(Note: On macOS, the sandbox backend uses `seatbelt`. However, installing `bubblewrap` is still recommended for compatibility testing).*

**Why these dependencies matter:**
- `build-essential` and `pkg-config`: Required to compile the Rust crates and link the Python extension.
- `python3-pytest` and `mypy`: These are installed system-wide because the sandbox (`/usr/bin/python3`) does not have access to your virtual environment. If you only install `pytest` inside your venv, the sandbox will fail to run the characterization tests with a `ModuleNotFoundError`.
- `bubblewrap`: The Linux kernel namespace manager that isolates the sandbox execution.

## 3. Setting Up the Repository

Clone the CodeGuardian repository to your local machine and navigate into the project root.

```bash
git clone https://github.com/arubara2021/CodeGuardian.git
cd CodeGuardian
```

### 3.1 Installing `just`
The `justfile` in the repository defines the exact build recipes. It abstracts the complex `cargo` and `maturin` commands into simple, reproducible tasks.

If you do not have `just` installed, you can install it via Cargo or your system package manager.

```bash
# Via Cargo (recommended if you already have Rust)
cargo install just

# Or via apt on Ubuntu
sudo apt-get install just
```

Verify the installation by running `just --version` in the project root.

## 4. Setting Up the Python Environment

CodeGuardian strictly isolates its Python dependencies inside a virtual environment. This prevents conflicts with your system Python packages, which are heavily relied upon by the operating system.

Create and activate a virtual environment inside the project root.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
```

**Important:** Every subsequent command in this guide must be run with this virtual environment activated. You should see `(.venv)` prepended to your terminal prompt.

### 4.1 Installing the Python Package
We use the `justfile` to install the project in editable mode (`-e`). This means any changes you make to the Python source files will take effect immediately without requiring a reinstall.

```bash
just install
```

Under the hood, this command runs:
1. `python -m pip install --upgrade pip` (Ensures you have the latest package manager).
2. `python -m pip install -e "python/[dev]"` (Installs CodeGuardian and all development dependencies, such as `pytest`, `ruff`, and `mypy`).
3. `python -m pip install "maturin>=1.7,<2" ruff mypy pre-commit pytest-cov hypothesis types-PyYAML` (Installs the native build tool `maturin` and other development tools).
4. `pre-commit install` (Sets up Git hooks to enforce code formatting on commit).

## 5. Compiling the Rust Kernel

This is the most critical step of the installation. CodeGuardian relies on a native Rust extension (`codeguardian._native`) to build the Code Property Graph, execute the blast radius engine, and manage the sandbox.

If this step fails, the Python engine will still import, but every deterministic slot (recon, blast, sandbox_verify) will raise a `SYS_NOT_IMPLEMENTED` error when it attempts to call the Rust kernel.

### 5.1 The Build Strategy

We use a custom build orchestrator located at `scripts/cgbuild/native.py`. It is executed via:

```bash
just build
```

This script performs a specific, fail-safe procedure.

1. **It uses `maturin build --release`**: This compiles the Rust workspace and packages the resulting `.so` file into a Python wheel.
2. **It extracts the extension**: It unzips the wheel and extracts the `codeguardian_native.so` file.
3. **It atomically places the file**: It moves the `.so` file to `python/codeguardian/_native.so`.
4. **It verifies the symbol table**: It attempts to load the new `.so` file in a subprocess and verifies that it exports every symbol the Python bridge expects.
5. **It rolls back on failure**: If the new `.so` file is corrupt or missing symbols, it restores the previous `.so` file from memory, ensuring your environment is not left in a broken state.

**Do not use `maturin develop`.**
The `maturin develop` command installs the wheel and replaces your editable Python install. This means future changes to the Python source code will be ignored until you run `pip install -e .` again. The `scripts/cgbuild/native.py` script exists specifically to avoid this trap.

### 5.2 What to expect during the build

The first build will take several minutes. Cargo will download and compile dozens of crates, including the Tree-sitter grammars for eight languages and the `pyo3` bindings.

If the build succeeds, you will see:
```text
ok via maturin: artifact placed at /path/to/CodeGuardian/python/codeguardian/_native.so
```

If the build fails, the error output will clearly indicate if the failure was in `maturin`, `cargo`, or the final symbol verification.

## 6. Installing the Rust CLI

CodeGuardian includes a native Rust CLI (`cg`). This binary acts as the frontend that connects to the Python daemon over WebSocket.

Install the CLI using Cargo:

```bash
just install-cli
```

This command runs `cargo install --path rust/crates/codeguardian-cli --force --locked`. It compiles the CLI in release mode and places the resulting binary in `~/.cargo/bin/cg`.

Verify that the CLI is available on your PATH:
```bash
cg --version
```

## 7. Configuration

CodeGuardian uses a single configuration file located at `~/.codeguardian/config.toml`.

You can generate a minimal configuration by copying the example file:

```bash
mkdir -p ~/.codeguardian
cp examples/configs/minimal.toml ~/.codeguardian/config.toml
```

### 7.1 Environment Variables

CodeGuardian does not hardcode API keys into the configuration file. It reads them from environment variables.

You must set at least one of the following depending on the provider you plan to use:
- `GROQ_API_KEY`
- `ANTHROPIC_API_KEY`
- `OPENAI_API_KEY`
- `DEEPSEEK_API_KEY`

If you are using a local model (like Ollama), you do not need an API key. You only need to set the `base_url` in your `config.toml` under the `[providers.local]` section.

### 7.2 Model Timeouts

If you are running CodeGuardian against a local model or a slow CPU, you must increase the model timeout. The default is 60 seconds, which is insufficient for CPU inference.

```bash
export CODEGUARDIAN_MODEL_TIMEOUT_S=600
```

## 8. Verification

To verify that every component is installed correctly, run the diagnostic tool.

```bash
cg config doctor
```

The `doctor` command checks the Python runtime, the SQLite database connection, every configured provider, the bubblewrap binary, and the sandbox backend.

A successful output will look like this:

```json
{
  "checks": [
    {
      "component": "python-runtime",
      "detail": "Python 3.12",
      "status": "pass"
    },
    {
      "component": "sqlite-db",
      "detail": "/home/user/.codeguardian/codeguardian.db",
      "status": "pass"
    },
    {
      "component": "provider:groq",
      "detail": "credential accepted; 11 model(s) reachable",
      "status": "pass"
    },
    {
      "component": "sandbox-backend",
      "detail": "bubblewrap",
      "status": "pass"
    },
    {
      "component": "bubblewrap-binary",
      "detail": "/usr/bin/bwrap",
      "status": "pass"
    }
  ],
  "ok": true
}
```

If the `provider:local` component is present and shows a warning about not being checked, that is expected if you do not have a local server running.

If the `bubblewrap-binary` component fails, it means `bwrap` is not installed or not on your PATH. Revisit step 2.

If the `sandbox-backend` component fails, it means the system cannot select a valid backend for your platform. Check the `sandbox_backend` setting in your `config.toml`.

## 9. Troubleshooting

### The `_native.so` file is missing
If the Python engine raises `SYS_NOT_IMPLEMENTED`, the Rust extension was not built or placed correctly. Run `just build` again. If it fails, check the error output from `maturin`. A common cause is a missing `libssl-dev` package on Linux.

### The sandbox fails with "ModuleNotFoundError: No module named 'pytest'"
The sandbox uses `/usr/bin/python3`, not your virtual environment. You must install `pytest` system-wide. Run `sudo apt-get install python3-pytest`.

### The pipeline fails with "model not found"
The model registry queries the provider's live API to discover available models. If the model you specified in your configuration is not returned by the provider, it will raise an error. Check the provider's documentation or run `cg config doctor` to see which models are reachable.

### The daemon fails to start
The daemon writes a lockfile to `~/.codeguardian/daemon.json`. If a previous daemon crashed and the lockfile still exists with a dead PID, the new daemon will refuse to start. You can safely delete the lockfile with `rm ~/.codeguardian/daemon.json`.
