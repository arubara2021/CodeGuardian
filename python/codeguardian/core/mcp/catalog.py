"""Namespaced identity, provenance pinning, and admission for MCP tools.

Three invariants live here.

**Identity is ``server:tool``.** Two servers may both expose ``read_file``;
they are different tools with different authority. One server may not
expose the same name twice — that is a collision and is refused, not
resolved by last-write-wins. The database enforces the same rule through
``PRIMARY KEY (server_name, tool_name)``, so a future caller that forgets
the check still cannot merge them.

**A description is pinned at admission.** What the model is told about a
tool is part of the attack surface. If a server later serves different
text for the same name, the pin no longer matches: admission is revoked,
the new text re-enters quarantine, and the transition is recorded with
both hashes. This is rug-pull detection, and it is the reason a tool that
was safe yesterday is not trusted today on the strength of yesterday's
scan.

**Every decision is logged.** Admission, rejection, collision, rug pull,
and manual revocation each write a row. An operator asking "why did this
tool run" gets an answer with evidence, not a boolean.

Concurrency: the daemon owns a single SQLite writer, so read-then-write
here is safe. A future multi-writer caller must wrap ``observe`` in a
transaction; that limit is recorded rather than assumed away.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from codeguardian.core.errors import CodeGuardianError, ErrorCode
from codeguardian.core.storage.sqlite_store import SQLiteStore

from .quarantine import admission_text, scan_admission
from .types import CatalogEntry, ToolIdentity

__all__ = ["AdmissionOutcome", "ToolCatalog", "ToolObservation"]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _loads(raw: Any) -> dict[str, Any]:
    """Parse a stored JSON object, tolerating a corrupt or empty cell."""
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass(frozen=True, slots=True)
class ToolObservation:
    """One tool as a server currently reports it."""

    identity: ToolIdentity
    description: str = ""
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class AdmissionOutcome:
    """The decision for one observation, with its evidence."""

    identity: ToolIdentity
    admitted: bool
    rug_pull: bool
    reason: str
    scan_result: str
    blocking_findings: tuple[str, ...] = ()
    warning_findings: tuple[str, ...] = ()
    description_hash: str = ""
    prev_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "admitted": self.admitted,
            "rug_pull": self.rug_pull,
            "reason": self.reason,
            "scan_result": self.scan_result,
            "blocking_findings": list(self.blocking_findings),
            "warning_findings": list(self.warning_findings),
            "description_hash": self.description_hash,
            "prev_hash": self.prev_hash,
        }


class ToolCatalog:
    """Persisted tool identities, pins, and admission decisions.

    Args:
        store: An open ``SQLiteStore`` with migration 008 applied.
        strict: Promote scanner warnings to admission blocks.
    """

    def __init__(self, store: SQLiteStore, *, strict: bool = False) -> None:
        self._store = store
        self._strict = strict

    # -- servers -------------------------------------------------------

    def register_server(
        self,
        *,
        server_name: str,
        transport: str,
        endpoint: str | None,
        enabled: bool,
        declared_permissions: dict[str, Any],
        allowed_hosts: tuple[str, ...],
    ) -> None:
        """Record a configured server so admission rows have an owner."""
        if not server_name.strip():
            raise CodeGuardianError(
                ErrorCode.CONFIG_INVALID, "server_name must be non-empty"
            )
        now = _now_iso()
        self._store.execute(
            """
            INSERT INTO mcp_servers
                (server_name, transport, endpoint, enabled,
                 declared_permissions, allowed_hosts, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(server_name) DO UPDATE SET
                transport = excluded.transport,
                endpoint = excluded.endpoint,
                enabled = excluded.enabled,
                declared_permissions = excluded.declared_permissions,
                allowed_hosts = excluded.allowed_hosts,
                last_seen = excluded.last_seen
            """,
            (
                server_name,
                transport,
                endpoint,
                1 if enabled else 0,
                json.dumps(declared_permissions, sort_keys=True),
                json.dumps(sorted(allowed_hosts)),
                now,
                now,
            ),
        )

    # -- observation and admission -------------------------------------

    def observe(self, observation: ToolObservation) -> AdmissionOutcome:
        """Scan, pin, and record one reported tool.

        A changed description or schema revokes the prior admission before
        the new text is judged, so a rug pull cannot inherit yesterday's
        approval. The transition is logged with both hashes.
        """
        identity = observation.identity
        input_schema = dict(observation.input_schema or {})
        output_schema = dict(observation.output_schema or {})
        text = admission_text(
            name=identity.tool,
            description=observation.description,
            input_schema=input_schema,
            output_schema=output_schema,
        )
        verdict = scan_admission(text, strict=self._strict)
        new_hash = _hash(text)
        schema_hash = _hash(
            json.dumps(input_schema, sort_keys=True, ensure_ascii=False)
        )

        existing = self.get(identity)
        prev_hash = existing.description_hash if existing is not None else ""
        rug_pull = bool(
            existing is not None
            and existing.admitted
            and (
                existing.description_hash != new_hash
                or existing.schema_hash != schema_hash
            )
        )

        reason = verdict.reason
        if rug_pull:
            reason = (
                f"description or schema changed since admission "
                f"({prev_hash[:12]} -> {new_hash[:12]}); re-scanned. "
                f"{verdict.reason}"
            )

        outcome = AdmissionOutcome(
            identity=identity,
            admitted=verdict.accepted,
            rug_pull=rug_pull,
            reason=reason,
            scan_result=verdict.scan_result,
            blocking_findings=verdict.blocking_findings,
            warning_findings=verdict.warning_findings,
            description_hash=new_hash,
            prev_hash=prev_hash,
        )
        self._upsert(
            observation, input_schema, output_schema, new_hash, schema_hash, outcome
        )
        self._log(outcome)
        return outcome

    def observe_many(
        self, observations: tuple[ToolObservation, ...]
    ) -> tuple[AdmissionOutcome, ...]:
        """Observe a server's full tool list, refusing intra-server collisions.

        A duplicate name from one server is recorded as a refusal rather
        than raised, so one malformed tool cannot abort discovery of the
        rest. The refusal is visible in the returned outcomes and the log.
        """
        seen: set[str] = set()
        outcomes: list[AdmissionOutcome] = []
        for observation in observations:
            key = observation.identity.tool
            if key in seen:
                outcome = AdmissionOutcome(
                    identity=observation.identity,
                    admitted=False,
                    rug_pull=False,
                    reason=(
                        f"server {observation.identity.server!r} reported "
                        f"tool {key!r} more than once; identity collision refused"
                    ),
                    scan_result="block",
                    blocking_findings=("identity_collision",),
                )
                self._log(outcome)
                outcomes.append(outcome)
                continue
            seen.add(key)
            outcomes.append(self.observe(observation))
        return tuple(outcomes)

    def prune_server(
        self, server_name: str, reported: tuple[str, ...]
    ) -> tuple[str, ...]:
        """Revoke admission for tools the server no longer reports.

        A tool that disappears and later returns must not resume with its
        old approval; withdrawal is treated as a change of trust.
        """
        keep = set(reported)
        stale = [
            entry.identity.tool
            for entry in self.list_server(server_name)
            if entry.admitted and entry.identity.tool not in keep
        ]
        for tool in stale:
            self.revoke(
                ToolIdentity(server_name, tool),
                reason="server no longer reports this tool",
            )
        return tuple(sorted(stale))

    # -- reads ---------------------------------------------------------

    def get(self, identity: ToolIdentity) -> CatalogEntry | None:
        """Return one catalog entry, or ``None`` when never observed."""
        rows = self._store.query(
            "SELECT * FROM mcp_tool_catalog "
            "WHERE server_name = ? AND tool_name = ? LIMIT 1",
            (identity.server, identity.tool),
        )
        return self._entry(rows[0]) if rows else None

    def list_server(self, server_name: str) -> tuple[CatalogEntry, ...]:
        """Return every entry for one server, admitted or not."""
        rows = self._store.query(
            "SELECT * FROM mcp_tool_catalog WHERE server_name = ? ORDER BY tool_name",
            (server_name,),
        )
        return tuple(self._entry(row) for row in rows)

    def list_admitted(self, server_name: str | None = None) -> tuple[CatalogEntry, ...]:
        """Return only admitted entries — the pool selection may offer."""
        if server_name is None:
            rows = self._store.query(
                "SELECT * FROM mcp_tool_catalog WHERE admitted = 1 "
                "ORDER BY server_name, tool_name"
            )
        else:
            rows = self._store.query(
                "SELECT * FROM mcp_tool_catalog "
                "WHERE admitted = 1 AND server_name = ? ORDER BY tool_name",
                (server_name,),
            )
        return tuple(self._entry(row) for row in rows)

    def admission_log(
        self, identity: ToolIdentity | None = None, *, limit: int = 100
    ) -> tuple[dict[str, Any], ...]:
        """Return recorded decisions, newest first."""
        bounded = max(1, min(int(limit), 1000))
        if identity is None:
            rows = self._store.query(
                "SELECT * FROM mcp_tool_admission_log "
                "ORDER BY attempted_at DESC, log_id DESC LIMIT ?",
                (bounded,),
            )
        else:
            rows = self._store.query(
                "SELECT * FROM mcp_tool_admission_log "
                "WHERE server_name = ? AND tool_name = ? "
                "ORDER BY attempted_at DESC, log_id DESC LIMIT ?",
                (identity.server, identity.tool, bounded),
            )
        return tuple(dict(row) for row in rows)

    # -- writes --------------------------------------------------------

    def revoke(self, identity: ToolIdentity, *, reason: str) -> bool:
        """Withdraw admission for one tool and log the withdrawal."""
        existing = self.get(identity)
        if existing is None:
            return False
        self._store.execute(
            "UPDATE mcp_tool_catalog "
            "SET admitted = 0, scan_reason = ?, last_seen = ? "
            "WHERE server_name = ? AND tool_name = ?",
            (reason, _now_iso(), identity.server, identity.tool),
        )
        self._log(
            AdmissionOutcome(
                identity=identity,
                admitted=False,
                rug_pull=False,
                reason=reason,
                scan_result="block",
                blocking_findings=("revoked",),
                description_hash=existing.description_hash,
                prev_hash=existing.description_hash,
            )
        )
        return True

    def _upsert(
        self,
        observation: ToolObservation,
        input_schema: dict[str, Any],
        output_schema: dict[str, Any],
        description_hash: str,
        schema_hash: str,
        outcome: AdmissionOutcome,
    ) -> None:
        now = _now_iso()
        self._store.execute(
            """
            INSERT INTO mcp_tool_catalog
                (server_name, tool_name, description, input_schema,
                 output_schema, description_hash, schema_hash, admitted,
                 scan_result, scan_reason, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(server_name, tool_name) DO UPDATE SET
                description = excluded.description,
                input_schema = excluded.input_schema,
                output_schema = excluded.output_schema,
                description_hash = excluded.description_hash,
                schema_hash = excluded.schema_hash,
                admitted = excluded.admitted,
                scan_result = excluded.scan_result,
                scan_reason = excluded.scan_reason,
                last_seen = excluded.last_seen
            """,
            (
                observation.identity.server,
                observation.identity.tool,
                observation.description,
                json.dumps(input_schema, sort_keys=True, ensure_ascii=False),
                json.dumps(output_schema, sort_keys=True, ensure_ascii=False),
                description_hash,
                schema_hash,
                1 if outcome.admitted else 0,
                outcome.scan_result,
                outcome.reason,
                now,
                now,
            ),
        )

    def _log(self, outcome: AdmissionOutcome) -> None:
        self._store.execute(
            """
            INSERT INTO mcp_tool_admission_log
                (server_name, tool_name, admitted, scan_result, reason,
                 blocking_findings, warning_findings, description_hash,
                 prev_hash, rug_pull, attempted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                outcome.identity.server,
                outcome.identity.tool,
                1 if outcome.admitted else 0,
                outcome.scan_result,
                outcome.reason,
                json.dumps(list(outcome.blocking_findings)),
                json.dumps(list(outcome.warning_findings)),
                outcome.description_hash,
                outcome.prev_hash,
                1 if outcome.rug_pull else 0,
                _now_iso(),
            ),
        )

    @staticmethod
    def _entry(row: Any) -> CatalogEntry:
        return CatalogEntry(
            identity=ToolIdentity(str(row["server_name"]), str(row["tool_name"])),
            description=str(row["description"] or ""),
            input_schema=_loads(row["input_schema"]),
            output_schema=_loads(row["output_schema"]),
            description_hash=str(row["description_hash"]),
            schema_hash=str(row["schema_hash"]),
            admitted=bool(row["admitted"]),
            scan_reason=str(row["scan_reason"] or ""),
            first_seen=str(row["first_seen"]),
            last_seen=str(row["last_seen"]),
        )


def _hash(text: str) -> str:
    from .types import description_digest

    return description_digest(text)
