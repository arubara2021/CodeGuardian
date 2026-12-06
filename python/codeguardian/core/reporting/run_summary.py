"""Run summary that validates against ``schemas/run-summary.json`` v1.1.

The schema is ``additionalProperties: false`` with a fixed finding-type
enum. Anything CodeGuardian wants to add goes in the ``extensions`` bag,
which the schema explicitly provides for that purpose. No version bump,
no new finding type, no schema edit.

Two honesty rules are enforced here.

A non-terminal run has no summary. ``build_run_summary`` refuses a run
still in flight rather than emitting a document that reads as finished.

The true engine status is always preserved. The schema's status enum is
narrower than the engine's, so ``paused`` maps to ``stopped`` for the
document while ``extensions.codeguardian.run_status`` carries the real
value and a finding names the mapping. Nothing is silently rounded into
a more flattering state.

One pre-existing mismatch is recorded rather than papered over: the
schema annotates ``run_id`` with ``format: uuid`` while the engine issues
``run-<hex12>`` identifiers. The real identifier is emitted, because
substituting a synthetic UUID would break the link to the audit chain.
``format`` is an annotation in draft 2020-12 and is not asserted by
default; a format-asserting validator will flag it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from codeguardian.core.errors import CodeGuardianError, ErrorCode

from ._artifacts import artifact_path, audit_head
from .blast_summary import BlastSummary, build_blast_summary
from .diff import DiffSummary, build_diff_summary
from .pr_description import build_pr_description

__all__ = ["SCHEMA_VERSION", "RunSummary", "build_run_summary"]

SCHEMA_VERSION = "1.1"

_STATUS_MAP: dict[str, str] = {
    "success": "success",
    "completed": "success",
    "failure": "failure",
    "failed": "failure",
    "stopped": "stopped",
    "cancelled": "stopped",
    "paused": "stopped",
    "dry_run": "dry_run",
}
_NON_TERMINAL = frozenset({"running", "idle", "pending"})
_SEVERITY_BY_RISK = {"critical": "critical", "warning": "warning", "info": "info"}


def _schema_path() -> Path | None:
    """Locate the packaged run-summary schema, or ``None``."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "schemas" / "run-summary.json"
        if candidate.is_file():
            return candidate
    return None


@dataclass(frozen=True, slots=True)
class RunSummary:
    """A schema-valid run summary plus the summaries it was built from."""

    document: dict[str, Any]
    diff: DiffSummary
    blast: BlastSummary
    validated: bool = False
    validation_note: str = ""
    findings: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_json(self) -> str:
        """Return the document as deterministic JSON."""
        return json.dumps(self.document, indent=2, sort_keys=True, ensure_ascii=False)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.document)


def _finding(
    kind: str,
    message: str,
    severity: str = "info",
    **extensions: Any,
) -> dict[str, Any]:
    """Build one schema-conformant finding."""
    entry: dict[str, Any] = {
        "type": kind,
        "message": message,
        "severity": severity if severity in _SEVERITY_BY_RISK.values() else "info",
    }
    if extensions:
        entry["extensions"] = extensions
    return entry


