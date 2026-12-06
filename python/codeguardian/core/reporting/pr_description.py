"""Markdown pull-request body composed from run artifacts.

The body is assembled from what the engine recorded, not from a fresh
analysis. Facts the artifacts do not carry — the operator's directive,
for instance — are reported as unrecorded rather than guessed.

Verifier verdicts are read defensively: the artifact may hold one verdict
object, a list of them, or a stack wrapper. An unreadable verdict is
listed as unknown, because a missing verdict and a passing verdict are
different facts and a reviewer must be able to tell them apart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ._artifacts import artifact_path, as_sequence, first_present, read_json
from .blast_summary import BlastSummary, build_blast_summary
from .diff import DiffSummary, build_diff_summary

__all__ = ["PrDescription", "build_pr_description"]


def _verdict_rows(
    data: dict[str, Any] | None, reason: str
) -> tuple[dict[str, str], ...]:
    """Normalize a verification artifact into ``(role, verdict, reason)`` rows."""
    if data is None:
        return ({"role": "verification", "verdict": "unknown", "reason": reason},)
    candidates = as_sequence(first_present(data, "verdicts", "results", "attempts"))
    if not candidates:
        candidates = (data,)
    rows: list[dict[str, str]] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        nested = item.get("verdict")
        verdict = nested if isinstance(nested, dict) else item
        raw = verdict.get("verdict")
        rows.append(
            {
                "role": str(
                    first_present(verdict, "role", "verifier")
                    or item.get("role")
                    or "verifier"
                ),
                "verdict": str(raw) if isinstance(raw, str) and raw else "unknown",
                "reason": str(
                    first_present(verdict, "reason") or item.get("verdict_reason") or ""
                ),
            }
        )
    return tuple(rows) or (
        {"role": "verification", "verdict": "unknown", "reason": "no verdict entries"},
    )


@dataclass(frozen=True, slots=True)
class PrDescription:
    """A reviewer-facing body plus the facts it was built from."""

    run_id: str
    status: str
    markdown: str
    diff: DiffSummary
    blast: BlastSummary
    verdicts: tuple[dict[str, str], ...] = ()
    audit_path: str | None = None
    unrecorded: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "markdown": self.markdown,
            "diff": self.diff.to_dict(),
            "blast": self.blast.to_dict(),
            "verdicts": list(self.verdicts),
            "audit_path": self.audit_path,
            "unrecorded": list(self.unrecorded),
        }


def build_pr_description(
    run_result: Any,
    *,
    directive: str | None = None,
    excerpt_lines: int = 20,
) -> PrDescription:
    """Compose a Markdown PR body from the run's artifacts."""
    run_id = str(getattr(run_result, "run_id", "unknown"))
    status = str(getattr(run_result, "status", "unknown"))
    error = getattr(run_result, "error", None)
    diff = build_diff_summary(run_result, excerpt_lines=excerpt_lines)
    blast = build_blast_summary(run_result)
    verification_path = artifact_path(
        run_result, "verification_path", "verification.json", "verification"
    )
    verification_data, verification_reason = read_json(verification_path)
    verdicts = _verdict_rows(verification_data, verification_reason)
    audit = artifact_path(run_result, "audit_path", "audit.jsonl", "audit")
    audit_path = str(audit) if audit is not None else None

    unrecorded: list[str] = []
    if not directive:
        unrecorded.append("directive")
    if audit_path is None:
        unrecorded.append("audit_path")

    target = blast.target_path or "unrecorded"
    if blast.target_symbol:
        target = f"{target}:{blast.target_symbol}"

    lines: list[str] = [
        f"## CodeGuardian run `{run_id}`",
        "",
        f"**Outcome:** `{status}`  ",
        f"**Target:** `{target}`  ",
        f"**Blast radius:** {blast.headline()}",
        "",
        "### Intent",
        "",
        directive.strip()
        if directive
        else "_Directive not recorded in run artifacts._",
        "",
        "### Change",
        "",
        diff.headline(),
    ]
    if diff.available and diff.files:
        lines.extend(["", *[f"- `{name}`" for name in diff.files]])
    if diff.available and diff.excerpt:
        lines.extend(["", "```diff", diff.excerpt, "```"])
        if diff.truncated:
            lines.append("")
            lines.append(f"_Excerpt truncated: {diff.total_lines} line(s) total._")

    lines.extend(["", "### Verification", ""])
    lines.extend(
        f"- **{row['role']}**: `{row['verdict']}`"
        + (f" — {row['reason']}" if row["reason"] else "")
        for row in verdicts
    )

    if blast.contract_violations:
        lines.extend(["", "### Contract violations", ""])
        lines.extend(
            f"- `{item['caller'] or 'unknown caller'}` — "
            f"{item['assumption'] or 'unspecified'} ({item['risk']})"
            for item in blast.contract_violations
        )
    if blast.coverage_gaps:
        lines.extend(["", "### Coverage gaps", ""])
        lines.extend(
            f"- `{item['caller'] or 'unknown caller'}` — "
            f"{item['reason'] or 'no test covers this path'}"
            for item in blast.coverage_gaps
        )
    if blast.caller_search_complete is False:
        lines.extend(
            [
                "",
                (
                    "> **Caller search incomplete.** Static analysis could not bind "
                    "every call site; the impact list may be under-reported."
                ),
            ]
        )

    if error:
        lines.extend(["", "### Failure", "", f"```\n{error}\n```"])

    lines.extend(["", "### Provenance", ""])
    lines.append(f"- Run: `{run_id}`")
    lines.append(
        f"- Audit log: `{audit_path}`"
        if audit_path
        else "- Audit log: _not recorded for this run_"
    )
    if unrecorded:
        lines.append(f"- Unrecorded fields: {', '.join(unrecorded)}")

    return PrDescription(
        run_id=run_id,
        status=status,
        markdown="\n".join(lines) + "\n",
        diff=diff,
        blast=blast,
        verdicts=verdicts,
        audit_path=audit_path,
        unrecorded=tuple(unrecorded),
    )
