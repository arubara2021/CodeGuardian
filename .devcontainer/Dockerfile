# Canonical CodeGuardian development image.
#
# devcontainer.json builds this file. The toolchain is baked once at image
# build time rather than installed by devcontainer features on every
# container create, which for a workspace with ten Rust crates is the
# difference between a seconds-long start and a minutes-long one.
#
# docker-in-docker stays a devcontainer feature: baking a working DinD
# setup is genuinely hard and the feature is maintained by people who do
# only that. Everything else lives here so there is one definition.

FROM mcr.microsoft.com/devcontainers/base:ubuntu-24.04

# Ubuntu 24.04 ships Python 3.12 as its default python3, which is the
# project's minimum. No PPA is needed, so the image does not depend on a
# third-party package archive staying available.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        pkg-config \
        libssl-dev \
        python3.12 \
        python3.12-venv \
        python3.12-dev \
        python3-pip \
        ca-certificates \
        curl \
        git \
        jq \
    && rm -rf /var/lib/apt/lists/*

# bubblewrap is deliberately NOT installed. It cannot create user
# namespaces inside an unprivileged container, so `cg config doctor`
# would report `bwrap` present while every sandbox creation failed.
# Leaving it absent makes the doctor honest and points the operator at
# the Docker fallback, which is the path that actually works here.

USER vscode
WORKDIR /workspaces

# rust-toolchain.toml pins channel=stable with rustfmt and clippy and
# profile=minimal. rustup reads that file on first use inside the repo,
# so installing the toolchain here would be redundant and could drift
# from the pin. Only rustup itself is installed.
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
      | sh -s -- -y --profile minimal --default-toolchain none \
    && echo '. "$HOME/.cargo/env"' >> "$HOME/.bashrc"

# `just` has no first-party devcontainer feature. The official installer
# is the documented path; it is a network fetch at image build time only.
RUN curl --proto '=https' --tlsv1.2 -sSf https://just.systems/install.sh \
      | bash -s -- --to "$HOME/.local/bin"

ENV PATH="/home/vscode/.cargo/bin:/home/vscode/.local/bin:${PATH}"
ENV CARGO_TERM_COLOR=always
ENV PYTHONUNBUFFERED=1
