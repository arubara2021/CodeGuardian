# CodeGuardian task runner. The canonical Cargo workspace is rust/Cargo.toml.
#
# `just install` is the pure-Python editable dev path. `just build` builds the
# native extension and places the .so into the package WITHOUT replacing the
# editable install: scripts/build_pyo3.py builds a wheel with maturin, extracts
# the extension, verifies it loads and exports the expected symbols, then places
# it. `maturin develop` is deliberately not used — it installs the wheel and
# clobbers the editable install, after which Python edits stop taking effect.
set shell := ["sh", "-eu", "-c"]

default:
    @just --list

install:
    python -m pip install --upgrade pip
    python -m pip install -e "python/[dev]"
    python -m pip install "maturin>=1.7,<2" ruff mypy pre-commit pytest-cov hypothesis types-PyYAML
    pre-commit install

# mkdocs.yml declares the mkdocstrings plugin with a Python handler. Installing
# only mkdocs and mkdocs-material makes `just docs-build` fail on the missing
# plugin — which it did from Phase 0 until this line was corrected.

# Install mkdocs, the material theme, and the mkdocstrings Python handler.
install-docs:
    python -m pip install mkdocs mkdocs-material "mkdocstrings[python]"

install-hooks:
    pre-commit install

uninstall:
    python -m pip uninstall -y codeguardian

lint-python:
    ruff check python/ tests/ scripts/
    ruff format --check python/ tests/ scripts/

typecheck:
    mypy python/codeguardian

lint-rust:
    cargo fmt --manifest-path rust/Cargo.toml --all -- --check
    cargo clippy --manifest-path rust/Cargo.toml --workspace --all-targets -- -D warnings

lint: lint-python lint-rust

format-python:
    ruff check --fix python/ tests/ scripts/
    ruff format python/ tests/ scripts/

format-rust:
    cargo fmt --manifest-path rust/Cargo.toml --all

format: format-python format-rust

test-python:
    pytest tests/unit/ tests/contracts/ tests/integration/ -v

test-property:
    pytest tests/unit/ -v -m property

test-rust:
    cargo test --manifest-path rust/Cargo.toml --workspace

test: test-python test-rust

test-e2e:
    pytest tests/e2e/ -v

test-all: test test-e2e

# Fast inner loop: Python lint plus unit tests. No Rust compile, no e2e.
quick: lint-python
    pytest tests/unit/ -q

# Cross-phase public-API sweep. Rule 4 of the build order requires this at
# every phase boundary; scripts/integration_phase.py was absent until Phase 16.

# Sweep every phase's public API for drift. 17 sections.
integration:
    python scripts/integration_phase.py

coverage:
    pytest tests/ --cov=codeguardian --cov-report=term-missing --cov-report=xml

# Build and place the native extension. Verifies the artifact loads and exports
# every symbol the bridge calls; rolls back on a failed verification.

# Build, verify, and place the native extension without clobbering the install.
build:
    python scripts/build_pyo3.py

# Compile the workspace in the dev profile for a fast type/borrow check.
# Does NOT place the extension — the native install path is release-only.

# Fast dev-profile workspace compile. Does not place the extension.
build-debug:
    python scripts/build_rust.py --profile dev

build-rust:
    cargo build --manifest-path rust/Cargo.toml --workspace --release

install-cli:
    cargo install --path rust/crates/codeguardian-cli --force --locked

benchmark:
    python scripts/benchmark.py

validate-schemas:
    python scripts/validate_schemas.py

# Apply pending schema migrations. --dry-run reports without writing.
migrate *ARGS:
    python scripts/migrate.py {{ARGS}}

doctor:
    cg config doctor

# Verify the MCP frontend reaches the daemon and lists its tools.
mcp:
    cg mcp --check

daemon-restart:
    cg daemon restart

docs-serve:
    mkdocs serve

docs-build:
    mkdocs build --strict

# The cargo target directory is $CARGO_TARGET_DIR, which defaults to
# $HOME/.cache/codeguardian-target — not rust/target. Removing only rust/target
# left the real build cache in place. Removing the cache costs a full workspace
# rebuild on the next `just build`.

# Remove build, docs, test, and cargo caches. Next build is a full rebuild.
clean:
    rm -rf build dist site rust/target
    rm -rf "${CARGO_TARGET_DIR:-$HOME/.cache/codeguardian-target}"
    rm -rf .pytest_cache .mypy_cache .ruff_cache .hypothesis htmlcov
    rm -rf .coverage coverage.xml
    find . -type d -name __pycache__ -prune -exec rm -rf {} \;
    find . -type d -name '*.egg-info' -prune -exec rm -rf {} \;

# The full gate: lint, unit/contract/integration, Rust, e2e, cross-phase, schemas.
ci: lint test test-e2e integration validate-schemas

# The gate-focused subset, for iterating on the end-to-end proof alone.
ci-e2e: test-e2e integration
