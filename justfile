# CodeGuardian task runner. The canonical Cargo workspace is rust/Cargo.toml.
# `just install` is the pure-Python editable dev path; `just build` installs the
# full native wheel via maturin and replaces the editable install.

set shell := ["sh", "-eu", "-c"]

default:
    @just --list

install:
    python -m pip install --upgrade pip
    python -m pip install -e "python/[dev]"
    python -m pip install "maturin>=1.7,<2" ruff mypy pre-commit pytest-cov hypothesis types-PyYAML
    pre-commit install

install-docs:
    python -m pip install mkdocs mkdocs-material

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

coverage:
    pytest tests/ --cov=codeguardian --cov-report=term-missing --cov-report=xml

build:
    maturin develop --release

build-debug:
    maturin develop

build-rust:
    cargo build --manifest-path rust/Cargo.toml --workspace --release

install-cli:
    cargo install --path rust/crates/codeguardian-cli --force

benchmark:
    python scripts/benchmark.py

validate-schemas:
    python scripts/validate_schemas.py

doctor:
    cg config doctor

daemon-restart:
    cg daemon restart

docs-serve:
    mkdocs serve

docs-build:
    mkdocs build --strict

clean:
    rm -rf build dist site rust/target
    rm -rf .pytest_cache .mypy_cache .ruff_cache .hypothesis htmlcov
    rm -rf .coverage coverage.xml
    find . -type d -name __pycache__ -prune -exec rm -rf {} \;
    find . -type d -name '*.egg-info' -prune -exec rm -rf {} \;

ci: lint test test-e2e