def build_run_summary(
    run_result: Any,
    *,
    directive: str | None = None,
    validate: bool = True,
    strict_identity: bool = True,
) -> RunSummary:
    """Compose and optionally validate a v1.1 run-summary document.

    Raises:
        CodeGuardianError: ``SYS_INVARIANT_VIOLATED`` when the run is not
            terminal, or when validation is requested and the composed
            document does not satisfy the schema.
    """
    run_id = str(getattr(run_result, "run_id", "") or "")
    engine_status = str(getattr(run_result, "status", "") or "unknown")
    identity_missing = False
    if not run_id:
        # A reporter must return a string even for a partial run result.
        # The gap is named in a finding rather than hidden behind a
        # fabricated identifier. The non-terminal guard below is NOT
        # relaxed: the schema cannot express an in-flight run.
        if strict_identity:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                "run summary requires a run_id",
            )
        run_id = "unrecorded"
        identity_missing = True
    if engine_status in _NON_TERMINAL:
        raise CodeGuardianError(
            ErrorCode.SYS_INVARIANT_VIOLATED,
            f"run {run_id!r} is {engine_status!r}; a summary describes a "
            "finished run, not one still in flight",
            details={"run_id": run_id, "status": engine_status},
        )

    mapped = _STATUS_MAP.get(engine_status, "failure")
    diff = build_diff_summary(run_result)
    blast = build_blast_summary(run_result)
    pr = build_pr_description(run_result, directive=directive)
    error = getattr(run_result, "error", None)

    findings: list[dict[str, Any]] = []
    if identity_missing:
        findings.append(
            _finding(
                "truth_report",
                "run_id was not recorded on the run result; this summary "
                "is not linked to a run row or an audit chain.",
                "warning",
            )
        )
    findings.append(
        _finding(
            "refactor_result",
            f"Run {run_id} finished as {engine_status}.",
            "info" if mapped == "success" else "warning",
            engine_status=engine_status,
            mapped_status=mapped,
        )
    )
    if mapped != engine_status and engine_status not in (
        "completed",
        "failed",
        "cancelled",
    ):
        findings.append(
            _finding(
                "refactor_result",
                f"Engine status {engine_status!r} is reported as {mapped!r} "
                "because the summary schema does not define it.",
                "warning",
                engine_status=engine_status,
            )
        )
    findings.append(
        _finding(
            "blast_radius",
            blast.headline(),
            "critical"
            if blast.band == "block"
            else "warning"
            if blast.band == "review"
            else "info",
            band=blast.band,
            score=blast.score,
            caller_search_complete=blast.caller_search_complete,
        )
    )
    for violation in blast.contract_violations:
        findings.append(
            _finding(
                "contract_violation",
                violation["assumption"] or "contract violation",
                _SEVERITY_BY_RISK.get(violation["risk"], "warning"),
                caller=violation["caller"],
            )
        )
    for gap in blast.coverage_gaps:
        findings.append(
            _finding(
                "coverage_gap",
                gap["reason"] or "no test covers this path",
                "info",
                caller=gap["caller"],
            )
        )
    for row in pr.verdicts:
        findings.append(
            _finding(
                "verifier_verdict",
                f"{row['role']}: {row['verdict']}"
                + (f" — {row['reason']}" if row["reason"] else ""),
                "info" if row["verdict"] == "pass" else "warning",
                role=row["role"],
                verdict=row["verdict"],
            )
        )
    findings.append(
        _finding(
            "test_result",
            diff.headline(),
            "info" if diff.available else "warning",
            added=diff.added,
            removed=diff.removed,
            files=list(diff.files),
        )
    )
    if error:
        findings.append(
            _finding("truth_report", str(error), "critical", source="run_result.error")
        )

    started = getattr(run_result, "started_at", None)
    finished = getattr(run_result, "finished_at", None)
    duration: float | None = None
    if started is not None and finished is not None:
        try:
            duration = max(0.0, (finished - started).total_seconds())
        except (TypeError, ValueError, AttributeError):
            duration = None

    audit = artifact_path(run_result, "audit_path", "audit.jsonl", "audit")
    headline = f"{engine_status}: {diff.headline()} · {blast.headline()}"
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "status": mapped,
        "headline": headline,
        "blast_radius_headline": blast.headline(),
        "key_findings": findings,
        "extensions": {
            "codeguardian": {
                "run_status": engine_status,
                "audit_path": str(audit) if audit is not None else None,
                "audit_head": audit_head(audit),
                "diff_available": diff.available,
                "blast_available": blast.available,
                "unrecorded": list(pr.unrecorded),
                "run_id_format": "codeguardian-run-id, not RFC 4122 UUID",
            }
        },
    }
    if duration is not None:
        document["duration_seconds"] = duration
    next_steps: list[str] = []
    if blast.band == "block":
        next_steps.append("Human review required before applying this change.")
    if blast.caller_search_complete is False:
        next_steps.append("Re-run analysis; the caller search was incomplete.")
    if not diff.available:
        next_steps.append("No patch was produced; inspect the run's refusal reason.")
    if audit is None:
        next_steps.append("No audit log was recorded; provenance is incomplete.")
    if next_steps:
        document["next_steps"] = next_steps

    validated = False
    note = "schema file not found; validation skipped"
    if validate:
        schema_file = _schema_path()
        if schema_file is not None:
            try:
                import jsonschema
            except ImportError:
                note = "jsonschema is not installed; validation skipped"
            else:
                schema = json.loads(schema_file.read_text(encoding="utf-8"))
                try:
                    jsonschema.validate(document, schema)
                except jsonschema.ValidationError as exc:
                    raise CodeGuardianError(
                        ErrorCode.SYS_INVARIANT_VIOLATED,
                        f"run summary violates run-summary v1.1: {exc.message}",
                        details={"run_id": run_id, "path": list(exc.absolute_path)},
                    ) from exc
                validated = True
                note = ""
    return RunSummary(
        document=document,
        diff=diff,
        blast=blast,
        validated=validated,
        validation_note=note,
        findings=tuple(findings),
    )
