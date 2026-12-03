"""WAL-mode SQLite access for the metadata and index layer.

This module is the only place in CodeGuardian that opens a SQLite
connection. Everything that stores structured metadata - run history,
checkpoints, model call records, blast radius metadata, verifier
verdicts, consent records, the skills index, cache entries, activity
events, pending interrupts, and idempotency keys - goes through the
``SQLiteStore`` class defined here.

The store is deliberately thin. It opens a connection, applies the
PRAGMAs that the design specifies, loads the sqlite-vec extension so
that the vector table in the initial schema can be created, and exposes
three primitives: ``execute`` for a single parameterized statement,
``query`` for a read that returns rows, and ``execute_script`` for a
multi-statement SQL file. It also exposes the two operations the
migration runner needs: ``is_migration_applied`` and ``record_migration``,
plus typed read/write helpers for ``activity_events``,
``pending_interrupts``, and ``idempotency_keys``.

Every SQLite error is translated into a ``CodeGuardianError`` so that
callers never see a raw ``sqlite3.Error``.

The store does not own transactions across method calls. SQLite is in
autocommit mode; a caller that needs atomicity wraps its own writes in
``BEGIN IMMEDIATE`` and ``COMMIT``. The autocommit default is the
correct choice for WAL mode because SQLite manages its own locking and
a long-lived Python-side transaction would block concurrent readers.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any

import sqlite_vec

from codeguardian.core.errors import CodeGuardianError, ErrorCode

__all__ = ["SQLiteStore"]


def _now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string with a Z suffix."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


# PRAGMAs applied on every connection. The reasoning for each:
#
#   journal_mode = WAL       Allows readers alongside one writer, which
#                            matters because the CLI reads while the
#                            pipeline writes.
#   synchronous = NORMAL     Same crash-safety as FULL for committed
#                            transactions in WAL mode, at half the fsync
#                            cost.
#   wal_autocheckpoint       Checkpoint every ~40 MB rather than every
#                            few writes, cutting fsync overhead.
#   mmap_size = 256 MB       Reduces read() syscall overhead for
#                            repeated queries.
#   busy_timeout = 5000      Wait five seconds instead of failing
#                            immediately when another writer holds the
#                            lock.
#   cache_size = 64 MB       Page cache for the connection.
_PRAGMAS: tuple[str, ...] = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA synchronous = NORMAL",
    "PRAGMA wal_autocheckpoint = 10000",
    "PRAGMA mmap_size = 268435456",
    "PRAGMA busy_timeout = 5000",
    "PRAGMA cache_size = -64000",
)


# The bookkeeping table that records which migration versions have been
# applied. It is created by open() rather than by a migration file so
# that it exists before the first migration is considered. Every
# migration runner has some form of this table; Alembic calls it
# alembic_version, Flyway calls it flyway_schema_history.
_SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS _schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
)
"""

_CONTROL_PLANE_DDL = """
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
"""


