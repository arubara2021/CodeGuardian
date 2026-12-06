"""SARIF facade delegating to the bundled reporter plugin.

This module deliberately contains **no SARIF emitter**. Four writers
already exist in the repository:

1. ``plugins_bundled/reporters/sarif_reporter`` — blast findings to SARIF
2. ``local/verify.rs::render_verify_sarif`` — gate diagnostics
3. ``local/mod.rs::render_local_check_sarif`` — offline check report
4. ``lib.rs::sarif_from_run_payload`` — run error to a single result

The two Rust writers earn their place: they serve the native path where no
Python interpreter is available. A fifth emitter in Python would not. This
facade gives ``core.reporting`` a uniform trio while the bytes come from
the one bundled implementation, so the plugin and the facade can never
drift apart.

The delegation is a direct call rather than a registry lookup for two
reasons: ``core.reporting`` must not require a discovered plugin registry,
and the bundled plugin is a bounded, read-only formatter with no network
or subprocess surface. A caller who wants timeout and exception isolation
can still use ``registry.get_reporter("sarif")`` and get the fault barrier.
"""

from __future__ import annotations

from typing import Any

__all__ = ["SarifReporterFacade"]

_DELEGATE: Any | None = None


def _bundled() -> Any:
    """Return the cached bundled SARIF reporter instance."""
    global _DELEGATE
    if _DELEGATE is None:
        from codeguardian.plugins_bundled.reporters.sarif_reporter.plugin import (
            SarifReporterPlugin,
        )

        _DELEGATE = SarifReporterPlugin()
    return _DELEGATE


class SarifReporterFacade:
    """Present the bundled SARIF reporter through the reporting package."""

    name = "sarif"
    format = "sarif"

    def report(self, run_result: Any) -> str:
        """Return the bundled plugin's SARIF document, byte for byte."""
        return str(_bundled().report(run_result))
