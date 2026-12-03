"""Unified SQLite run query service, activity replay, and command idempotency store."""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from codeguardian.core.orchestrator.activity import ActivityEvent, ActivityKind
from codeguardian.core.orchestrator.cost_ledger import CostEntry, CostLedger
from codeguardian.core.orchestrator.interrupts import PendingInterrupt
from codeguardian.core.orchestrator.projection import (
    ProgressProjection,
    RunProjection,
    RunStatus,
    SlotProjection,
    VerifierAttemptProjection,
    sanitize_projection_value,
)
from codeguardian.core.storage.sqlite_store import SQLiteStore

__all__ = [
    "IdempotencyConflictError",
    "IdempotencyRecord",
    "IdempotencyResult",
    "RunNotFoundError",
    "RunQueryService",
]


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _canonical_json(value: Any) -> str:
    sanitized = sanitize_projection_value(value)
    return json.dumps(
        sanitized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _fingerprint_request(command_name: str, payload: Mapping[str, Any] | None) -> str:
    canonical = _canonical_json(
        {"command": command_name, "payload": dict(payload or {})}
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class RunNotFoundError(LookupError):
    """Raised when querying a ``run_id`` that does not exist in storage."""


class IdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with a different command or payload."""


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    """Persisted outcome of an idempotent state-mutating engine command."""

    idempotency_key: str
    command_name: str
    request_fingerprint: str
    action_id: str
    status: Literal["accepted", "completed", "failed"] = "accepted"
    response: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "idempotency_key": self.idempotency_key,
            "command_name": self.command_name,
            "request_fingerprint": self.request_fingerprint,
            "action_id": self.action_id,
            "status": self.status,
            "response": copy.deepcopy(self.response),
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class IdempotencyResult:
    """Result envelope indicating whether a command executed fresh or replayed."""

    record: IdempotencyRecord
    replayed: bool


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cg_run_records (
    run_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'idle',
    active_slot TEXT,
    budget_usd REAL,
    completed_units INTEGER NOT NULL DEFAULT 0,
    total_units INTEGER NOT NULL DEFAULT 0,
    unit_label TEXT NOT NULL DEFAULT 'phases',
    percent REAL,
    phase_elapsed_ms INTEGER NOT NULL DEFAULT 0,
    phase_estimated_ms INTEGER,
    estimating INTEGER NOT NULL DEFAULT 1,
    audit_head TEXT,
    audit_verified INTEGER NOT NULL DEFAULT 1,
    audit_warning TEXT,
    error_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cg_run_slots (
    run_id TEXT NOT NULL,
    slot_order INTEGER NOT NULL,
    name TEXT NOT NULL,
    group_name TEXT NOT NULL DEFAULT 'default',
    status TEXT NOT NULL DEFAULT 'pending',
    attempt INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    duration_ms INTEGER,
    summary TEXT NOT NULL DEFAULT '',
    error_code TEXT,
    suggested_action TEXT,
    PRIMARY KEY (run_id, name),
    FOREIGN KEY (run_id) REFERENCES cg_run_records(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_cg_run_slots_order
    ON cg_run_slots (run_id, slot_order ASC);

CREATE TABLE IF NOT EXISTS cg_verifier_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    verifier TEXT NOT NULL,
    verdict TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    timestamp TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES cg_run_records(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_cg_verifier_verdicts_run
    ON cg_verifier_verdicts (run_id, id ASC);

CREATE TABLE IF NOT EXISTS cg_cost_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    entry_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    call_id TEXT,
    timestamp TEXT NOT NULL,
    UNIQUE (run_id, entry_id),
    FOREIGN KEY (run_id) REFERENCES cg_run_records(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_cg_cost_entries_run
    ON cg_cost_entries (run_id, entry_id ASC);

CREATE TABLE IF NOT EXISTS pending_interrupts (
    interrupt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    slot TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'consent',
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    interrupt_json TEXT NOT NULL,
    resolution_json TEXT,
    resolved_by TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_pending_interrupts_run
    ON pending_interrupts (run_id, status, created_at ASC);

CREATE TABLE IF NOT EXISTS activity_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    slot TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    idempotency_key TEXT,
    UNIQUE (run_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_activity_events_cursor
    ON activity_events (run_id, event_id ASC);

CREATE INDEX IF NOT EXISTS idx_activity_events_kind
    ON activity_events (run_id, kind, event_id ASC);

CREATE UNIQUE INDEX IF NOT EXISTS idx_activity_events_idem
    ON activity_events (run_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    run_id TEXT,
    request_hash TEXT NOT NULL,
    action_id TEXT,
    status TEXT NOT NULL DEFAULT 'accepted',
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_idempotency_keys_run
    ON idempotency_keys (run_id, created_at DESC);
"""


class RunQueryService:
    """Read-model parity query service and persistent command idempotency store."""

    def __init__(self, db: SQLiteStore | sqlite3.Connection | str | Path) -> None:
        self._lock = threading.RLock()
        self._store: SQLiteStore | None = None
        if isinstance(db, SQLiteStore):
            self._store = db
            self._conn = db.connection
            self._owns_connection = False
        elif isinstance(db, sqlite3.Connection):
            self._conn = db
            self._owns_connection = False
        else:
            db_path = Path(db)
            if str(db_path) != ":memory:":
                db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(db_path),
                isolation_level=None,
                check_same_thread=False,
            )
            self._owns_connection = True
            if str(db_path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL;")

        self._conn.row_factory = sqlite3.Row
        self.ensure_schema()

    def ensure_schema(self) -> None:
        """Create required query, event, and idempotency tables if absent."""
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)

    def close(self) -> None:
        """Close the underlying SQLite connection if owned by this service."""
        with self._lock:
            if self._owns_connection:
                self._conn.close()
                self._owns_connection = False

    def __enter__(self) -> RunQueryService:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def upsert_run(
        self,
        *,
        run_id: str,
        seq: int = 0,
        status: RunStatus = "idle",
        active_slot: str | None = None,
        budget_usd: float | None = None,
        progress: ProgressProjection | None = None,
        audit_head: str | None = None,
        audit_verified: bool = True,
        audit_warning: str | None = None,
        error: Mapping[str, Any] | None = None,
        updated_at: str | None = None,
    ) -> None:
        """Insert or update top-level run metadata and progress metrics."""
        if not run_id.strip():
            raise ValueError("run_id must be non-empty")
        prog = progress or ProgressProjection()
        now = updated_at or _utc_now_iso()
        clean_error = (
            sanitize_projection_value(dict(error)) if error is not None else None
        )
        error_json = _canonical_json(clean_error) if clean_error is not None else None

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cg_run_records (
                    run_id, seq, status, active_slot, budget_usd,
                    completed_units, total_units, unit_label, percent,
                    phase_elapsed_ms, phase_estimated_ms, estimating,
                    audit_head, audit_verified, audit_warning, error_json,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    seq = excluded.seq,
                    status = excluded.status,
                    active_slot = excluded.active_slot,
                    budget_usd = COALESCE(excluded.budget_usd, cg_run_records.budget_usd),
                    completed_units = excluded.completed_units,
                    total_units = excluded.total_units,
                    unit_label = excluded.unit_label,
                    percent = excluded.percent,
                    phase_elapsed_ms = excluded.phase_elapsed_ms,
                    phase_estimated_ms = excluded.phase_estimated_ms,
                    estimating = excluded.estimating,
                    audit_head = excluded.audit_head,
                    audit_verified = excluded.audit_verified,
                    audit_warning = excluded.audit_warning,
                    error_json = excluded.error_json,
                    updated_at = excluded.updated_at
                """,
                (
                    run_id,
                    seq,
                    status,
                    active_slot,
                    budget_usd,
                    prog.completed_units,
                    prog.total_units,
                    prog.unit_label,
                    prog.percent,
                    prog.phase_elapsed_ms,
                    prog.phase_estimated_ms,
                    1 if prog.estimating else 0,
                    audit_head,
                    1 if audit_verified else 0,
                    audit_warning,
                    error_json,
                    now,
                    now,
                ),
            )

    def upsert_slot(
        self,
        *,
        run_id: str,
        slot_order: int,
        slot: SlotProjection,
    ) -> None:
        """Persist or update a pipeline slot summary for ``run_id``."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cg_run_slots (
                    run_id, slot_order, name, group_name, status, attempt,
                    started_at, finished_at, duration_ms, summary,
                    error_code, suggested_action
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, name) DO UPDATE SET
                    slot_order = excluded.slot_order,
                    group_name = excluded.group_name,
                    status = excluded.status,
                    attempt = excluded.attempt,
                    started_at = excluded.started_at,
                    finished_at = excluded.finished_at,
                    duration_ms = excluded.duration_ms,
                    summary = excluded.summary,
                    error_code = excluded.error_code,
                    suggested_action = excluded.suggested_action
                """,
                (
                    run_id,
                    slot_order,
                    slot.name,
                    slot.group,
                    slot.status,
                    slot.attempt,
                    slot.started_at,
                    slot.finished_at,
                    slot.duration_ms,
                    slot.summary,
                    slot.error_code,
                    slot.suggested_action,
                ),
            )

    def record_verifier_verdict(
        self,
        *,
        run_id: str,
        verdict: VerifierAttemptProjection,
    ) -> None:
        """Append a verifier attempt verdict without overwriting earlier attempts."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cg_verifier_verdicts (
                    run_id, attempt, verifier, verdict, reason, timestamp
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    verdict.attempt,
                    verdict.verifier,
                    verdict.verdict,
                    verdict.reason,
                    verdict.timestamp,
                ),
            )

    def record_cost_entry(self, *, run_id: str, entry: CostEntry) -> None:
        """Persist a single model cost entry; idempotent on ``(run_id, entry_id)``."""
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cg_cost_entries (
                    run_id, entry_id, role, provider, model,
                    input_tokens, output_tokens, cached_tokens,
                    cost_usd, call_id, timestamp
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, entry_id) DO NOTHING
                """,
                (
                    run_id,
                    entry.entry_id,
                    entry.role,
                    entry.provider,
                    entry.model,
                    entry.input_tokens,
                    entry.output_tokens,
                    entry.cached_tokens,
                    entry.cost_usd,
                    entry.call_id,
                    entry.timestamp,
                ),
            )

    def upsert_interrupt(self, interrupt: PendingInterrupt) -> None:
        """Persist or update a ``PendingInterrupt`` lifecycle record in ``pending_interrupts``."""
        clean_doc = sanitize_projection_value(interrupt.to_dict())
        resolution_raw = clean_doc.get("resolution")
        resolution_json = (
            _canonical_json(resolution_raw) if resolution_raw is not None else None
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pending_interrupts (
                    interrupt_id, run_id, slot, kind, status, reason,
                    interrupt_json, resolution_json, resolved_by, created_at, resolved_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(interrupt_id) DO UPDATE SET
                    status = excluded.status,
                    reason = excluded.reason,
                    interrupt_json = excluded.interrupt_json,
                    resolution_json = COALESCE(excluded.resolution_json, pending_interrupts.resolution_json),
                    resolved_by = COALESCE(excluded.resolved_by, pending_interrupts.resolved_by),
                    resolved_at = COALESCE(excluded.resolved_at, pending_interrupts.resolved_at)
                """,
                (
                    interrupt.interrupt_id,
                    interrupt.run_id,
                    interrupt.slot,
                    str(clean_doc.get("kind", "consent")),
                    interrupt.status,
                    str(clean_doc.get("reason", "")),
                    _canonical_json(clean_doc),
                    resolution_json,
                    clean_doc.get("resolved_by"),
                    interrupt.created_at,
                    clean_doc.get("resolved_at"),
                ),
            )

    def persist_projection(
        self,
        projection: RunProjection,
        *,
        cost_entries: Sequence[CostEntry] = (),
        interrupt: PendingInterrupt | None = None,
    ) -> None:
        """Persist a complete live ``RunProjection`` snapshot atomically for historical parity."""
        with self._lock:
            started_tx = not self._conn.in_transaction
            if started_tx:
                self._conn.execute("BEGIN IMMEDIATE")
            try:
                self.upsert_run(
                    run_id=projection.run_id,
                    seq=projection.seq,
                    status=projection.status,
                    active_slot=projection.active_slot,
                    budget_usd=projection.cost.budget_usd,
                    progress=projection.progress,
                    audit_head=projection.audit_head,
                    audit_verified=projection.audit_verified,
                    audit_warning=projection.audit_warning,
                    error=projection.error,
                    updated_at=projection.updated_at,
                )

                self._conn.execute(
                    "DELETE FROM cg_run_slots WHERE run_id = ?", (projection.run_id,)
                )
                for idx, slot in enumerate(projection.slots):
                    self.upsert_slot(
                        run_id=projection.run_id, slot_order=idx, slot=slot
                    )

                self._conn.execute(
                    "DELETE FROM cg_verifier_verdicts WHERE run_id = ?",
                    (projection.run_id,),
                )
                for item in projection.verifier_history:
                    self.record_verifier_verdict(run_id=projection.run_id, verdict=item)

                self._conn.execute(
                    "DELETE FROM cg_cost_entries WHERE run_id = ?", (projection.run_id,)
                )
                if cost_entries:
                    for entry in cost_entries:
                        self.record_cost_entry(run_id=projection.run_id, entry=entry)
                elif projection.cost.status == "settled":
                    settled_roles = list(projection.cost.by_role.items())
                    if settled_roles:
                        for idx, (role, amount) in enumerate(settled_roles, start=1):
                            in_tok = projection.cost.input_tokens if idx == 1 else 0
                            out_tok = projection.cost.output_tokens if idx == 1 else 0
                            cache_tok = projection.cost.cached_tokens if idx == 1 else 0
                            self.record_cost_entry(
                                run_id=projection.run_id,
                                entry=CostEntry(
                                    entry_id=idx,
                                    run_id=projection.run_id,
                                    role=role,
                                    provider="persisted",
                                    model="persisted",
                                    input_tokens=in_tok,
                                    output_tokens=out_tok,
                                    cached_tokens=cache_tok,
                                    cost_usd=amount,
                                    timestamp=projection.updated_at,
                                ),
                            )
                    else:
                        self.record_cost_entry(
                            run_id=projection.run_id,
                            entry=CostEntry(
                                entry_id=1,
                                run_id=projection.run_id,
                                role="run",
                                provider="persisted",
                                model="persisted",
                                input_tokens=projection.cost.input_tokens,
                                output_tokens=projection.cost.output_tokens,
                                cached_tokens=projection.cost.cached_tokens,
                                cost_usd=projection.cost.total_cost_usd,
                                timestamp=projection.updated_at,
                            ),
                        )
                elif (
                    projection.cost.input_tokens > 0
                    or projection.cost.output_tokens > 0
                    or projection.cost.cached_tokens > 0
                ):
                    self.record_cost_entry(
                        run_id=projection.run_id,
                        entry=CostEntry(
                            entry_id=1,
                            run_id=projection.run_id,
                            role="run",
                            provider="persisted",
                            model="persisted",
                            input_tokens=projection.cost.input_tokens,
                            output_tokens=projection.cost.output_tokens,
                            cached_tokens=projection.cost.cached_tokens,
                            cost_usd=None,
                            timestamp=projection.updated_at,
                        ),
                    )

                self._conn.execute(
                    "DELETE FROM pending_interrupts WHERE run_id = ?",
                    (projection.run_id,),
                )
                if interrupt is not None:
                    self.upsert_interrupt(interrupt)
                elif projection.pending_interrupt is not None:
                    restored_interrupt = PendingInterrupt.from_dict(
                        projection.pending_interrupt
                    )
                    self.upsert_interrupt(restored_interrupt)

                if started_tx and self._conn.in_transaction:
                    self._conn.execute("COMMIT")
            except BaseException:
                if started_tx and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def get_run_projection(self, run_id: str) -> RunProjection:
        """Reconstruct a live-identical ``RunProjection`` for any stored run."""
        with self._lock:
            run_row = self._conn.execute(
                "SELECT * FROM cg_run_records WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None:
                raise RunNotFoundError(f"No stored run found for run_id={run_id!r}")

            slot_rows = self._conn.execute(
                "SELECT * FROM cg_run_slots WHERE run_id = ? ORDER BY slot_order ASC",
                (run_id,),
            ).fetchall()
            slots = tuple(
                SlotProjection(
                    name=str(row["name"]),
                    group=str(row["group_name"]),
                    status=row["status"],
                    attempt=int(row["attempt"]),
                    started_at=row["started_at"],
                    finished_at=row["finished_at"],
                    duration_ms=(
                        int(row["duration_ms"])
                        if row["duration_ms"] is not None
                        else None
                    ),
                    summary=str(row["summary"]),
                    error_code=row["error_code"],
                    suggested_action=row["suggested_action"],
                )
                for row in slot_rows
            )

            verdict_rows = self._conn.execute(
                "SELECT * FROM cg_verifier_verdicts WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
            verifier_history = tuple(
                VerifierAttemptProjection(
                    attempt=int(row["attempt"]),
                    verifier=str(row["verifier"]),
                    verdict=str(row["verdict"]),
                    reason=str(row["reason"]),
                    timestamp=str(row["timestamp"]),
                )
                for row in verdict_rows
            )

            interrupt_row = self._conn.execute(
                """
                SELECT interrupt_json FROM pending_interrupts
                WHERE run_id = ? AND status = 'pending'
                ORDER BY created_at DESC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            pending_interrupt: dict[str, Any] | None = None
            if interrupt_row is not None:
                parsed_int = PendingInterrupt.from_dict(
                    json.loads(interrupt_row["interrupt_json"])
                )
                pending_interrupt = parsed_int.to_projection_dict()

            budget_raw = run_row["budget_usd"]
            ledger = CostLedger(
                run_id=run_id,
                budget_usd=float(budget_raw) if budget_raw is not None else None,
            )
            cost_rows = self._conn.execute(
                "SELECT * FROM cg_cost_entries WHERE run_id = ? ORDER BY entry_id ASC",
                (run_id,),
            ).fetchall()
            for row in cost_rows:
                ledger.record_call(
                    role=str(row["role"]),
                    provider=str(row["provider"]),
                    model=str(row["model"]),
                    input_tokens=int(row["input_tokens"]),
                    output_tokens=int(row["output_tokens"]),
                    cached_tokens=int(row["cached_tokens"]),
                    cost_usd=float(row["cost_usd"])
                    if row["cost_usd"] is not None
                    else None,
                    call_id=row["call_id"],
                    timestamp=str(row["timestamp"]),
                )

            estimating = bool(run_row["estimating"])
            raw_pct = run_row["percent"]
            percent = None if estimating or raw_pct is None else float(raw_pct)
            raw_est = run_row["phase_estimated_ms"]
            progress = ProgressProjection(
                completed_units=int(run_row["completed_units"]),
                total_units=int(run_row["total_units"]),
                unit_label=str(run_row["unit_label"]),
                percent=percent,
                phase_elapsed_ms=int(run_row["phase_elapsed_ms"]),
                phase_estimated_ms=int(raw_est) if raw_est is not None else None,
                estimating=estimating,
            )

            raw_error = run_row["error_json"]
            error_dict = (
                sanitize_projection_value(json.loads(raw_error))
                if raw_error is not None
                else None
            )

            return RunProjection(
                run_id=str(run_row["run_id"]),
                seq=int(run_row["seq"]),
                status=run_row["status"],
                active_slot=run_row["active_slot"],
                slots=slots,
                verifier_history=verifier_history,
                pending_interrupt=pending_interrupt,
                cost=ledger.to_projection(),
                progress=progress,
                audit_head=run_row["audit_head"],
                audit_verified=bool(run_row["audit_verified"]),
                audit_warning=run_row["audit_warning"],
                error=error_dict,
                updated_at=str(run_row["updated_at"]),
            )

    def list_run_projections(
        self,
        *,
        status: RunStatus | None = None,
        limit: int = 50,
    ) -> tuple[RunProjection, ...]:
        """List stored runs ordered newest-first as ``RunProjection`` snapshots."""
        if limit < 1:
            raise ValueError("limit must be >= 1")
        with self._lock:
            if status is not None:
                rows = self._conn.execute(
                    """
                    SELECT run_id FROM cg_run_records
                    WHERE status = ?
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT run_id FROM cg_run_records
                    ORDER BY updated_at DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return tuple(self.get_run_projection(str(row["run_id"])) for row in rows)

    def record_activity_event(self, event: ActivityEvent) -> ActivityEvent:
        """Persist an ``ActivityEvent`` idempotently in ``activity_events``."""
        clean_payload = sanitize_projection_value(event.payload)
        payload_json = _canonical_json(clean_payload)

        with self._lock:
            if event.idempotency_key is not None:
                existing_key = self._conn.execute(
                    """
                    SELECT * FROM activity_events
                    WHERE run_id = ? AND idempotency_key = ?
                    """,
                    (event.run_id, event.idempotency_key),
                ).fetchone()
                if existing_key is not None:
                    return self._row_to_activity_event(existing_key)

            existing_id = self._conn.execute(
                """
                SELECT * FROM activity_events
                WHERE run_id = ? AND event_id = ?
                """,
                (event.run_id, event.event_id),
            ).fetchone()
            if existing_id is not None:
                return self._row_to_activity_event(existing_id)

            self._conn.execute(
                """
                INSERT INTO activity_events (
                    run_id, event_id, slot, kind, summary,
                    payload_json, timestamp, idempotency_key
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.run_id,
                    event.event_id,
                    event.slot,
                    event.kind,
                    event.summary,
                    payload_json,
                    event.timestamp,
                    event.idempotency_key,
                ),
            )
            return event

    def get_activity_events(
        self,
        run_id: str,
        *,
        since_event_id: int = 0,
        kinds: Collection[ActivityKind] | None = None,
        limit: int | None = None,
    ) -> tuple[ActivityEvent, ...]:
        """Replay persisted ``ActivityEvent`` records strictly after ``since_event_id``."""
        if since_event_id < 0:
            raise ValueError("since_event_id must be >= 0")
        if limit is not None and limit < 1:
            raise ValueError("limit must be >= 1 when provided")

        with self._lock:
            params: list[Any] = [run_id, since_event_id]
            where_clauses = ["run_id = ?", "event_id > ?"]

            if kinds is not None:
                kind_list = sorted(set(kinds))
                if not kind_list:
                    return ()
                placeholders = ", ".join("?" for _ in kind_list)
                where_clauses.append(f"kind IN ({placeholders})")
                params.extend(kind_list)

            sql = (
                "SELECT * FROM activity_events "
                f"WHERE {' AND '.join(where_clauses)} "
                "ORDER BY event_id ASC"
            )
            if limit is not None:
                sql += " LIMIT ?"
                params.append(limit)

            rows = self._conn.execute(sql, params).fetchall()
            return tuple(self._row_to_activity_event(row) for row in rows)

    def lookup_command(self, idempotency_key: str) -> IdempotencyRecord | None:
        """Retrieve a previously recorded idempotent command outcome from ``idempotency_keys``."""
        if not idempotency_key.strip():
            raise ValueError("idempotency_key must be non-empty")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_idempotency_record(row)

    def execute_idempotent(
        self,
        *,
        idempotency_key: str,
        command_name: str,
        payload: Mapping[str, Any] | None = None,
        handler: Callable[[str], Mapping[str, Any] | None] | None = None,
        action_id: str | None = None,
        run_id: str | None = None,
    ) -> IdempotencyResult:
        """Deduplicate state-mutating commands across client retries and reconnects."""
        if not idempotency_key.strip():
            raise ValueError("idempotency_key must be non-empty")
        if not command_name.strip():
            raise ValueError("command_name must be non-empty")

        fingerprint = _fingerprint_request(command_name, payload)
        resolved_run_id = run_id or (
            str(payload["run_id"])
            if isinstance(payload, Mapping) and payload.get("run_id") is not None
            else None
        )

        with self._lock:
            existing = self.lookup_command(idempotency_key)
            if existing is not None:
                if (
                    existing.command_name != command_name
                    or existing.request_fingerprint != fingerprint
                ):
                    raise IdempotencyConflictError(
                        f"Idempotency key {idempotency_key!r} already bound to a different request"
                    )
                return IdempotencyResult(record=existing, replayed=True)

            resolved_action_id = action_id or f"act-{uuid.uuid4().hex[:12]}"
            raw_response = handler(resolved_action_id) if handler is not None else {}
            clean_response = sanitize_projection_value(dict(raw_response or {}))
            created_at = _utc_now_iso()

            record = IdempotencyRecord(
                idempotency_key=idempotency_key,
                command_name=command_name,
                request_fingerprint=fingerprint,
                action_id=resolved_action_id,
                status="accepted",
                response=clean_response,
                created_at=created_at,
            )
            self._conn.execute(
                """
                INSERT INTO idempotency_keys (
                    idempotency_key, operation, run_id, request_hash,
                    action_id, status, response_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.idempotency_key,
                    record.command_name,
                    resolved_run_id,
                    record.request_fingerprint,
                    record.action_id,
                    record.status,
                    _canonical_json(record.response),
                    record.created_at,
                ),
            )
            return IdempotencyResult(record=record, replayed=False)

    @staticmethod
    def _row_to_activity_event(row: sqlite3.Row) -> ActivityEvent:
        return ActivityEvent(
            event_id=int(row["event_id"]),
            run_id=str(row["run_id"]),
            slot=str(row["slot"]),
            kind=row["kind"],
            summary=str(row["summary"]),
            payload=json.loads(row["payload_json"]),
            timestamp=str(row["timestamp"]),
            idempotency_key=row["idempotency_key"],
        )

    @staticmethod
    def _row_to_idempotency_record(row: sqlite3.Row) -> IdempotencyRecord:
        raw_action = row["action_id"]
        return IdempotencyRecord(
            idempotency_key=str(row["idempotency_key"]),
            command_name=str(row["operation"]),
            request_fingerprint=str(row["request_hash"]),
            action_id=str(raw_action) if raw_action is not None else "",
            status=row["status"],
            response=json.loads(row["response_json"]),
            created_at=str(row["created_at"]),
        )
