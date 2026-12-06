"""Deterministic JSON reporter over the run-summary v1.1 contract.

The emitted document is exactly ``schemas/run-summary.json`` v1.1 — not a
private envelope. A CI consumer validates it against the published schema
without knowing anything about CodeGuardian's internals.

Serialization is sorted-key and stable: reporting the same finished run
twice produces byte-identical output, so a diff of two reports reflects a
change in the run rather than a change in dict ordering.

``strict_identity=False`` lets the reporter honour its contract — always
return a string — for a partial run result. The missing identifier is
named in a ``truth_report`` finding, never papered over with a synthetic
id. A run that is still in flight is still refused, because the schema's
status enum cannot represent it truthfully.
"""

from __future__ import annotations

import json
from typing import Any

from .run_summary import build_run_summary

__all__ = ["JsonReporter"]


class JsonReporter:
    """Render a finished run as a schema-valid, deterministic JSON document."""

    name = "json"
    format = "json"

    def report(self, run_result: Any) -> str:
        """Return the run-summary document as sorted-key JSON."""
        summary = build_run_summary(run_result, strict_identity=False)
        return json.dumps(
            summary.document,
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
