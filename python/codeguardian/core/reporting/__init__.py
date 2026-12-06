"""Run-artifact content generators.

This package turns what a finished run wrote on disk into documents a
human or a CI job consumes. It never re-runs the engine and never
fabricates a fact an artifact does not carry: every summary exposes
``available`` and ``reason``, and an unreadable artifact renders as
unavailable rather than as a clean result.

Layering is deliberate. ``_artifacts`` owns bounded, failure-honest reads.
``diff`` and ``blast_summary`` are leaf generators over one artifact each.
``pr_description`` and ``run_summary`` compose the leaves. Format adapters
land separately and delegate; SARIF is not reimplemented here because a
bundled plugin already emits it.

Importing this package reads no files and opens no store.
"""

from __future__ import annotations

from .blast_summary import BlastSummary, build_blast_summary
from .diff import DiffSummary, build_diff_summary
from .json_reporter import JsonReporter
from .markdown_reporter import MarkdownReporter
from .pr_description import PrDescription, build_pr_description
from .run_summary import SCHEMA_VERSION, RunSummary, build_run_summary
from .sarif import SarifReporterFacade

__all__ = [
    "SCHEMA_VERSION",
    "BlastSummary",
    "DiffSummary",
    "JsonReporter",
    "MarkdownReporter",
    "PrDescription",
    "RunSummary",
    "SarifReporterFacade",
    "build_blast_summary",
    "build_diff_summary",
    "build_pr_description",
    "build_run_summary",
]
