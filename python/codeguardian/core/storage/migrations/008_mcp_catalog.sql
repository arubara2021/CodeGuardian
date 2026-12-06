-- 008_mcp_catalog.sql
--
-- Identity, provenance, and admission evidence for external MCP tools.
--
-- The namespace invariant is enforced in SQL, not only in Python: a tool
-- is UNIQUE(server_name, tool_name). Aggregating MCP servers into a flat
-- tool namespace lets one server shadow another's tool names; that is a
-- shipped vulnerability class (Docker mcp-gateway GHSA-m5m2-mrxf-7j7q,
-- CVE-2026-76097), so the database refuses the collision even if a future
-- caller forgets the check.
--
-- Forward-only and idempotent. Creates three new tables and three indexes.
-- No ALTER, no DROP, no data movement on any existing table.

PRAGMA foreign_keys = OFF;

CREATE TABLE IF NOT EXISTS mcp_servers (
    server_name           TEXT PRIMARY KEY,
    transport             TEXT NOT NULL
        CHECK (transport IN ('stdio', 'http')),
    endpoint              TEXT,
    enabled               INTEGER NOT NULL DEFAULT 1
        CHECK (enabled IN (0, 1)),
    declared_permissions  TEXT NOT NULL DEFAULT '{}',
    allowed_hosts         TEXT NOT NULL DEFAULT '[]',
    first_seen            TEXT NOT NULL,
    last_seen             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_tool_catalog (
    server_name      TEXT NOT NULL,
    tool_name        TEXT NOT NULL,
    description      TEXT NOT NULL DEFAULT '',
    input_schema     TEXT NOT NULL DEFAULT '{}',
    output_schema    TEXT NOT NULL DEFAULT '{}',
    description_hash TEXT NOT NULL,
    schema_hash      TEXT NOT NULL,
    admitted         INTEGER NOT NULL DEFAULT 0
        CHECK (admitted IN (0, 1)),
    scan_result      TEXT NOT NULL DEFAULT '',
    scan_reason      TEXT NOT NULL DEFAULT '',
    first_seen       TEXT NOT NULL,
    last_seen        TEXT NOT NULL,
    -- The namespace invariant. Two servers may both expose `read_file`;
    -- one server may not expose it twice.
    PRIMARY KEY (server_name, tool_name)
);

CREATE TABLE IF NOT EXISTS mcp_tool_admission_log (
    log_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    server_name       TEXT NOT NULL,
    tool_name         TEXT NOT NULL,
    admitted          INTEGER NOT NULL
        CHECK (admitted IN (0, 1)),
    scan_result       TEXT NOT NULL,
    reason            TEXT NOT NULL DEFAULT '',
    blocking_findings TEXT NOT NULL DEFAULT '[]',
    warning_findings  TEXT NOT NULL DEFAULT '[]',
    description_hash  TEXT NOT NULL DEFAULT '',
    prev_hash         TEXT NOT NULL DEFAULT '',
    rug_pull          INTEGER NOT NULL DEFAULT 0
        CHECK (rug_pull IN (0, 1)),
    attempted_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mcp_catalog_admitted
    ON mcp_tool_catalog (server_name, admitted);

CREATE INDEX IF NOT EXISTS idx_mcp_admission_tool
    ON mcp_tool_admission_log (server_name, tool_name, attempted_at DESC);

CREATE INDEX IF NOT EXISTS idx_mcp_admission_rugpull
    ON mcp_tool_admission_log (rug_pull, attempted_at DESC);

-- Restore the project default, matching migration 006's convention. This
-- migration only creates tables, so the toggle is not strictly required;
-- it is here so every migration leaves the connection in the same state.
PRAGMA foreign_keys = OFF;
