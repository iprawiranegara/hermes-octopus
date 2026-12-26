"""Private plugin-data SQLite WAL store for Hermes Octopus.

Pure Python standard library (zero imports from Hermes core).
Stores all team, reservation, member, session-lineage, message, delivery,
campaign-writer, campaign-receipt, and redacted audit state in an isolated
profile-owned SQLite database (mode 0700 dir / 0600 file), completely separate
from Hermes's state.db and any Campaign Manager database.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Union


SCHEMA_VERSION = 3


def is_pid_alive(pid: int) -> bool:
    """Treat a positive PID as live unless the OS can establish otherwise."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    # Signal zero is a nondestructive liveness probe only on POSIX.
    if pid == os.getpid() or os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS teams (
    team_id TEXT PRIMARY KEY,
    profile_name TEXT NOT NULL DEFAULT '',
    owner_session_id TEXT NOT NULL,
    owner_session_key TEXT NOT NULL DEFAULT '',
    owner_pid INTEGER NOT NULL DEFAULT 0,
    conversation_id TEXT NOT NULL DEFAULT '',
    scope_revision INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'open',
    activation_mode TEXT NOT NULL DEFAULT 'explicit',
    objective TEXT NOT NULL DEFAULT '',
    campaign_id TEXT NOT NULL DEFAULT '',
    secretary_member_id TEXT NOT NULL DEFAULT '',
    suspension_reason TEXT NOT NULL DEFAULT '',
    owner_lineage_json TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS reservations (
    reservation_label TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    purpose TEXT NOT NULL,
    write_scope_json TEXT NOT NULL DEFAULT '[]',
    expected_route_json TEXT,
    role_kind TEXT NOT NULL DEFAULT 'worker',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'reserved',
    candidate_child_session_id TEXT,
    candidate_child_subagent_id TEXT,
    candidate_parent_turn_id TEXT,
    candidate_started_at REAL,
    FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE TABLE IF NOT EXISTS members (
    member_id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    purpose TEXT NOT NULL,
    write_scope_json TEXT NOT NULL DEFAULT '[]',
    role_kind TEXT NOT NULL DEFAULT 'worker',
    reservation_label TEXT NOT NULL,
    assignment_revision INTEGER NOT NULL DEFAULT 1,
    expected_route_json TEXT,
    verified_route_json TEXT,
    child_subagent_id TEXT,
    child_session_id TEXT,
    session_lineage_json TEXT NOT NULL DEFAULT '[]',
    execution_generation INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'reserved',
    pending_continue_authorized INTEGER NOT NULL DEFAULT 0,
    pending_continue_turn_id TEXT,
    pending_continue_child_session_id TEXT,
    last_stop_generation INTEGER NOT NULL DEFAULT 0,
    suspension_reason TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE INDEX IF NOT EXISTS idx_members_team ON members(team_id);
CREATE INDEX IF NOT EXISTS idx_members_child_session ON members(child_session_id);
CREATE INDEX IF NOT EXISTS idx_members_child_subagent ON members(child_subagent_id);

CREATE TABLE IF NOT EXISTS session_index (
    session_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    msg_id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_alias TEXT NOT NULL,
    sender_revision INTEGER NOT NULL,
    recipient_id TEXT NOT NULL,
    recipient_alias TEXT NOT NULL,
    recipient_revision INTEGER NOT NULL,
    recipient_seq INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    reply_to TEXT,
    reply_depth INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    delivery_state TEXT NOT NULL DEFAULT 'queued',
    disposition TEXT NOT NULL DEFAULT 'open',
    attempts INTEGER NOT NULL DEFAULT 0,
    presented_count INTEGER NOT NULL DEFAULT 0,
    lease_until REAL NOT NULL DEFAULT 0.0,
    offered_api_request_id TEXT,
    offered_generation INTEGER NOT NULL DEFAULT 0,
    offered_api_mode TEXT NOT NULL DEFAULT '',
    acknowledged_at REAL,
    answered_by_msg_id TEXT,
    body_purged INTEGER NOT NULL DEFAULT 0,
    UNIQUE(team_id, sender_id, request_id),
    UNIQUE(recipient_id, recipient_seq),
    FOREIGN KEY (team_id) REFERENCES teams(team_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages(recipient_id, recipient_seq);
CREATE INDEX IF NOT EXISTS idx_messages_team ON messages(team_id);

CREATE TABLE IF NOT EXISTS campaign_writers (
    campaign_id TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    secretary_member_id TEXT NOT NULL,
    secretary_alias TEXT NOT NULL DEFAULT '',
    secretary_session_id TEXT NOT NULL DEFAULT '',
    secretary_generation INTEGER NOT NULL DEFAULT 0,
    binding_token TEXT NOT NULL DEFAULT '',
    actor_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    preflight_verified INTEGER NOT NULL DEFAULT 0,
    last_verified_version INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    suspension_reason TEXT NOT NULL DEFAULT '',
    handoff_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS campaign_receipts_index (
    receipt_id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL,
    team_id TEXT NOT NULL,
    package_id TEXT NOT NULL,
    producer_member_id TEXT NOT NULL,
    producer_alias TEXT NOT NULL,
    recorder_member_id TEXT NOT NULL,
    recorder_alias TEXT NOT NULL,
    expected_version INTEGER NOT NULL DEFAULT 0,
    recorded_version INTEGER,
    status TEXT NOT NULL DEFAULT 'pending_evidence',
    artifact_refs_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    version_refresh_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_campaign_receipts_campaign ON campaign_receipts_index(campaign_id, package_id);

CREATE TABLE IF NOT EXISTS campaign_session_checks (
    session_id TEXT NOT NULL,
    execution_generation INTEGER NOT NULL,
    campaign_id TEXT NOT NULL,
    bound_ok INTEGER NOT NULL DEFAULT 0,
    observed_actor_id TEXT NOT NULL DEFAULT '',
    observed_run_id TEXT NOT NULL DEFAULT '',
    bound_version INTEGER NOT NULL DEFAULT 0,
    preflight_ok INTEGER NOT NULL DEFAULT 0,
    preflight_version INTEGER NOT NULL DEFAULT 0,
    last_observed_version INTEGER NOT NULL DEFAULT 0,
    stale_version_conflicts INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_id, execution_generation, campaign_id)
);

CREATE TABLE IF NOT EXISTS coordination (
    team_id TEXT PRIMARY KEY REFERENCES teams(team_id),
    dormant INTEGER NOT NULL DEFAULT 0,
    recovery TEXT NOT NULL DEFAULT '',
    bound_parent TEXT NOT NULL DEFAULT '',
    writer_fault TEXT NOT NULL DEFAULT '',
    notice TEXT NOT NULL DEFAULT '',
    wake_state TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    seen TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS decisions (
    msg_id TEXT PRIMARY KEY REFERENCES messages(msg_id),
    decision TEXT NOT NULL, reason TEXT NOT NULL, assignee TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    event TEXT NOT NULL,
    team_id TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '{}'
);
"""


class StoreUnavailableError(RuntimeError):
    """Raised when the private SQLite store is locked, closed, or unwritable."""


def _ensure_private_path(db_path: Path, *, explicit_path: bool = False) -> None:
    parent = db_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    # Never chmod an explicit user-configured parent directory (e.g. $HOME or /tmp); only harden
    # the plugin-owned default plugin-data/hermes-octopus directory.
    if not explicit_path:
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o700)


def _harden_file_permissions(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            with contextlib.suppress(OSError):
                os.chmod(p, 0o600)


class OctopusStore:
    """Thread-safe private SQLite WAL store for Hermes Octopus state."""

    def __init__(
        self,
        db_path: Union[str, Path] = ":memory:",
        *,
        clock: Callable[[], float] = time.time,
        busy_timeout_ms: int = 5000,
        explicit_path: bool = False,
    ) -> None:
        self._clock = clock
        self._busy_timeout_ms = max(1, int(busy_timeout_ms))
        self._lock = threading.RLock()
        self._closed = False
        self._is_memory = str(db_path) == ":memory:"
        self._explicit_path = bool(explicit_path)
        self._write_epoch_cache: int = 1
        self.db_path = Path(db_path) if not self._is_memory else Path(":memory:")

        if not self._is_memory:
            try:
                _ensure_private_path(self.db_path, explicit_path=self._explicit_path)
            except OSError as exc:
                raise StoreUnavailableError(f"cannot create private store directory: {exc}") from exc

        try:
            self._conn = sqlite3.connect(
                ":memory:" if self._is_memory else str(self.db_path),
                timeout=self._busy_timeout_ms / 1000.0,
                isolation_level=None,
                check_same_thread=False,
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
            self._conn.execute("PRAGMA foreign_keys = ON")
            if not self._is_memory:
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = FULL")
            self._init_schema()
            if not self._is_memory:
                _harden_file_permissions(self.db_path)
        except sqlite3.Error as exc:
            raise StoreUnavailableError(f"SQLite store initialization failed: {exc}") from exc

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA_SQL)
            # Backwards-compatible column migrations for pre-v3 databases
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(teams)").fetchall()}
            if "owner_pid" not in cols:
                self._conn.execute("ALTER TABLE teams ADD COLUMN owner_pid INTEGER NOT NULL DEFAULT 0")
            chk_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(campaign_session_checks)").fetchall()}
            if "stale_version_conflicts" not in chk_cols:
                self._conn.execute(
                    "ALTER TABLE campaign_session_checks ADD COLUMN stale_version_conflicts INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('write_epoch', '1')"
            )
            self._write_epoch_cache = self.get_write_epoch(self._conn)

    @property
    def current_write_epoch(self) -> int:
        return self._write_epoch_cache

    def get_write_epoch(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT value FROM meta WHERE key = 'write_epoch'").fetchone()
        val = int(row["value"]) if row is not None else 0
        self._write_epoch_cache = val
        return val

    def _bump_write_epoch(self, conn: sqlite3.Connection) -> int:
        cur = self.get_write_epoch(conn) + 1
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('write_epoch', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(cur),),
        )
        self._write_epoch_cache = cur
        return cur

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                with contextlib.suppress(Exception):
                    self._conn.close()

    def _require_open(self) -> sqlite3.Connection:
        if self._closed:
            raise StoreUnavailableError("OctopusStore is closed")
        return self._conn

    @contextlib.contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._require_open()
            try:
                yield conn
            except sqlite3.Error as exc:
                raise StoreUnavailableError(f"SQLite read error: {exc}") from exc

    @contextlib.contextmanager
    def write_tx(
        self,
        *,
        bump_epoch: bool = True,
        on_commit: Optional[Callable[[int], None]] = None,
        on_rollback: Optional[Callable[[], None]] = None,
    ) -> Iterator[sqlite3.Connection]:
        """Serialize writes in-process via RLock and across connections via BEGIN IMMEDIATE.

        Bumps meta.write_epoch ONLY when SQLite rows actually changed, preventing
        no-op transactions from forcing cross-cache reloads or disk syncs.
        Runs on_commit(epoch) / on_rollback() while still holding self._lock.
        """
        with self._lock:
            conn = self._require_open()
            nested = conn.in_transaction
            changes_before = conn.total_changes
            try:
                if not nested:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if not nested:
                    if bump_epoch and conn.total_changes > changes_before:
                        committed_epoch = self._bump_write_epoch(conn)
                    else:
                        committed_epoch = self._write_epoch_cache
                    conn.execute("COMMIT")
                    if on_commit is not None:
                        on_commit(committed_epoch)
            except StoreUnavailableError:
                if not nested:
                    if conn.in_transaction:
                        with contextlib.suppress(Exception):
                            conn.execute("ROLLBACK")
                    if on_rollback is not None:
                        on_rollback()
                raise
            except sqlite3.Error as exc:
                if not nested:
                    if conn.in_transaction:
                        with contextlib.suppress(Exception):
                            conn.execute("ROLLBACK")
                    if on_rollback is not None:
                        on_rollback()
                raise StoreUnavailableError(f"SQLite write error: {exc}") from exc
            except BaseException:
                if not nested:
                    if conn.in_transaction:
                        with contextlib.suppress(Exception):
                            conn.execute("ROLLBACK")
                    if on_rollback is not None:
                        on_rollback()
                raise

    # ------------------------------------------------------------------
    # Redacted audit log helper
    # ------------------------------------------------------------------

    def record_audit(self, event: str, team_id: str = "", **details: Any) -> None:
        with self.write_tx(bump_epoch=False) as conn:
            conn.execute(
                "INSERT INTO audit_log(ts, event, team_id, details_json) VALUES (?, ?, ?, ?)",
                (self._clock(), str(event), str(team_id or ""), json.dumps(details, ensure_ascii=False, default=str)),
            )

    def list_audit_events(self, limit: int = 500) -> list[dict[str, Any]]:
        with self.read_tx() as conn:
            rows = conn.execute(
                "SELECT ts, event, team_id, details_json FROM audit_log ORDER BY id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = json.loads(r["details_json"]) if r["details_json"] else {}
                out.append({"ts": r["ts"], "event": r["event"], "team_id": r["team_id"], **d})
            return out

    # ------------------------------------------------------------------
    # Team & session-index persistence helpers
    # ------------------------------------------------------------------

    def upsert_team(self, conn: sqlite3.Connection, row: dict[str, Any]) -> None:
        row_with_pid = dict(row)
        row_with_pid.setdefault("owner_pid", 0)
        conn.execute(
            """
            INSERT INTO teams (
                team_id, profile_name, owner_session_id, owner_session_key, owner_pid,
                conversation_id, scope_revision, status, activation_mode,
                objective, campaign_id, secretary_member_id, suspension_reason,
                owner_lineage_json, created_at, updated_at
            ) VALUES (
                :team_id, :profile_name, :owner_session_id, :owner_session_key, :owner_pid,
                :conversation_id, :scope_revision, :status, :activation_mode,
                :objective, :campaign_id, :secretary_member_id, :suspension_reason,
                :owner_lineage_json, :created_at, :updated_at
            )
            ON CONFLICT(team_id) DO UPDATE SET
                profile_name=excluded.profile_name,
                owner_session_id=excluded.owner_session_id,
                owner_session_key=excluded.owner_session_key,
                owner_pid=excluded.owner_pid,
                conversation_id=excluded.conversation_id,
                scope_revision=excluded.scope_revision,
                status=excluded.status,
                activation_mode=excluded.activation_mode,
                objective=excluded.objective,
                campaign_id=excluded.campaign_id,
                secretary_member_id=excluded.secretary_member_id,
                suspension_reason=excluded.suspension_reason,
                owner_lineage_json=excluded.owner_lineage_json,
                updated_at=excluded.updated_at
            """,
            row_with_pid,
        )

    def upsert_reservation(self, conn: sqlite3.Connection, row: dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT INTO reservations (
                reservation_label, team_id, member_id, alias, normalized_alias,
                purpose, write_scope_json, expected_route_json, role_kind,
                created_at, expires_at, status, candidate_child_session_id,
                candidate_child_subagent_id, candidate_parent_turn_id, candidate_started_at
            ) VALUES (
                :reservation_label, :team_id, :member_id, :alias, :normalized_alias,
                :purpose, :write_scope_json, :expected_route_json, :role_kind,
                :created_at, :expires_at, :status, :candidate_child_session_id,
                :candidate_child_subagent_id, :candidate_parent_turn_id, :candidate_started_at
            )
            ON CONFLICT(reservation_label) DO UPDATE SET
                purpose=excluded.purpose,
                write_scope_json=excluded.write_scope_json,
                expected_route_json=excluded.expected_route_json,
                role_kind=excluded.role_kind,
                expires_at=excluded.expires_at,
                status=excluded.status,
                candidate_child_session_id=excluded.candidate_child_session_id,
                candidate_child_subagent_id=excluded.candidate_child_subagent_id,
                candidate_parent_turn_id=excluded.candidate_parent_turn_id,
                candidate_started_at=excluded.candidate_started_at
            """,
            row,
        )

    def upsert_member(self, conn: sqlite3.Connection, row: dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT INTO members (
                member_id, team_id, alias, normalized_alias, purpose,
                write_scope_json, role_kind, reservation_label, assignment_revision,
                expected_route_json, verified_route_json, child_subagent_id,
                child_session_id, session_lineage_json, execution_generation,
                status, pending_continue_authorized, pending_continue_turn_id,
                pending_continue_child_session_id, last_stop_generation,
                suspension_reason, updated_at
            ) VALUES (
                :member_id, :team_id, :alias, :normalized_alias, :purpose,
                :write_scope_json, :role_kind, :reservation_label, :assignment_revision,
                :expected_route_json, :verified_route_json, :child_subagent_id,
                :child_session_id, :session_lineage_json, :execution_generation,
                :status, :pending_continue_authorized, :pending_continue_turn_id,
                :pending_continue_child_session_id, :last_stop_generation,
                :suspension_reason, :updated_at
            )
            ON CONFLICT(member_id) DO UPDATE SET
                purpose=excluded.purpose,
                write_scope_json=excluded.write_scope_json,
                role_kind=excluded.role_kind,
                assignment_revision=excluded.assignment_revision,
                expected_route_json=excluded.expected_route_json,
                verified_route_json=excluded.verified_route_json,
                child_subagent_id=excluded.child_subagent_id,
                child_session_id=excluded.child_session_id,
                session_lineage_json=excluded.session_lineage_json,
                execution_generation=excluded.execution_generation,
                status=excluded.status,
                pending_continue_authorized=excluded.pending_continue_authorized,
                pending_continue_turn_id=excluded.pending_continue_turn_id,
                pending_continue_child_session_id=excluded.pending_continue_child_session_id,
                last_stop_generation=excluded.last_stop_generation,
                suspension_reason=excluded.suspension_reason,
                updated_at=excluded.updated_at
            """,
            row,
        )

    def set_session_index(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        kind: str,
        entity_id: str,
        generation: int = 0,
    ) -> None:
        conn.execute(
            """
            INSERT INTO session_index(session_id, kind, entity_id, generation, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                kind=excluded.kind,
                entity_id=excluded.entity_id,
                generation=excluded.generation,
                updated_at=excluded.updated_at
            """,
            (session_id, kind, entity_id, int(generation), self._clock()),
        )

    def clear_all(self) -> None:
        with self.write_tx() as conn:
            for tbl in (
                "coordination",
                "decisions",
                "audit_log",
                "campaign_receipts_index",
                "campaign_session_checks",
                "campaign_writers",
                "messages",
                "session_index",
                "members",
                "reservations",
                "teams",
            ):
                conn.execute(f"DELETE FROM {tbl}")
