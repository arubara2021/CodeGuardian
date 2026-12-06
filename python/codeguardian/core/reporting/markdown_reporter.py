"""Markdown reporter composing all four content generators.

The body is the pull-request description — intent, change, verification,
contract violations, coverage gaps, provenance — followed by the run
summary's headline, findings, and next steps. Nothing is re-derived: every
section reads an artifact the engine already wrote.

Absence is stated. A run with no patch says "no diff produced" with the
reason; a run with no audit log says provenance is incomplete. An empty
section would read as a clean result, which is the fabrication this
package exists to prevent.
"""

from __future__ import annotations

from typing import Any

from .pr_description import build_pr_description
from .run_summary import build_run_summary

__all__ = ["MarkdownReporter"]

_SEVERITY_MARK = {"critical": "!!", "warning": "!", "info": "-"}


class MarkdownReporter:
    """Render a finished run as a reviewer-facing Markdown document."""

    name = "markdown"
    format = "markdown"

    def report(self, run_result: Any) -> str:
        """Return the PR body plus a run-summary section."""
        pr = build_pr_description(run_result)
        summary = build_run_summary(run_result, strict_identity=False)
        document = summary.document

        lines: list[str] = [pr.markdown.rstrip(), "", "## Run summary", ""]
        lines.append(str(document.get("headline", "")))
        blast_headline = document.get("blast_radius_headline")
        if blast_headline:
            lines.extend(["", f"**Blast radius:** {blast_headline}"])

        findings = document.get("key_findings") or []
        if findings:
            lines.extend(["", "### Key findings", ""])
            for finding in findings:
                mark = _SEVERITY_MARK.get(str(finding.get("severity")), "-")
                kind = str(finding.get("type", "finding"))
                message = str(finding.get("message", ""))
                lines.append(f"- {mark} **{kind}** — {message}")
        else:
            lines.extend(["", "### Key findings", "", "_No findings recorded._"])

        next_steps = document.get("next_steps") or []
        if next_steps:
            lines.extend(["", "### Next steps", ""])
            lines.extend(f"1. {step}" for step in next_steps)

        duration = document.get("duration_seconds")
        if duration is not None:
            lines.extend(["", f"_Duration: {float(duration):.2f}s._"])

        if not summary.validated and summary.validation_note:
            lines.extend(["", f"_Schema validation: {summary.validation_note}._"])

        return "\n".join(lines) + "\n"