class SQLiteStore:
    """A WAL-mode SQLite connection with typed error translation.

    The store is a context manager. ``with SQLiteStore(path) as store:``
    opens the connection, applies the PRAGMAs, loads the sqlite-vec
    extension, creates the migration tracking table if it is missing,
    and closes the connection on exit even if the body raises.

    The store allows cross-thread use of a single connection but does
    not serialize access. ``check_same_thread=False`` is set on the
    connection because the orchestration layer dispatches coroutines to
    a worker thread and the store is passed into them unchanged. The
    underlying SQLite is built in serialized mode by default in modern
    Python, so no two threads corrupt each other; the caller is still
    responsible for not issuing overlapping writes. A caller that needs
    true concurrency opens one store per thread.
    """

    def __init__(self, db_path: Path) -> None:
        """Store the database path. The connection is opened by open().

        Args:
            db_path: Path to the SQLite file. The parent directory is
                created on open() if it does not exist.
        """
        self._db_path = Path(db_path)
        self._connection: sqlite3.Connection | None = None

    @property
    def db_path(self) -> Path:
        """The path this store is configured to open."""
        return self._db_path

    @property
    def connection(self) -> sqlite3.Connection:
        """The live SQLite connection.

        Raises:
            CodeGuardianError: With code SYS_INVARIANT_VIOLATED if the
                store has not been opened or has already been closed.
                This is a defect in the caller, not a runtime failure.
        """
        if self._connection is None:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                "SQLiteStore is not open.",
                details={"db_path": str(self._db_path)},
            )
        return self._connection

    def open(self) -> None:
        """Open the database and configure it for WAL mode.

        Creates the parent directory if needed, opens the connection,
        loads the sqlite-vec extension, applies the PRAGMAs, and
        ensures the ``_schema_migrations`` table exists. Safe to call
        only once; calling open() on an already-open store raises
        SYS_INVARIANT_VIOLATED.

        Raises:
            CodeGuardianError: With code FILE_PERMISSION_DENIED if the
                parent directory cannot be created or the database file
                cannot be opened for lack of permission. With code
                SYS_NOT_IMPLEMENTED if Python's sqlite3 was built without
                loadable extension support, or the sqlite-vec extension
                cannot be loaded. With code SYS_INTERNAL for any other
                SQLite failure during setup.
        """
        if self._connection is not None:
            raise CodeGuardianError(
                ErrorCode.SYS_INVARIANT_VIOLATED,
                "SQLiteStore is already open.",
                details={"db_path": str(self._db_path)},
            )

        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        except PermissionError as exc:
            raise CodeGuardianError(
                ErrorCode.FILE_PERMISSION_DENIED,
                f"Cannot create database directory: {self._db_path.parent}",
                details={"path": str(self._db_path.parent)},
            ) from exc
        except OSError as exc:
            raise CodeGuardianError(
                ErrorCode.SYS_INTERNAL,
                f"Cannot create database directory: {exc}",
                details={"path": str(self._db_path.parent)},
            ) from exc

        try:
            # isolation_level=None disables Python's implicit transaction
            # management. SQLite handles its own transactions in WAL
            # mode, and a Python-side transaction would hold a write
            # lock across method calls.
            self._connection = sqlite3.connect(
                str(self._db_path),
                isolation_level=None,
                check_same_thread=False,
            )
            self._connection.row_factory = sqlite3.Row
        except PermissionError as exc:
            self._connection = None
            raise CodeGuardianError(
                ErrorCode.FILE_PERMISSION_DENIED,
                f"Cannot open SQLite database: {self._db_path}",
                details={"path": str(self._db_path)},
            ) from exc
        except sqlite3.Error as exc:
            self._connection = None
            raise CodeGuardianError(
                ErrorCode.SYS_INTERNAL,
                f"Cannot open SQLite database: {exc}",
                details={"path": str(self._db_path)},
            ) from exc

        try:
            self._load_sqlite_vec()
        except CodeGuardianError:
            self.close()
            raise

        try:
            self._apply_pragmas()
        except CodeGuardianError:
            self.close()
            raise

        try:
            self._connection.execute(_SCHEMA_MIGRATIONS_DDL)
        except sqlite3.Error as exc:
            self.close()
            raise CodeGuardianError(
                ErrorCode.SYS_INTERNAL,
                f"Cannot create _schema_migrations table: {exc}",
                details={"db_path": str(self._db_path)},
            ) from exc

    def close(self) -> None:
        """Close the connection. Idempotent."""
        if self._connection is None:
            return
        with contextlib.suppress(sqlite3.Error):
            self._connection.close()
        self._connection = None

    def execute(
        self,
        sql: str,
        params: Sequence[Any] = (),
    ) -> sqlite3.Cursor:
        """Execute a single parameterized SQL statement.

        Args:
            sql: The statement. Use ``?`` placeholders for parameters.
            params: Positional parameters, passed to SQLite as-is.

        Returns:
            The cursor, so callers can read ``lastrowid`` or ``rowcount``
            when they need it.

        Raises:
            CodeGuardianError: With code SYS_INTERNAL for any SQLite
                error. The SQL statement is included in ``details`` so
                the caller can see what failed without re-reading the
                source.
        """
        try:
            return self.connection.execute(sql, params)
        except sqlite3.Error as exc:
            raise CodeGuardianError(
                ErrorCode.SYS_INTERNAL,
                f"SQLite error: {exc}",
                details={"sql": sql},
            ) from exc

    def query(
        self,
        sql: str,
        params: Sequence[Any] = (),
    ) -> list[sqlite3.Row]:
        """Execute a query and return all rows.

        Args:
            sql: The SELECT statement. Use ``?`` placeholders.
            params: Positional parameters.

        Returns:
            A list of ``sqlite3.Row`` objects. Rows can be indexed
            positionally or by column name.

        Raises:
            CodeGuardianError: With code SYS_INTERNAL for any SQLite
                error.
        """
        return list(self.execute(sql, params).fetchall())

    def execute_script(self, script: str) -> None:
        """Execute a multi-statement SQL script.

        ``executescript`` issues an implicit COMMIT before running the
        script, so any pending transaction is committed first. This is
        the correct behavior for DDL migrations, which are idempotent
        and safe to re-run.

        Args:
            script: The SQL text. May contain multiple statements
                separated by semicolons.

        Raises:
            CodeGuardianError: With code SYS_INTERNAL for any SQLite
                error. The failing statement appears in the SQLite
                error message.
        """
        try:
            self.connection.executescript(script)
        except sqlite3.Error as exc:
            raise CodeGuardianError(
                ErrorCode.SYS_INTERNAL,
                f"SQLite script error: {exc}",
            ) from exc

    def ensure_control_plane_tables(self) -> None:
        """Ensure ``activity_events``, ``pending_interrupts``, and ``idempotency_keys`` exist."""
        self.execute_script(_CONTROL_PLANE_DDL)

    def is_migration_applied(self, version: str) -> bool:
        """Return whether a migration version has been recorded.

        Args:
            version: The version string, typically the file stem of the
                migration file (``001_initial``).

        Returns:
            True if the version is present in ``_schema_migrations``.
        """
        rows = self.query(
            "SELECT 1 FROM _schema_migrations WHERE version = ? LIMIT 1",
            (version,),
        )
        return bool(rows)

    def record_migration(self, version: str, applied_at: str) -> None:
        """Record a successfully applied migration.

        Args:
            version: The version string.
            applied_at: An ISO 8601 timestamp.

        Raises:
            CodeGuardianError: With code SYS_INTERNAL if the insert
                fails. A UNIQUE constraint violation indicates the
                caller checked ``is_migration_applied`` incorrectly.
        """
        self.execute(
            "INSERT INTO _schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, applied_at),
        )

    # --- Control-plane table helpers (activity_events, pending_interrupts, idempotency_keys) ---

    def write_activity_event(
        self,
        *,
        run_id: str,
        event_id: int,
        slot: str,
        kind: str,
        summary: str,
        payload: Mapping[str, Any] | None = None,
        timestamp: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Persist an activity event idempotently and return the stored row dict."""
        self.ensure_control_plane_tables()
        if idempotency_key is not None:
            existing_key = self.query(
                """
                SELECT event_id, run_id, slot, kind, summary, payload_json, timestamp, idempotency_key
                FROM activity_events
                WHERE run_id = ? AND idempotency_key = ?
                LIMIT 1
                """,
                (run_id, idempotency_key),
            )
            if existing_key:
                return self._activity_row_to_dict(existing_key[0])

        existing_id = self.query(
            """
            SELECT event_id, run_id, slot, kind, summary, payload_json, timestamp, idempotency_key
            FROM activity_events
            WHERE run_id = ? AND event_id = ?
            LIMIT 1
            """,
            (run_id, event_id),
        )
        if existing_id:
            return self._activity_row_to_dict(existing_id[0])

        ts = timestamp or _now_iso()
        payload_json = json.dumps(dict(payload or {}), sort_keys=True, default=str)
        self.execute(
            """
            INSERT INTO activity_events (
                run_id, event_id, slot, kind, summary,
                payload_json, timestamp, idempotency_key
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                event_id,
                slot,
                kind,
                summary,
                payload_json,
                ts,
                idempotency_key,
            ),
        )
        return {
            "event_id": event_id,
            "run_id": run_id,
            "slot": slot,
            "kind": kind,
            "summary": summary,
            "payload": dict(payload or {}),
            "timestamp": ts,
            "idempotency_key": idempotency_key,
        }

    def read_activity_events(
        self,
        run_id: str,
        *,
        since_event_id: int = 0,
        kinds: Collection[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Read ordered activity events strictly after ``since_event_id``."""
        self.ensure_control_plane_tables()
        params: list[Any] = [run_id, since_event_id]
        clauses = ["run_id = ?", "event_id > ?"]
        if kinds is not None:
            kind_list = sorted(set(kinds))
            if not kind_list:
                return []
            placeholders = ", ".join("?" for _ in kind_list)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(kind_list)

        sql = (
            "SELECT event_id, run_id, slot, kind, summary, payload_json, timestamp, idempotency_key "
            f"FROM activity_events WHERE {' AND '.join(clauses)} "
            "ORDER BY event_id ASC"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)

        rows = self.query(sql, params)
        return [self._activity_row_to_dict(row) for row in rows]

    def write_pending_interrupt(
        self,
        *,
        interrupt_id: str,
        run_id: str,
        slot: str,
        kind: str = "consent",
        status: str = "pending",
        reason: str = "",
        interrupt_payload: Mapping[str, Any],
        resolution: Mapping[str, Any] | None = None,
        resolved_by: str | None = None,
        created_at: str | None = None,
        resolved_at: str | None = None,
    ) -> None:
        """Insert or update a row in ``pending_interrupts``."""
        self.ensure_control_plane_tables()
        created = created_at or _now_iso()
        interrupt_json = json.dumps(
            dict(interrupt_payload), sort_keys=True, default=str
        )
        resolution_json = (
            json.dumps(dict(resolution), sort_keys=True, default=str)
            if resolution is not None
            else None
        )
        self.execute(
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
                interrupt_id,
                run_id,
                slot,
                kind,
                status,
                reason,
                interrupt_json,
                resolution_json,
                resolved_by,
                created,
                resolved_at,
            ),
        )

    def read_pending_interrupt(
        self,
        run_id: str,
        *,
        status: str | None = "pending",
    ) -> dict[str, Any] | None:
        """Return the latest interrupt row for ``run_id`` matching ``status`` (or any if None)."""
        self.ensure_control_plane_tables()
        if status is not None:
            rows = self.query(
                """
                SELECT * FROM pending_interrupts
                WHERE run_id = ? AND status = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (run_id, status),
            )
        else:
            rows = self.query(
                """
                SELECT * FROM pending_interrupts
                WHERE run_id = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (run_id,),
            )
        if not rows:
            return None
        return self._interrupt_row_to_dict(rows[0])

    def write_idempotency_key(
        self,
        *,
        idempotency_key: str,
        operation: str,
        request_hash: str,
        response: Mapping[str, Any],
        run_id: str | None = None,
        action_id: str | None = None,
        status: str = "completed",
        created_at: str | None = None,
    ) -> None:
        """Persist an idempotency record into ``idempotency_keys``."""
        self.ensure_control_plane_tables()
        ts = created_at or _now_iso()
        response_json = json.dumps(dict(response), sort_keys=True, default=str)
        self.execute(
            """
            INSERT OR IGNORE INTO idempotency_keys (
                idempotency_key, operation, run_id, request_hash,
                action_id, status, response_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                idempotency_key,
                operation,
                run_id,
                request_hash,
                action_id,
                status,
                response_json,
                ts,
            ),
        )

    def read_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        """Look up a persisted idempotency record by key."""
        self.ensure_control_plane_tables()
        rows = self.query(
            """
            SELECT idempotency_key, operation, run_id, request_hash,
                   action_id, status, response_json, created_at
            FROM idempotency_keys
            WHERE idempotency_key = ?
            LIMIT 1
            """,
            (idempotency_key,),
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "idempotency_key": str(row["idempotency_key"]),
            "operation": str(row["operation"]),
            "run_id": str(row["run_id"]) if row["run_id"] is not None else None,
            "request_hash": str(row["request_hash"]),
            "action_id": str(row["action_id"])
            if row["action_id"] is not None
            else None,
            "status": str(row["status"]),
            "response": json.loads(str(row["response_json"])),
            "created_at": str(row["created_at"]),
        }

    @staticmethod
    def _activity_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": int(row["event_id"]),
            "run_id": str(row["run_id"]),
            "slot": str(row["slot"]),
            "kind": str(row["kind"]),
            "summary": str(row["summary"]),
            "payload": json.loads(str(row["payload_json"])),
            "timestamp": str(row["timestamp"]),
            "idempotency_key": row["idempotency_key"],
        }

    @staticmethod
    def _interrupt_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        raw_res = row["resolution_json"]
        return {
            "interrupt_id": str(row["interrupt_id"]),
            "run_id": str(row["run_id"]),
            "slot": str(row["slot"]),
            "kind": str(row["kind"]),
            "status": str(row["status"]),
            "reason": str(row["reason"]),
            "interrupt": json.loads(str(row["interrupt_json"])),
            "resolution": json.loads(str(raw_res)) if raw_res is not None else None,
            "resolved_by": str(row["resolved_by"])
            if row["resolved_by"] is not None
            else None,
            "created_at": str(row["created_at"]),
            "resolved_at": str(row["resolved_at"])
            if row["resolved_at"] is not None
            else None,
        }

    def __enter__(self) -> SQLiteStore:
        """Open the store and return it for use in a with-block."""
        self.open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the store, even if the with-block raised."""
        self.close()

    def _load_sqlite_vec(self) -> None:
        """Load the sqlite-vec extension onto the open connection."""
        connection = self.connection
        try:
            connection.enable_load_extension(True)
            sqlite_vec.load(connection)
        except AttributeError as exc:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED,
                "Python's sqlite3 was built without loadable extension support. "
                "Rebuild Python with SQLITE_OMIT_LOAD_EXTENSION undefined, "
                "or use a Python distribution that includes it.",
                details={"db_path": str(self._db_path)},
            ) from exc
        except (sqlite3.OperationalError, sqlite3.NotSupportedError) as exc:
            raise CodeGuardianError(
                ErrorCode.SYS_NOT_IMPLEMENTED,
                f"The sqlite-vec extension could not be loaded: {exc}",
                details={"db_path": str(self._db_path)},
            ) from exc
        finally:
            with contextlib.suppress(AttributeError, sqlite3.Error):
                connection.enable_load_extension(False)

    def _apply_pragmas(self) -> None:
        """Apply the PRAGMAs that configure the connection for WAL mode."""
        for pragma in _PRAGMAS:
            try:
                self.connection.execute(pragma)
            except sqlite3.Error as exc:
                raise CodeGuardianError(
                    ErrorCode.SYS_INTERNAL,
                    f"Failed to apply PRAGMA {pragma!r}: {exc}",
                    details={"db_path": str(self._db_path)},
                ) from exc

        try:
            row = self.connection.execute("PRAGMA journal_mode").fetchone()
        except sqlite3.Error as exc:
            raise CodeGuardianError(
                ErrorCode.SYS_INTERNAL,
                f"Failed to read journal_mode: {exc}",
                details={"db_path": str(self._db_path)},
            ) from exc

        actual_mode = str(row[0]).lower() if row else "unknown"
        if actual_mode != "wal":
            try:
                self.connection.execute("PRAGMA journal_mode = DELETE")
            except sqlite3.Error as exc:
                raise CodeGuardianError(
                    ErrorCode.SYS_INTERNAL,
                    f"Failed to fall back to DELETE journal mode: {exc}",
                    details={"db_path": str(self._db_path), "attempted": "wal"},
                ) from exc
