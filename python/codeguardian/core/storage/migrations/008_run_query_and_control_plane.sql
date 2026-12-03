-- Migration 008: Phase 13.5 control-plane and RunQueryService persistence tables.
--
-- Adds canonical storage tables for:
--   1. ``activity_events``   - ordered, cursor-resumable intra-phase telemetry
--   2. ``pending_interrupts`` - durable human-in-the-loop interrupt records
--   3. ``idempotency_keys``   - deduplication store for state-mutating commands
--
-- Every statement uses IF NOT EXISTS so partial application or re-inspection
-- remains safe.

CREATE TABLE IF NOT EXISTS activity_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    event_id INTEGER NOT NULL,
    slot TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('llm_call', 'tool_call', 'sandbox_exec', 'verifier_pass', 'heartbeat')),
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

CREATE TABLE IF NOT EXISTS pending_interrupts (
    interrupt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    slot TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'consent',
    status TEXT NOT NULL CHECK (status IN ('pending', 'resolved', 'expired', 'cancelled')),
    reason TEXT NOT NULL DEFAULT '',
    interrupt_json TEXT NOT NULL,
    resolution_json TEXT,
    resolved_by TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_pending_interrupts_run
    ON pending_interrupts (run_id, status, created_at ASC);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    run_id TEXT,
    request_hash TEXT NOT NULL,
    action_id TEXT,
    status TEXT NOT NULL DEFAULT 'completed' CHECK (status IN ('accepted', 'completed', 'failed')),
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_idempotency_keys_run
    ON idempotency_keys (run_id, created_at DESC);
