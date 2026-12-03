"""Public CLI and headless daemon control-plane facade for CodeGuardian.

The Rust `cg` binary owns the user-facing CLI. This package exposes the
headless daemon, its RPC router, and the engine composition root, keeping
imports lazy so daemon startup remains fast and cycle-free.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from codeguardian.cli.daemon import DaemonConfig as DaemonConfig
    from codeguardian.cli.daemon import DaemonServer as DaemonServer
    from codeguardian.cli.main import main as main
    from codeguardian.cli.rpc import RpcRouter as RpcRouter
    from codeguardian.cli.wiring import EngineBundle as EngineBundle
    from codeguardian.cli.wiring import build_engine as build_engine

__all__ = [
    "DaemonConfig",
    "DaemonServer",
    "EngineBundle",
    "RpcRouter",
    "build_engine",
    "main",
]

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "DaemonConfig": ("codeguardian.cli.daemon", "DaemonConfig"),
    "DaemonServer": ("codeguardian.cli.daemon", "DaemonServer"),
    "EngineBundle": ("codeguardian.cli.wiring", "EngineBundle"),
    "RpcRouter": ("codeguardian.cli.rpc", "RpcRouter"),
    "build_engine": ("codeguardian.cli.wiring", "build_engine"),
    "main": ("codeguardian.cli.main", "main"),
}


def __getattr__(name: str) -> Any:
    """Resolve exported CLI and daemon symbols lazily on first access."""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return all public attributes exposed by this package."""
    return sorted(set(globals()) | set(__all__))
