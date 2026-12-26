"""Team formation, caller authority, provisional-to-admitted binding, compaction lineage, and SQLite durability.

Zero imports from Hermes core. Thread-safe and process-durable via OctopusStore (private SQLite WAL).
"""

from __future__ import annotations

import contextlib
import json
import os
import posixpath
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

from . import coordination as coord
from .store import OctopusStore, StoreUnavailableError, is_pid_alive


LABEL_RE = re.compile(r"\[octopus:([a-zA-Z0-9_-]{4,64})\]")
ALIAS_VALID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,47}$")
VALID_ACTIVATION_MODES = frozenset({"explicit", "persistent", "runtime"})
VALID_ROLE_KINDS = frozenset({"worker", "secretary"})
EXPLICIT_FINALIZE_CLOSE_REASONS = frozenset({
    "new_session",
    "session_reset",
    "reset",
    "delete",
    "deleted",
    "session_switch",
    "tui_close",
    "user_close",
    "explicit_close",
})


def normalize_alias(alias: Any) -> str:
    if not isinstance(alias, str):
        return ""
    collapsed = re.sub(r"\s+", " ", alias.strip())
    return collapsed.casefold()


def normalize_write_path(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned).lstrip("./")
    if norm in ("", "."):
        return "."
    return norm


def paths_overlap(a: str, b: str) -> bool:
    na, nb = normalize_write_path(a), normalize_write_path(b)
    if not na or not nb:
        return False
    if na == "." or nb == "." or na == nb:
        return True
    return na.startswith(nb + "/") or nb.startswith(na + "/")


@dataclass
class TeamRecord:
    team_id: str
    owner_session_id: str
    owner_session_key: str = ""
    owner_pid: int = 0
    profile_name: str = ""
    conversation_id: str = ""
    scope_revision: int = 1
    status: str = "open"  # open | suspended | closed
    activation_mode: str = "explicit"  # explicit | persistent | runtime
    objective: str = ""
    campaign_id: str = ""
    secretary_member_id: str = ""
    suspension_reason: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    owner_session_lineage: set[str] = field(default_factory=set)

    def to_db_row(self, now: float) -> dict[str, Any]:
        return {
            "team_id": self.team_id,
            "profile_name": self.profile_name,
            "owner_session_id": self.owner_session_id,
            "owner_session_key": self.owner_session_key,
            "owner_pid": int(self.owner_pid or 0),
            "conversation_id": self.conversation_id,
            "scope_revision": self.scope_revision,
            "status": self.status,
            "activation_mode": self.activation_mode,
            "objective": self.objective,
            "campaign_id": self.campaign_id,
            "secretary_member_id": self.secretary_member_id,
            "suspension_reason": self.suspension_reason,
            "owner_lineage_json": json.dumps(sorted(self.owner_session_lineage)),
            "created_at": self.created_at,
            "updated_at": now,
        }


@dataclass
class ReservationRecord:
    reservation_label: str
    team_id: str
    member_id: str
    alias: str
    normalized_alias: str
    purpose: str
    write_scope: list[str]
    expected_route: Optional[dict[str, Any]]
    created_at: float
    expires_at: float
    role_kind: str = "worker"
    status: str = "reserved"  # reserved | starting | bound | revoked | expired
    candidate_child_session_id: Optional[str] = None
    candidate_child_subagent_id: Optional[str] = None
    candidate_parent_turn_id: Optional[str] = None
    candidate_started_at: Optional[float] = None

    def to_db_row(self) -> dict[str, Any]:
        return {
            "reservation_label": self.reservation_label,
            "team_id": self.team_id,
            "member_id": self.member_id,
            "alias": self.alias,
            "normalized_alias": self.normalized_alias,
            "purpose": self.purpose,
            "write_scope_json": json.dumps(self.write_scope, ensure_ascii=False),
            "expected_route_json": json.dumps(self.expected_route, ensure_ascii=False) if self.expected_route is not None else None,
            "role_kind": self.role_kind,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "status": self.status,
            "candidate_child_session_id": self.candidate_child_session_id,
            "candidate_child_subagent_id": self.candidate_child_subagent_id,
            "candidate_parent_turn_id": self.candidate_parent_turn_id,
            "candidate_started_at": self.candidate_started_at,
        }


@dataclass
class MemberRecord:
    member_id: str
    team_id: str
    alias: str
    normalized_alias: str
    purpose: str
    write_scope: list[str]
    reservation_label: str
    role_kind: str = "worker"  # worker | secretary
    assignment_revision: int = 1
    expected_route: Optional[dict[str, Any]] = None
    verified_route: Optional[dict[str, Any]] = None
    child_subagent_id: Optional[str] = None
    child_session_id: Optional[str] = None
    session_lineage: set[str] = field(default_factory=set)
    execution_generation: int = 0
    status: str = "reserved"  # reserved | starting | running | finished | suspended | retired | revoked
    pending_continue_authorized: bool = False
    pending_continue_turn_id: Optional[str] = None
    pending_continue_child_session_id: Optional[str] = None
    last_stop_generation: int = 0
    suspension_reason: str = ""
    updated_at: float = 0.0

    def to_db_row(self, now: float) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "team_id": self.team_id,
            "alias": self.alias,
            "normalized_alias": self.normalized_alias,
            "purpose": self.purpose,
            "write_scope_json": json.dumps(self.write_scope, ensure_ascii=False),
            "role_kind": self.role_kind,
            "reservation_label": self.reservation_label,
            "assignment_revision": self.assignment_revision,
            "expected_route_json": json.dumps(self.expected_route, ensure_ascii=False) if self.expected_route is not None else None,
            "verified_route_json": json.dumps(self.verified_route, ensure_ascii=False) if self.verified_route is not None else None,
            "child_subagent_id": self.child_subagent_id,
            "child_session_id": self.child_session_id,
            "session_lineage_json": json.dumps(sorted(self.session_lineage)),
            "execution_generation": self.execution_generation,
            "status": self.status,
            "pending_continue_authorized": 1 if self.pending_continue_authorized else 0,
            "pending_continue_turn_id": self.pending_continue_turn_id,
            "pending_continue_child_session_id": self.pending_continue_child_session_id,
            "last_stop_generation": self.last_stop_generation,
            "suspension_reason": self.suspension_reason,
            "updated_at": now,
        }


class TeamRegistry:
    """Authoritative SQLite-backed team, reservation, member, and lineage state machine."""

    def __init__(
        self,
        *,
        store: Optional[OctopusStore] = None,
        clock: Callable[[], float] = time.time,
        reservation_ttl_seconds: float = 300.0,
    ) -> None:
        if not isinstance(reservation_ttl_seconds, (int, float)) or reservation_ttl_seconds <= 0:
            raise ValueError("reservation_ttl_seconds must be a positive finite number")
        self._clock = clock
        self._reservation_ttl = float(reservation_ttl_seconds)
        self._store = store if store is not None else OctopusStore(":memory:", clock=clock)
        self._lock = self._store.lock

        self._teams: dict[str, TeamRecord] = {}
        self._owner_to_team: dict[str, str] = {}
        self._owner_key_to_team: dict[str, str] = {}
        self._retired_owner_sessions: dict[str, str] = {}

        self._reservations: dict[str, ReservationRecord] = {}
        self._members: dict[str, MemberRecord] = {}
        self._team_members: dict[str, list[str]] = {}
        self._session_to_member: dict[str, str] = {}
        self._retired_child_sessions: dict[str, str] = {}
        self._campaign_scoped_children: dict[str, str] = {}
        self._subagent_to_member: dict[str, str] = {}
        self._loaded_epoch: int = -1
        self.audit_events: list[dict[str, Any]] = []

        self._load_from_store()
        # A live second process (hermes plugins doctor, hermes chat, CLI) NEVER suspends a live gateway's workers.
        self.reconcile_dead_process_members()

    @property
    def store(self) -> OctopusStore:
        return self._store

    def _load_from_store(self) -> None:
        with self._store.read_tx() as conn:
            self._load_from_conn(conn)

    def _sync_if_stale_unlocked(self, conn: Any) -> None:
        epoch = self._store.get_write_epoch(conn)
        if epoch != self._loaded_epoch:
            self._load_from_conn(conn)

    def _set_loaded_epoch(self, epoch: int) -> None:
        self._loaded_epoch = epoch

    def _invalidate_loaded_epoch(self) -> None:
        self._loaded_epoch = -1

    @contextlib.contextmanager
    def _write_tx(self) -> Iterator[Any]:
        """Acquire store write_tx, reload if stale, and update/invalidate _loaded_epoch under self._lock."""
        with self._store.write_tx(
            on_commit=self._set_loaded_epoch,
            on_rollback=self._invalidate_loaded_epoch,
        ) as conn:
            self._sync_if_stale_unlocked(conn)
            yield conn

    def sync_from_store(self) -> None:
        with self._store.read_tx() as conn:
            self._sync_if_stale_unlocked(conn)

    def _load_from_conn(self, conn: Any) -> None:
        self._teams.clear()
        self._owner_to_team.clear()
        self._owner_key_to_team.clear()
        self._retired_owner_sessions.clear()
        self._reservations.clear()
        self._members.clear()
        self._team_members.clear()
        self._session_to_member.clear()
        self._retired_child_sessions.clear()
        self._campaign_scoped_children.clear()
        self._subagent_to_member.clear()

        for r in conn.execute("SELECT * FROM teams ORDER BY created_at ASC").fetchall():
            team = TeamRecord(
                team_id=r["team_id"],
                owner_session_id=r["owner_session_id"],
                owner_session_key=r["owner_session_key"] or "",
                owner_pid=int(r["owner_pid"] or 0),
                profile_name=r["profile_name"] or "",
                conversation_id=r["conversation_id"] or "",
                scope_revision=int(r["scope_revision"]),
                status=r["status"],
                activation_mode=r["activation_mode"] or "explicit",
                objective=r["objective"] or "",
                campaign_id=r["campaign_id"] or "",
                secretary_member_id=r["secretary_member_id"] or "",
                suspension_reason=r["suspension_reason"] or "",
                created_at=float(r["created_at"]),
                updated_at=float(r["updated_at"]),
                owner_session_lineage=set(json.loads(r["owner_lineage_json"] or "[]")),
            )
            self._teams[team.team_id] = team
            self._team_members[team.team_id] = []
            if team.status in ("open", "suspended"):
                self._owner_to_team[team.owner_session_id] = team.team_id
                if team.owner_session_key:
                    self._owner_key_to_team[team.owner_session_key] = team.team_id
            for old_sid in team.owner_session_lineage:
                self._retired_owner_sessions[old_sid] = team.team_id

        for r in conn.execute("SELECT * FROM reservations").fetchall():
            res = ReservationRecord(
                reservation_label=r["reservation_label"],
                team_id=r["team_id"],
                member_id=r["member_id"],
                alias=r["alias"],
                normalized_alias=r["normalized_alias"],
                purpose=r["purpose"],
                write_scope=json.loads(r["write_scope_json"] or "[]"),
                expected_route=json.loads(r["expected_route_json"]) if r["expected_route_json"] else None,
                role_kind=r["role_kind"] or "worker",
                created_at=float(r["created_at"]),
                expires_at=float(r["expires_at"]),
                status=r["status"],
                candidate_child_session_id=r["candidate_child_session_id"],
                candidate_child_subagent_id=r["candidate_child_subagent_id"],
                candidate_parent_turn_id=r["candidate_parent_turn_id"],
                candidate_started_at=r["candidate_started_at"],
            )
            self._reservations[res.reservation_label] = res

        for r in conn.execute("SELECT * FROM members ORDER BY rowid ASC").fetchall():
            m = MemberRecord(
                member_id=r["member_id"],
                team_id=r["team_id"],
                alias=r["alias"],
                normalized_alias=r["normalized_alias"],
                purpose=r["purpose"],
                write_scope=json.loads(r["write_scope_json"] or "[]"),
                role_kind=r["role_kind"] or "worker",
                reservation_label=r["reservation_label"],
                assignment_revision=int(r["assignment_revision"]),
                expected_route=json.loads(r["expected_route_json"]) if r["expected_route_json"] else None,
                verified_route=json.loads(r["verified_route_json"]) if r["verified_route_json"] else None,
                child_subagent_id=r["child_subagent_id"],
                child_session_id=r["child_session_id"],
                session_lineage=set(json.loads(r["session_lineage_json"] or "[]")),
                execution_generation=int(r["execution_generation"]),
                status=r["status"],
                pending_continue_authorized=bool(r["pending_continue_authorized"]),
                pending_continue_turn_id=r["pending_continue_turn_id"],
                pending_continue_child_session_id=r["pending_continue_child_session_id"],
                last_stop_generation=int(r["last_stop_generation"]),
                suspension_reason=r["suspension_reason"] or "",
                updated_at=float(r["updated_at"]),
            )
            self._members[m.member_id] = m
            self._team_members.setdefault(m.team_id, []).append(m.member_id)
            if m.child_session_id and m.status in ("running", "finished", "suspended"):
                self._session_to_member[m.child_session_id] = m.member_id
            if m.child_subagent_id and m.status in ("running", "finished", "suspended", "retired"):
                self._subagent_to_member[m.child_subagent_id] = m.member_id
            for old_csid in m.session_lineage:
                self._retired_child_sessions[old_csid] = m.member_id

        for r in conn.execute("SELECT session_id, entity_id FROM session_index WHERE kind = 'campaign_child'").fetchall():
            self._campaign_scoped_children[r["session_id"]] = r["entity_id"]

        self._loaded_epoch = self._store.get_write_epoch(conn)

    def clear(self) -> None:
        with self._lock:
            self._store.clear_all()
            self._teams.clear()
            self._owner_to_team.clear()
            self._owner_key_to_team.clear()
            self._retired_owner_sessions.clear()
            self._reservations.clear()
            self._members.clear()
            self._team_members.clear()
            self._session_to_member.clear()
            self._retired_child_sessions.clear()
            self._campaign_scoped_children.clear()
            self._subagent_to_member.clear()
            self._loaded_epoch = -1
            self.audit_events.clear()

    def _audit(self, event: str, **fields: Any) -> None:
        entry = {"ts": self._clock(), "event": event, **fields}
        self.audit_events.append(entry)
        try:
            extra = dict(fields)
            tid = str(extra.pop("team_id", "") or "")
            self._store.record_audit(event, team_id=tid, **extra)
        except StoreUnavailableError:
            pass

    def _require_identity(self, session_id: Optional[str], in_delegated_child: Optional[bool]) -> Optional[dict[str, Any]]:
        if not isinstance(session_id, str) or not session_id.strip():
            return {"ok": False, "code": "identity_unavailable", "error": "trusted caller session_id is missing"}
        if in_delegated_child is None:
            return {"ok": False, "code": "identity_unavailable", "error": "trusted child context flag is missing"}
        return None

    def _get_owned_team(
        self,
        parent_session_id: str,
        team_id: Optional[str] = None,
        *,
        allow_suspended: bool = False,
    ) -> Optional[TeamRecord]:
        tid = self._owner_to_team.get(parent_session_id)
        if not tid:
            return None
        if team_id is not None and team_id != tid:
            return None
        team = self._teams.get(tid)
        if team is None:
            return None
        allowed = ("open", "suspended") if allow_suspended else ("open",)
        if team.status not in allowed:
            return None
        return team

    def _get_owned_open_team(self, parent_session_id: str, team_id: Optional[str] = None) -> Optional[TeamRecord]:
        return self._get_owned_team(parent_session_id, team_id=team_id, allow_suspended=False)

    def _persist_team(self, conn: Any, team: TeamRecord, now: float) -> None:
        team.updated_at = now
        if team.status == "suspended":
            conn.execute("UPDATE coordination SET notice='',wake_state='suspended',bound_parent='',recovery='' WHERE team_id=?",
                         (team.team_id,))
        self._store.upsert_team(conn, team.to_db_row(now))

    def _persist_member(self, conn: Any, member: MemberRecord, now: float) -> None:
        member.updated_at = now
        self._store.upsert_member(conn, member.to_db_row(now))

    # ------------------------------------------------------------------
    # Recovery after the team's parent process exits
    # ------------------------------------------------------------------

    def reconcile_dead_process_members(self) -> dict[str, Any]:
        """Suspend active work when the owning process is confirmed dead.

        Safe under multi-process access: a live gateway's running workers are never suspended when
        `hermes plugins doctor`, `hermes chat`, or another process opens the same SQLite database.
        """
        suspended_members: list[str] = []
        affected_teams: set[str] = set()
        now = self._clock()
        try:
            with self._write_tx() as conn:
                for m in self._members.values():
                    team = self._teams.get(m.team_id)
                    if team is None or team.status != "open":
                        continue
                    if m.status not in ("running", "starting"):
                        continue
                    if team.owner_pid <= 0 or not is_pid_alive(team.owner_pid):
                        m.status = "suspended"
                        m.pending_continue_authorized = False
                        m.suspension_reason = "runtime_restart_unverified_binding"
                        self._persist_member(conn, m, now)
                        res = self._reservations.get(m.reservation_label)
                        if res and res.status == "starting":
                            res.status = "revoked"
                            self._store.upsert_reservation(conn, res.to_db_row())
                        suspended_members.append(m.member_id)
                        affected_teams.add(team.team_id)
                for team in self._teams.values():
                    if team.status == "open" and (team.owner_pid <= 0 or not is_pid_alive(team.owner_pid)):
                        for mid in self._team_members.get(team.team_id, []):
                            member = self._members[mid]
                            if member.status == "reserved" or member.pending_continue_authorized:
                                member.pending_continue_authorized = False
                                if member.status == "reserved":
                                    member.status = "revoked"
                                    res = self._reservations.get(member.reservation_label)
                                    if res:
                                        res.status = "revoked"
                                        self._store.upsert_reservation(conn, res.to_db_row())
                                self._persist_member(conn, member, now)
                        team.status = "suspended"
                        team.suspension_reason = "runtime_restart_unverified_binding"
                        self._persist_team(conn, team, now)
                        conn.execute("UPDATE campaign_writers SET status='suspended' WHERE team_id=? AND status='active'",
                                     (team.team_id,))
                        affected_teams.add(team.team_id)
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}
        if suspended_members:
            self._audit("restart_suspended_unverified_members", members=suspended_members, teams=sorted(affected_teams))
        return {"ok": True, "suspended_members": suspended_members, "affected_teams": sorted(affected_teams)}

    def reconcile_after_restart(self, *, live_session_ids: Optional[set[str]] = None) -> dict[str, Any]:
        """Suspend running/starting members whose runtime cannot be verified after a process restart.

        Never drops teams or pending mail silently; records an explicit visible suspension_reason.
        """
        live = set(live_session_ids or set())
        suspended_members: list[str] = []
        affected_teams: set[str] = set()
        now = self._clock()
        try:
            with self._write_tx() as conn:
                for m in self._members.values():
                    team = self._teams.get(m.team_id)
                    if team is None or team.status != "open":
                        continue
                    if m.status in ("running", "starting") and (not m.child_session_id or m.child_session_id not in live):
                        m.status = "suspended"
                        m.pending_continue_authorized = False
                        m.suspension_reason = "runtime_restart_unverified_binding"
                        self._persist_member(conn, m, now)
                        res = self._reservations.get(m.reservation_label)
                        if res and res.status == "starting":
                            res.status = "revoked"
                            self._store.upsert_reservation(conn, res.to_db_row())
                        suspended_members.append(m.member_id)
                        affected_teams.add(team.team_id)
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}
        if suspended_members:
            self._audit("restart_suspended_unverified_members", members=suspended_members, teams=sorted(affected_teams))
        return {"ok": True, "suspended_members": suspended_members, "affected_teams": sorted(affected_teams)}

    # ------------------------------------------------------------------
    # Parent-only team management (octopus_team)
    # ------------------------------------------------------------------

    def open_team(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        conversation_id: Optional[str] = None,
        owner_session_key: Optional[str] = None,
        profile_name: Optional[str] = None,
        activation_mode: str = "explicit",
        objective: str = "",
        campaign_id: Optional[str] = None,
    ) -> dict[str, Any]:
        err = self._require_identity(session_id, in_delegated_child)
        if err:
            return err
        assert session_id is not None
        if in_delegated_child:
            return {"ok": False, "code": "not_authorized", "error": "delegated children cannot open or manage teams"}

        clean_mode = str(activation_mode or "explicit").strip().lower()
        if clean_mode not in VALID_ACTIVATION_MODES:
            return {
                "ok": False,
                "code": "invalid_activation_mode",
                "error": f"activation_mode must be one of {sorted(VALID_ACTIVATION_MODES)} (a saved chat alone cannot activate Octopus)",
            }

        clean_key = str(owner_session_key or "").strip()
        clean_campaign = str(campaign_id or "").strip()
        clean_obj = str(objective or "").strip()
        if clean_mode == "persistent" and not clean_key:
            return coord.fail("session_key_required")
        if clean_mode == "persistent" and not clean_obj:
            return coord.fail("objective_required")

        try:
            with self._write_tx() as conn:
                self.expire_stale_reservations()
                existing_any = self._get_owned_team(session_id, allow_suspended=True)
                if clean_key and conn.execute(
                    "SELECT 1 FROM teams WHERE owner_session_key=? AND owner_session_id!=? AND status!='closed'",
                    (clean_key, session_id),
                ).fetchone():
                    return coord.fail("session_key_in_use")
                if (existing_any and existing_any.status == "suspended"
                        and existing_any.suspension_reason == "runtime_restart_unverified_binding"
                        and existing_any.activation_mode == clean_mode != "persistent"
                        and clean_key and existing_any.owner_session_key == clean_key
                        and existing_any.profile_name == str(profile_name or "")
                        and existing_any.objective == clean_obj
                        and (existing_any.campaign_id or "") == clean_campaign):
                    existing_any.status = "open"
                    existing_any.owner_pid = os.getpid()
                    existing_any.suspension_reason = ""
                    self._persist_team(conn, existing_any, self._clock())
                    self._audit("parent_revalidated", team_id=existing_any.team_id)
                if existing_any is not None and existing_any.status == "suspended":
                    return {
                        "ok": False,
                        "code": "team_suspended",
                        "team_id": existing_any.team_id,
                        "suspension_reason": existing_any.suspension_reason or "suspended",
                        "error": (
                            f"suspended team {existing_any.team_id} still has preserved state/mail; "
                            "inspect octopus_status and close it before opening a new team"
                        ),
                    }
                existing = existing_any if (existing_any is not None and existing_any.status == "open") else None
                now = self._clock()
                if existing is not None:
                    if existing.activation_mode == "persistent" and (
                        (clean_obj and existing.objective != clean_obj) or
                        (clean_key and existing.owner_session_key != clean_key) or
                        (clean_campaign and existing.campaign_id != clean_campaign)
                    ):
                        return coord.fail("objective_mismatch")
                    updated = False
                    if clean_key and existing.owner_session_key != clean_key:
                        if existing.owner_session_key:
                            self._owner_key_to_team.pop(existing.owner_session_key, None)
                        existing.owner_session_key = clean_key
                        self._owner_key_to_team[clean_key] = existing.team_id
                        updated = True
                    if clean_campaign and not existing.campaign_id:
                        existing.campaign_id = clean_campaign
                        updated = True
                    if clean_obj and not existing.objective:
                        existing.objective = clean_obj
                        updated = True
                    if updated:
                        self._persist_team(conn, existing, now)
                    result_already: Optional[dict[str, Any]] = {
                        "ok": True,
                        "team_id": existing.team_id,
                        "scope_revision": existing.scope_revision,
                        "status": existing.status,
                        "activation_mode": existing.activation_mode,
                        "campaign_id": existing.campaign_id or None,
                        "already_open": True,
                    }
                else:
                    result_already = None
                    team_id = "team_" + secrets.token_hex(6)
                    team = TeamRecord(
                        team_id=team_id,
                        owner_session_id=session_id,
                        owner_session_key=clean_key,
                        owner_pid=os.getpid(),
                        profile_name=str(profile_name or ""),
                        conversation_id=str(conversation_id or ""),
                        scope_revision=1,
                        status="open",
                        activation_mode=clean_mode,
                        objective=clean_obj,
                        campaign_id=clean_campaign,
                        created_at=now,
                        updated_at=now,
                    )
                    self._persist_team(conn, team, now)
                    self._store.set_session_index(conn, session_id, "owner_active", team_id, 0)
                    self._teams[team_id] = team
                    self._owner_to_team[session_id] = team_id
                    if clean_key:
                        self._owner_key_to_team[clean_key] = team_id
                    self._team_members[team_id] = []
            if result_already is not None:
                return result_already
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        self._audit("team_opened", team_id=team_id, activation_mode=clean_mode, campaign_id=clean_campaign)
        return {
            "ok": True,
            "team_id": team_id,
            "scope_revision": team.scope_revision,
            "status": team.status,
            "activation_mode": team.activation_mode,
            "campaign_id": team.campaign_id or None,
            "already_open": False,
        }

    def reserve_member(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        alias: str,
        purpose: str,
        write_scope: Optional[list[str]] = None,
        expected_route: Optional[dict[str, Any]] = None,
        role_kind: str = "worker",
        team_id: Optional[str] = None,
    ) -> dict[str, Any]:
        err = self._require_identity(session_id, in_delegated_child)
        if err:
            return err
        assert session_id is not None
        if in_delegated_child:
            return {"ok": False, "code": "not_authorized", "error": "delegated children cannot reserve teammates"}

        clean_alias = re.sub(r"\s+", " ", str(alias or "").strip())
        norm_alias = normalize_alias(clean_alias)
        if not clean_alias or not ALIAS_VALID_RE.match(clean_alias):
            return {"ok": False, "code": "invalid_alias", "error": "alias must be 1-48 safe characters"}

        clean_purpose = str(purpose or "").strip()
        if not clean_purpose:
            return {"ok": False, "code": "invalid_purpose", "error": "purpose is required"}

        clean_role = str(role_kind or "worker").strip().lower()
        if clean_role not in VALID_ROLE_KINDS:
            return {"ok": False, "code": "invalid_role_kind", "error": f"role_kind must be one of {sorted(VALID_ROLE_KINDS)}"}

        norm_writes: list[str] = []
        for raw in (write_scope or []):
            np = normalize_write_path(raw)
            if np:
                norm_writes.append(np)

        try:
            with self._write_tx() as conn:
                self.expire_stale_reservations()
                team = self._get_owned_open_team(session_id, team_id=team_id)
                if team is None:
                    return {"ok": False, "code": "not_authorized", "error": "caller does not own an open team"}

                # Enforce single dedicated Secretary per active team/campaign
                if coord.state(conn, team.team_id).get("dormant"):
                    return coord.fail("resume_wave_first")
                if clean_role == "secretary":
                    if not team.campaign_id:
                        return {
                            "ok": False,
                            "code": "campaign_required",
                            "error": "a dedicated Secretary requires an active campaign_id on the open team",
                        }
                    for other_team in self._teams.values():
                        if other_team.status != "open":
                            continue
                        if other_team.team_id == team.team_id or (other_team.campaign_id and other_team.campaign_id == team.campaign_id):
                            for omid in self._team_members.get(other_team.team_id, []):
                                om = self._members[omid]
                                if om.role_kind == "secretary" and om.status not in ("retired", "revoked"):
                                    return {
                                        "ok": False,
                                        "code": "secretary_already_assigned",
                                        "error": f"campaign {team.campaign_id!r} already has active Secretary {om.alias!r} ({om.member_id}); retire it first",
                                    }

                # Never recycle an alias inside an open team (even retired/revoked members stay claimed).
                for mid in self._team_members.get(team.team_id, []):
                    existing_member = self._members[mid]
                    if existing_member.normalized_alias == norm_alias:
                        return {
                            "ok": False,
                            "code": "duplicate_alias",
                            "error": f"alias {clean_alias!r} is already used in team {team.team_id}",
                        }
                    if existing_member.status not in ("retired", "revoked"):
                        for w_new in norm_writes:
                            for w_old in existing_member.write_scope:
                                if paths_overlap(w_new, w_old):
                                    return {
                                        "ok": False,
                                        "code": "write_conflict",
                                        "error": f"write scope {w_new!r} overlaps {existing_member.alias}'s scope {w_old!r}",
                                    }

                now = self._clock()
                member_id = "mem_" + secrets.token_hex(6)
                label = "octres_" + secrets.token_hex(6)
                route_copy = dict(expected_route) if isinstance(expected_route, dict) else None

                res = ReservationRecord(
                    reservation_label=label,
                    team_id=team.team_id,
                    member_id=member_id,
                    alias=clean_alias,
                    normalized_alias=norm_alias,
                    purpose=clean_purpose,
                    write_scope=list(norm_writes),
                    expected_route=route_copy,
                    role_kind=clean_role,
                    created_at=now,
                    expires_at=now + self._reservation_ttl,
                    status="reserved",
                )
                member = MemberRecord(
                    member_id=member_id,
                    team_id=team.team_id,
                    alias=clean_alias,
                    normalized_alias=norm_alias,
                    purpose=clean_purpose,
                    write_scope=list(norm_writes),
                    role_kind=clean_role,
                    reservation_label=label,
                    assignment_revision=1,
                    expected_route=route_copy,
                    status="reserved",
                    updated_at=now,
                )
                self._store.upsert_reservation(conn, res.to_db_row())
                self._persist_member(conn, member, now)
                if clean_role == "secretary":
                    conn.execute("UPDATE coordination SET recovery='',bound_parent='',writer_fault='' WHERE team_id=?", (team.team_id,))
                    team.secretary_member_id = member_id
                    self._persist_team(conn, team, now)

                self._reservations[label] = res
                self._members[member_id] = member
                self._team_members[team.team_id].append(member_id)
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        self._audit("member_reserved", team_id=team.team_id, member_id=member_id, alias=clean_alias, role_kind=clean_role)
        return {
            "ok": True,
            "team_id": team.team_id,
            "scope_revision": team.scope_revision,
            "member_id": member_id,
            "alias": clean_alias,
            "role_kind": clean_role,
            "assignment_revision": member.assignment_revision,
            "reservation_label": label,
            "goal_tag": f"[octopus:{label}]",
            "status": member.status,
        }

    def revise_member(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        member: str,
        purpose: Optional[str] = None,
        write_scope: Optional[list[str]] = None,
        team_id: Optional[str] = None,
    ) -> dict[str, Any]:
        err = self._require_identity(session_id, in_delegated_child)
        if err:
            return err
        assert session_id is not None
        if in_delegated_child:
            return {"ok": False, "code": "not_authorized", "error": "delegated children cannot revise assignments"}

        try:
            with self._write_tx() as conn:
                team = self._get_owned_open_team(session_id, team_id=team_id)
                if team is None:
                    return {"ok": False, "code": "not_authorized", "error": "caller does not own an open team"}
                if coord.state(conn, team.team_id).get("dormant"):
                    return coord.fail("resume_wave_first")
                target = self._find_member_in_team(team.team_id, member)
                if target is None or target.status in ("retired", "revoked"):
                    return {"ok": False, "code": "target_unavailable", "error": "member not found or retired"}

                new_writes = target.write_scope
                if write_scope is not None:
                    new_writes = [np for raw in write_scope if (np := normalize_write_path(raw))]
                    for mid in self._team_members.get(team.team_id, []):
                        other = self._members[mid]
                        if other.member_id == target.member_id or other.status in ("retired", "revoked"):
                            continue
                        for w_new in new_writes:
                            for w_old in other.write_scope:
                                if paths_overlap(w_new, w_old):
                                    return {
                                        "ok": False,
                                        "code": "write_conflict",
                                        "error": f"write scope {w_new!r} overlaps {other.alias}'s scope {w_old!r}",
                                    }

                now = self._clock()
                if purpose is not None and str(purpose).strip():
                    target.purpose = str(purpose).strip()
                target.write_scope = list(new_writes)
                target.assignment_revision += 1
                team.scope_revision += 1
                self._persist_member(conn, target, now)
                self._persist_team(conn, team, now)
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        self._audit("member_revised", team_id=team.team_id, member_id=target.member_id, rev=target.assignment_revision)
        return {
            "ok": True,
            "team_id": team.team_id,
            "scope_revision": team.scope_revision,
            "member_id": target.member_id,
            "alias": target.alias,
            "assignment_revision": target.assignment_revision,
            "status": target.status,
        }

    def retire_member(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        member: str,
        team_id: Optional[str] = None,
        force: bool = False,
        unresolved_count: int = 0,
    ) -> dict[str, Any]:
        err = self._require_identity(session_id, in_delegated_child)
        if err:
            return err
        assert session_id is not None
        if in_delegated_child:
            return {"ok": False, "code": "not_authorized", "error": "delegated children cannot retire teammates"}

        if unresolved_count > 0 and not force:
            return {
                "ok": False,
                "code": "unresolved_questions",
                "error": f"member has {unresolved_count} unresolved open question(s); resolve or transfer before retirement, or pass force=True",
                "unresolved_count": unresolved_count,
            }

        try:
            with self._write_tx() as conn:
                team = self._get_owned_open_team(session_id, team_id=team_id)
                if team is None:
                    return {"ok": False, "code": "not_authorized", "error": "caller does not own an open team"}
                target = self._find_member_in_team(team.team_id, member)
                if target is None:
                    return {"ok": False, "code": "target_unavailable", "error": "member not found"}
                now = self._clock()
                if not force and coord.pending(coord.dependencies(conn, team.team_id, target.member_id)):
                    return coord.fail("unresolved_questions")
                target.status = "retired"
                target.pending_continue_authorized = False
                if target.child_session_id:
                    self._session_to_member.pop(target.child_session_id, None)
                    target.session_lineage.add(target.child_session_id)
                    self._retired_child_sessions[target.child_session_id] = target.member_id
                    self._store.set_session_index(conn, target.child_session_id, "child_retired", target.member_id, target.execution_generation)
                res = self._reservations.get(target.reservation_label)
                if res and res.status in ("reserved", "starting"):
                    res.status = "revoked"
                    self._store.upsert_reservation(conn, res.to_db_row())
                if team.secretary_member_id == target.member_id:
                    team.secretary_member_id = ""
                team.scope_revision += 1
                self._persist_member(conn, target, now)
                self._persist_team(conn, team, now)
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        self._audit("member_retired", team_id=team.team_id, member_id=target.member_id)
        return {
            "ok": True,
            "team_id": team.team_id,
            "member_id": target.member_id,
            "alias": target.alias,
            "status": "retired",
        }

    def retire_member_in_tx(self, conn: Any, *, team_id: str, member_id: str, now: float) -> bool:
        """Atomically retire a member inside a caller-owned SQLite write transaction."""
        self._sync_if_stale_unlocked(conn)
        team = self._teams.get(team_id)
        target = self._members.get(member_id)
        if team is None or target is None or target.team_id != team_id:
            return False
        target.status = "retired"
        target.pending_continue_authorized = False
        if target.child_session_id:
            self._session_to_member.pop(target.child_session_id, None)
            target.session_lineage.add(target.child_session_id)
            self._retired_child_sessions[target.child_session_id] = target.member_id
            self._store.set_session_index(conn, target.child_session_id, "child_retired", target.member_id, target.execution_generation)
        res = self._reservations.get(target.reservation_label)
        if res and res.status in ("reserved", "starting"):
            res.status = "revoked"
            self._store.upsert_reservation(conn, res.to_db_row())
        if team.secretary_member_id == target.member_id:
            team.secretary_member_id = ""
        team.scope_revision += 1
        self._persist_member(conn, target, now)
        self._persist_team(conn, team, now)
        return True

    def close_team(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        team_id: Optional[str] = None,
        force: bool = False,
        reason: str = "",
        unresolved_count: int = 0,
    ) -> dict[str, Any]:
        err = self._require_identity(session_id, in_delegated_child)
        if err:
            return err
        assert session_id is not None
        if in_delegated_child:
            return {"ok": False, "code": "not_authorized", "error": "delegated children cannot close teams"}

        if unresolved_count > 0 and not force:
            return {
                "ok": False,
                "code": "unresolved_questions",
                "error": f"team has {unresolved_count} unresolved open question(s); resolve before closing or pass force=True",
                "unresolved_count": unresolved_count,
            }

        try:
            with self._write_tx() as conn:
                team = self._get_owned_team(session_id, team_id=team_id, allow_suspended=True)
                if team is None:
                    return {"ok": False, "code": "not_authorized", "error": "caller does not own an open or suspended team"}
                outstanding = coord.pending(coord.dependencies(conn, team.team_id))
                if outstanding and force is not True:
                    return {**coord.fail("unresolved_questions"), "outstanding": outstanding,
                            "unresolved_count": len(outstanding)}
                if force is True:
                    if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
                        return coord.fail("reason_required")
                    coord.audit(conn, team.team_id, "forced_close", reason=reason, exceptions=outstanding)
                self._close_team_unlocked(conn, team, reason="parent_closed")
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        return {"ok": True, "team_id": team.team_id, "status": "closed", "exceptions": outstanding,
                "reason": reason if force else None}

    def _close_team_unlocked(self, conn: Any, team: TeamRecord, *, reason: str) -> None:
        now = self._clock()
        conn.execute("UPDATE coordination SET notice='',wake_state='closed',recovery='' WHERE team_id=?", (team.team_id,))
        team.status = "closed"
        team.secretary_member_id = ""
        self._owner_to_team.pop(team.owner_session_id, None)
        if team.owner_session_key:
            self._owner_key_to_team.pop(team.owner_session_key, None)
        self._store.set_session_index(conn, team.owner_session_id, "owner_retired", team.team_id, 0)
        for mid in self._team_members.get(team.team_id, []):
            m = self._members[mid]
            m.pending_continue_authorized = False
            if m.child_session_id:
                self._session_to_member.pop(m.child_session_id, None)
                m.session_lineage.add(m.child_session_id)
                self._retired_child_sessions[m.child_session_id] = m.member_id
                self._store.set_session_index(conn, m.child_session_id, "child_retired", m.member_id, m.execution_generation)
            if m.status not in ("retired", "revoked"):
                m.status = "retired"
            res = self._reservations.get(m.reservation_label)
            if res and res.status in ("reserved", "starting"):
                res.status = "revoked"
                self._store.upsert_reservation(conn, res.to_db_row())
            self._persist_member(conn, m, now)
        # Release this team's writer claim so another team can resume the campaign.
        if team.campaign_id:
            conn.execute(
                """
                UPDATE campaign_writers
                SET status = 'revoked', suspension_reason = ?, updated_at = ?
                WHERE team_id = ? AND status IN ('active', 'frozen', 'suspended')
                """,
                (f"team_closed:{reason}", now, team.team_id),
            )
        stale_children = [csid for csid, tid in self._campaign_scoped_children.items() if tid == team.team_id]
        for csid in stale_children:
            self._campaign_scoped_children.pop(csid, None)
        conn.execute("DELETE FROM session_index WHERE kind = 'campaign_child' AND entity_id = ?", (team.team_id,))
        self._persist_team(conn, team, now)
        self._audit("team_closed", team_id=team.team_id, reason=reason)

    # ------------------------------------------------------------------
    # Caller resolution & roster visibility
    # ------------------------------------------------------------------

    def _find_member_in_team(self, team_id: str, identifier: str) -> Optional[MemberRecord]:
        key = str(identifier or "").strip()
        if not key:
            return None
        norm = normalize_alias(key)
        for mid in self._team_members.get(team_id, []):
            m = self._members[mid]
            if m.member_id == key or m.normalized_alias == norm:
                return m
        return None

    def resolve_caller(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        allow_suspended_parent: bool = False,
    ) -> tuple[Optional[TeamRecord], Optional[MemberRecord], str, Optional[dict[str, Any]]]:
        """Return (team, member_or_None_for_parent, role, error_dict)."""
        err = self._require_identity(session_id, in_delegated_child)
        if err:
            return None, None, "", err
        assert session_id is not None

        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            self.expire_stale_reservations()
            if in_delegated_child:
                mid = self._session_to_member.get(session_id)
                if not mid:
                    return None, None, "", {"ok": False, "code": "not_authorized", "error": "caller is not an admitted team member"}
                member = self._members.get(mid)
                if member is None or member.status not in ("running", "finished"):
                    return None, None, "", {"ok": False, "code": "not_authorized", "error": "member binding is not active"}
                team = self._teams.get(member.team_id)
                if team is None or team.status != "open":
                    return None, None, "", {"ok": False, "code": "team_closed", "error": "team is closed"}
                return team, member, "member", None

            team = self._get_owned_team(session_id, allow_suspended=allow_suspended_parent)
            if team is None:
                return None, None, "", {"ok": False, "code": "not_authorized", "error": "caller does not own an open team"}
            return team, None, "parent", None

    def resolve_running_member(self, child_session_id: Optional[str]) -> Optional[MemberRecord]:
        if not isinstance(child_session_id, str) or not child_session_id:
            return None
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            mid = self._session_to_member.get(child_session_id)
            if not mid:
                return None
            member = self._members.get(mid)
            if member is None or member.status != "running":
                return None
            team = self._teams.get(member.team_id)
            if team is None or team.status != "open":
                return None
            return member

    def resolve_member_by_session(self, child_session_id: Optional[str]) -> Optional[MemberRecord]:
        if not isinstance(child_session_id, str) or not child_session_id:
            return None
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            mid = self._session_to_member.get(child_session_id)
            return self._members.get(mid) if mid else None

    def is_campaign_guard_subject(self, child_session_id: Optional[str]) -> bool:
        """Return True ONLY for Octopus members (any state) or children spawned under an open campaign-bound Octopus team.

        Ordinary non-Octopus delegated children return False so ordinary delegation is unaffected.
        """
        if not isinstance(child_session_id, str) or not child_session_id.strip():
            return False
        sid = child_session_id.strip()
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            if sid in self._session_to_member or sid in self._retired_child_sessions:
                return True
            if sid in self._campaign_scoped_children:
                return True
            for m in self._members.values():
                if m.child_session_id == sid:
                    return True
            return False

    def get_team(self, team_id: str) -> Optional[TeamRecord]:
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            return self._teams.get(team_id)

    def get_member(self, member_id: str) -> Optional[MemberRecord]:
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            return self._members.get(member_id)

    def get_team_members(self, team_id: str) -> list[MemberRecord]:
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            return [self._members[mid] for mid in self._team_members.get(team_id, []) if mid in self._members]

    def has_open_campaign_teams(self) -> bool:
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            return any(t.status == "open" and bool(t.campaign_id) for t in self._teams.values())

    def find_team_member(self, team_id: str, identifier: str) -> Optional[MemberRecord]:
        with self._lock:
            return self._find_member_in_team(team_id, identifier)

    def get_roster(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        conversation_id: Optional[str] = None,
    ) -> dict[str, Any]:
        del conversation_id  # Never route or authorize by shared conversation_id
        team, member, role, err = self.resolve_caller(
            session_id=session_id,
            in_delegated_child=in_delegated_child,
            allow_suspended_parent=True,
        )
        if err:
            return err
        assert team is not None

        with self._lock:
            visible_members = []
            for mid in self._team_members.get(team.team_id, []):
                m = self._members[mid]
                if m.status == "revoked":
                    continue
                visible_members.append({
                    "member_id": m.member_id,
                    "alias": m.alias,
                    "role_kind": m.role_kind,
                    "purpose": m.purpose,
                    "assignment_revision": m.assignment_revision,
                    "write_scope": list(m.write_scope),
                    "status": m.status,
                    "execution_generation": m.execution_generation,
                    "suspension_reason": m.suspension_reason or None,
                })
            return {
                "ok": True,
                "team_id": team.team_id,
                "team_status": team.status,
                "suspension_reason": team.suspension_reason or None,
                "scope_revision": team.scope_revision,
                "activation_mode": team.activation_mode,
                "campaign_id": team.campaign_id or None,
                "caller_role": role,
                "caller_member_id": member.member_id if member else None,
                "caller_alias": member.alias if member else "parent",
                "members": visible_members,
            }

    # ------------------------------------------------------------------
    # Lifecycle Hooks: on_tool_start, subagent_start, post_tool_call, subagent_stop
    # ------------------------------------------------------------------

    def on_tool_start(
        self,
        *,
        tool_name: str = "",
        args: Optional[dict[str, Any]] = None,
        session_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        del kwargs
        if tool_name != "delegate_task" or not isinstance(args, dict) or not session_id:
            return
        if args.get("action") != "continue":
            return
        subagent_id = str(args.get("subagent_id") or "").strip()
        if not subagent_id:
            return

        try:
            with self._lock:
                self.sync_from_store()
                if self._get_owned_open_team(session_id) is None:
                    return
            with self._write_tx() as conn:
                team = self._get_owned_open_team(session_id)
                if team is None:
                    return
                mid = self._subagent_to_member.get(subagent_id)
                if not mid:
                    return
                member = self._members.get(mid)
                if member is None or member.team_id != team.team_id:
                    return
                if member.status != "finished":
                    return
                member.pending_continue_authorized = True
                member.pending_continue_turn_id = str(turn_id or "")
                self._persist_member(conn, member, self._clock())
        except StoreUnavailableError:
            return
        self._audit("continue_authorized", team_id=team.team_id, member_id=member.member_id, subagent_id=subagent_id)

    def _resolve_campaign_scoped_team_id_unlocked(self, parent_sid: str) -> Optional[str]:
        """Resolve owning open campaign-bound Octopus team transitively for children & grandchildren."""
        parent_team = self._get_owned_open_team(parent_sid)
        if parent_team is not None and bool(parent_team.campaign_id):
            return parent_team.team_id
        inherited_tid = self._campaign_scoped_children.get(parent_sid)
        if inherited_tid:
            t_inh = self._teams.get(inherited_tid)
            if t_inh is not None and t_inh.status == "open" and bool(t_inh.campaign_id):
                return t_inh.team_id
        mid = self._session_to_member.get(parent_sid)
        if mid:
            pm = self._members.get(mid)
            if pm is not None:
                pt = self._teams.get(pm.team_id)
                if pt is not None and pt.status == "open" and bool(pt.campaign_id):
                    return pt.team_id
        return None

    def on_subagent_start(
        self,
        *,
        parent_session_id: Optional[str] = None,
        parent_turn_id: Optional[str] = None,
        parent_subagent_id: Optional[str] = None,
        child_session_id: Optional[str] = None,
        child_subagent_id: Optional[str] = None,
        child_role: Optional[str] = None,
        child_goal: Optional[str] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del parent_subagent_id, kwargs
        psid = parent_session_id.strip() if isinstance(parent_session_id, str) else ""
        csid = child_session_id.strip() if isinstance(child_session_id, str) else ""
        match = LABEL_RE.search(str(child_goal or ""))

        # Fast read-only check: ordinary non-Octopus delegations do ZERO SQLite writes!
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            scoped_tid = self._resolve_campaign_scoped_team_id_unlocked(psid) if (psid and csid) else None
            if not scoped_tid and not match:
                return {"decision": "ignored_non_octopus"}

        # Track ANY child/grandchild spawned under an open campaign-bound Octopus team.
        if psid and csid and scoped_tid:
            try:
                with self._write_tx() as conn:
                    live_tid = self._resolve_campaign_scoped_team_id_unlocked(psid)
                    if live_tid:
                        self._store.set_session_index(conn, csid, "campaign_child", live_tid, 0)
                        self._campaign_scoped_children[csid] = live_tid
            except StoreUnavailableError:
                pass

        if not match:
            return {"decision": "ignored_non_octopus"}
        label = match.group(1)

        try:
            with self._write_tx() as conn:
                self.expire_stale_reservations()
                res = self._reservations.get(label)
                if res is None:
                    self._audit("unknown_label", label=label)
                    return {"decision": "rejected_unknown_label"}

                team = self._teams.get(res.team_id)
                if team is None or team.status != "open":
                    return {"decision": "rejected_team_closed"}
                if coord.state(conn, team.team_id).get("dormant"):
                    return {"decision": "rejected_dormant"}
                if not parent_session_id or (
                    parent_session_id != team.owner_session_id
                    and parent_session_id not in team.owner_session_lineage
                ):
                    self._audit("cross_chat_spawn_rejected", label=label)
                    return {"decision": "rejected_parent_mismatch"}
                if not isinstance(child_session_id, str) or not child_session_id.strip():
                    return {"decision": "rejected_missing_child_session"}
                if not isinstance(child_subagent_id, str) or not child_subagent_id.strip():
                    return {"decision": "rejected_missing_subagent_id"}
                if str(child_role or "").strip().lower() != "leaf":
                    self._audit("non_leaf_rejected", label=label, child_role=child_role)
                    return {"decision": "rejected_non_leaf"}

                member = self._members[res.member_id]
                now = self._clock()

                # Case 1: Fresh one-use reservation
                if res.status == "reserved":
                    if child_subagent_id in self._subagent_to_member or child_session_id in self._session_to_member:
                        self._audit("duplicate_child_id_rejected", label=label)
                        return {"decision": "rejected_duplicate_child"}
                    res.status = "starting"
                    res.candidate_child_session_id = child_session_id
                    res.candidate_child_subagent_id = child_subagent_id
                    res.candidate_parent_turn_id = str(parent_turn_id or "")
                    res.candidate_started_at = now
                    member.status = "starting"
                    member.child_subagent_id = child_subagent_id
                    member.child_session_id = child_session_id
                    self._store.upsert_reservation(conn, res.to_db_row())
                    self._persist_member(conn, member, now)
                    self._audit("provisional_starting", team_id=team.team_id, member_id=member.member_id, subagent_id=child_subagent_id)
                    return {"decision": "provisional_starting", "member_id": member.member_id}

                # Case 2: Label reappearance -> allow ONLY verified continuation of same finished member
                if (
                    res.status == "bound"
                    and member.status == "finished"
                    and member.pending_continue_authorized
                    and member.child_subagent_id == child_subagent_id
                ):
                    member.pending_continue_child_session_id = child_session_id
                    self._persist_member(conn, member, now)
                    self._audit("provisional_continue", team_id=team.team_id, member_id=member.member_id, subagent_id=child_subagent_id)
                    return {"decision": "provisional_continue", "member_id": member.member_id}

                self._audit(
                    "label_replay_rejected",
                    team_id=team.team_id,
                    label=label,
                    member_status=member.status,
                    subagent_id=child_subagent_id,
                )
                return {"decision": "rejected_label_replay"}
        except StoreUnavailableError as exc:
            return {"decision": "store_unavailable", "error": str(exc)}

    def on_post_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Optional[dict[str, Any]] = None,
        result: Any = None,
        session_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        status: Optional[str] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        if tool_name != "delegate_task" or not session_id:
            return {"admitted": [], "revoked": [], "revoked_member_ids": []}

        parsed: dict[str, Any] = {}
        if isinstance(result, str):
            try:
                obj = json.loads(result)
                if isinstance(obj, dict):
                    parsed = obj
            except Exception:
                parsed = {}
        elif isinstance(result, dict):
            parsed = result

        raw_mode = parsed.get("mode")
        raw_status = str(parsed.get("status") or "").strip().lower()
        has_sync_results = isinstance(parsed.get("results"), list) and raw_mode != "background"
        subagent_ids_raw = parsed.get("subagent_ids")
        is_bg_dispatched = (
            str(status or "ok").lower() not in ("error", "failed", "blocked")
            and raw_status not in ("error", "failed", "refused", "blocked")
            and (raw_mode is None or raw_mode == "background")
            and not has_sync_results
            and isinstance(subagent_ids_raw, list)
            and any(isinstance(s, str) and s.strip() for s in subagent_ids_raw)
        )
        dispatched_ids = (
            {str(s).strip() for s in subagent_ids_raw if isinstance(s, str) and s.strip()}
            if is_bg_dispatched
            else set()
        )
        call_turn = str(turn_id or "").strip()
        call = args if isinstance(args, dict) else {}
        action = call.get("action") or "spawn"
        if action not in ("spawn", "continue"):
            return {"admitted": [], "revoked": [], "revoked_member_ids": []}
        jobs = call.get("tasks") or [call]
        labels = {match[1] for job in jobs if isinstance(job, dict)
                  if (match := LABEL_RE.search(str(job.get("goal") or "")))}
        continued_id = call.get("subagent_id")

        admitted: list[str] = []
        revoked: list[str] = []
        revoked_member_ids: list[str] = []

        try:
            with self._lock:
                self.sync_from_store()
                if self._get_owned_open_team(session_id) is None:
                    return {"admitted": [], "revoked": [], "revoked_member_ids": []}
            with self._write_tx() as conn:
                team = self._get_owned_open_team(session_id)
                if team is None:
                    return {"admitted": [], "revoked": [], "revoked_member_ids": []}
                now = self._clock()

                member_ids = list(self._team_members.get(team.team_id, []))
                # An uncorrelated failure cannot revoke another overlapping call.
                if not (labels or dispatched_ids or continued_id):
                    pending = [self._members[mid] for mid in member_ids
                               if self._members[mid].status == "starting" or self._members[mid].pending_continue_authorized]
                    if len(pending) > 1:
                        return {"admitted": [], "revoked": [], "revoked_member_ids": []}
                for mid in member_ids:
                    member = self._members[mid]
                    res = self._reservations[member.reservation_label]

                    # Handle provisional initial start (correlate parent turn_id when both are present)
                    if res.status == "starting" and member.status == "starting":
                        cand_turn = str(res.candidate_parent_turn_id or "").strip()
                        if call_turn and cand_turn and call_turn != cand_turn:
                            continue
                        csub = res.candidate_child_subagent_id or ""
                        csid = res.candidate_child_session_id or ""
                        if action == "continue" or (labels and member.reservation_label not in labels):
                            continue
                        if not labels and dispatched_ids and csub not in dispatched_ids:
                            continue
                        if csub and csid and csub in dispatched_ids:
                            res.status = "bound"
                            member.status = "running"
                            member.execution_generation = 1
                            member.child_subagent_id = csub
                            member.child_session_id = csid
                            member.suspension_reason = ""
                            self._session_to_member[csid] = member.member_id
                            self._subagent_to_member[csub] = member.member_id
                            self._store.upsert_reservation(conn, res.to_db_row())
                            self._persist_member(conn, member, now)
                            self._store.set_session_index(conn, csid, "child_active", member.member_id, 1)
                            admitted.append(csub)
                            self._audit("member_admitted", team_id=team.team_id, member_id=member.member_id, generation=1)
                        else:
                            res.status = "revoked"
                            member.status = "revoked"
                            member.child_subagent_id = None
                            member.child_session_id = None
                            if team.secretary_member_id == member.member_id:
                                team.secretary_member_id = ""
                                self._persist_team(conn, team, now)
                            self._store.upsert_reservation(conn, res.to_db_row())
                            self._persist_member(conn, member, now)
                            revoked.append(csub or member.member_id)
                            revoked_member_ids.append(member.member_id)
                            self._audit("provisional_revoked", team_id=team.team_id, member_id=member.member_id)

                    # Handle provisional continuation (correlate parent turn_id when both are present)
                    elif member.pending_continue_authorized and member.status == "finished":
                        cont_turn = str(member.pending_continue_turn_id or "").strip()
                        if call_turn and cont_turn and call_turn != cont_turn:
                            continue
                        csub = member.child_subagent_id or ""
                        if labels or (continued_id and continued_id != csub):
                            continue
                        if not continued_id and dispatched_ids and csub not in dispatched_ids:
                            continue
                        new_csid = member.pending_continue_child_session_id or member.child_session_id or ""
                        if csub and new_csid and csub in dispatched_ids and member.pending_continue_child_session_id is not None:
                            old_csid = member.child_session_id
                            if old_csid and old_csid != new_csid:
                                self._session_to_member.pop(old_csid, None)
                                member.session_lineage.add(old_csid)
                                self._retired_child_sessions[old_csid] = member.member_id
                                self._store.set_session_index(conn, old_csid, "child_retired", member.member_id, member.execution_generation)
                            member.child_session_id = new_csid
                            self._session_to_member[new_csid] = member.member_id
                            member.execution_generation += 1
                            member.status = "running"
                            member.suspension_reason = ""
                            member.pending_continue_authorized = False
                            member.pending_continue_turn_id = None
                            member.pending_continue_child_session_id = None
                            self._persist_member(conn, member, now)
                            self._store.set_session_index(conn, new_csid, "child_active", member.member_id, member.execution_generation)
                            admitted.append(csub)
                            self._audit(
                                "member_continued",
                                team_id=team.team_id,
                                member_id=member.member_id,
                                generation=member.execution_generation,
                            )
                        else:
                            member.pending_continue_authorized = False
                            member.pending_continue_turn_id = None
                            member.pending_continue_child_session_id = None
                            self._persist_member(conn, member, now)
                            self._audit("continue_failed_retained", team_id=team.team_id, member_id=member.member_id)
        except StoreUnavailableError as exc:
            return {"admitted": [], "revoked": [], "revoked_member_ids": [], "error": str(exc)}

        return {"admitted": admitted, "revoked": revoked, "revoked_member_ids": revoked_member_ids}

    def on_subagent_stop(
        self,
        *,
        parent_session_id: Optional[str] = None,
        child_session_id: Optional[str] = None,
        child_status: Optional[str] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        if not child_session_id:
            return {"decision": "ignored_missing_session"}

        # Fast read-only short-circuit: ordinary non-Octopus subagent stop does ZERO SQLite writes!
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            if child_session_id not in self._session_to_member and child_session_id not in self._retired_child_sessions:
                return {"decision": "ignored_unknown_child"}

        try:
            with self._write_tx() as conn:
                if child_session_id in self._retired_child_sessions and child_session_id not in self._session_to_member:
                    self._audit("stale_stop_ignored", child_session_id=child_session_id)
                    return {"decision": "ignored_stale_segment"}

                mid = self._session_to_member.get(child_session_id)
                if not mid:
                    return {"decision": "ignored_unknown_child"}

                member = self._members[mid]
                team = self._teams.get(member.team_id)
                if team is None:
                    return {"decision": "ignored_no_team"}
                now = self._clock()
                if not isinstance(parent_session_id, str) or not parent_session_id.strip():
                    member.status = "suspended"
                    member.suspension_reason = "subagent_stop_missing_parent"
                    self._persist_member(conn, member, now)
                    self._audit("missing_parent_stop_suspended", team_id=team.team_id, member_id=member.member_id)
                    res_stop = {"decision": "suspended_missing_parent", "member_id": member.member_id}
                elif parent_session_id != team.owner_session_id and parent_session_id not in team.owner_session_lineage:
                    member.status = "suspended"
                    member.suspension_reason = "subagent_stop_ambiguous_parent"
                    self._persist_member(conn, member, now)
                    self._audit("ambiguous_stop_suspended", team_id=team.team_id, member_id=member.member_id)
                    res_stop = {"decision": "suspended_ambiguous_parent"}
                elif member.status != "running":
                    res_stop = {"decision": f"ignored_status_{member.status}"}
                else:
                    member.status = "finished"
                    member.last_stop_generation = member.execution_generation
                    self._persist_member(conn, member, now)
                    self._audit(
                        "member_finished",
                        team_id=team.team_id,
                        member_id=member.member_id,
                        generation=member.execution_generation,
                        child_status=str(child_status or ""),
                    )
                    res_stop = {"decision": "finished", "member_id": member.member_id, "generation": member.execution_generation}
            return res_stop
        except StoreUnavailableError as exc:
            return {"decision": "store_unavailable", "error": str(exc)}

    def expire_stale_reservations(self) -> list[str]:
        now = self._clock()
        # Fast read-only short-circuit: zero SQLite writes when no reservation has expired!
        with self._lock:
            has_expired = any(
                res.status in ("reserved", "starting") and now >= res.expires_at
                for res in self._reservations.values()
            )
            if not has_expired:
                self._last_expired_member_ids = []
                return []

        expired: list[str] = []
        expired_member_ids: list[str] = []
        try:
            with self._write_tx() as conn:
                for label, res in self._reservations.items():
                    if res.status in ("reserved", "starting") and now >= res.expires_at:
                        res.status = "expired"
                        self._store.upsert_reservation(conn, res.to_db_row())
                        member = self._members.get(res.member_id)
                        if member and member.status in ("reserved", "starting"):
                            member.status = "revoked"
                            member.child_session_id = None
                            member.child_subagent_id = None
                            self._persist_member(conn, member, now)
                            team = self._teams.get(member.team_id)
                            if team and team.secretary_member_id == member.member_id:
                                team.secretary_member_id = ""
                                self._persist_team(conn, team, now)
                            expired_member_ids.append(member.member_id)
                        expired.append(label)
                        self._audit("reservation_expired", team_id=res.team_id, member_id=res.member_id, label=label)
        except StoreUnavailableError:
            return []
        self._last_expired_member_ids = expired_member_ids
        return expired

    # ------------------------------------------------------------------
    # Compaction & Session Boundary Hooks
    # ------------------------------------------------------------------

    def on_post_compaction(
        self,
        *,
        session_id: Optional[str] = None,
        old_session_id: Optional[str] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        new_sid = str(session_id or "").strip()
        old_sid = str(old_session_id or "").strip()
        if not new_sid:
            return {"decision": "ignored_empty"}
        if not old_sid or old_sid == new_sid:
            return {"decision": "in_place_preserved"}

        # Fast read-only check: ordinary session compaction does ZERO SQLite writes!
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            if (
                old_sid not in self._owner_to_team
                and old_sid not in self._session_to_member
                and old_sid not in self._retired_child_sessions
            ):
                return {"decision": "ignored_unknown"}

        try:
            with self._write_tx() as conn:
                now = self._clock()
                if old_sid in self._owner_to_team:
                    tid = self._owner_to_team[old_sid]
                    team = self._teams[tid]
                    if new_sid in self._owner_to_team and self._owner_to_team[new_sid] != tid:
                        team.status = "suspended"
                        team.suspension_reason = "compaction_parent_collision"
                        self._persist_team(conn, team, now)
                        self._audit("compaction_parent_collision", team_id=tid)
                        res_comp: dict[str, Any] = {"decision": "collision_suspended"}
                    else:
                        self._owner_to_team.pop(old_sid, None)
                        team.owner_session_lineage.add(old_sid)
                        self._retired_owner_sessions[old_sid] = tid
                        team.owner_session_id = new_sid
                        self._owner_to_team[new_sid] = tid
                        self._persist_team(conn, team, now)
                        self._store.set_session_index(conn, old_sid, "owner_retired", tid, 0)
                        self._store.set_session_index(conn, new_sid, "owner_active", tid, 0)
                        self._audit("parent_rotated", team_id=tid)
                        res_comp = {"decision": "parent_rotated", "team_id": tid}
                elif old_sid in self._session_to_member:
                    mid = self._session_to_member[old_sid]
                    member = self._members[mid]
                    if new_sid in self._session_to_member and self._session_to_member[new_sid] != mid:
                        member.status = "suspended"
                        member.suspension_reason = "compaction_child_collision"
                        self._persist_member(conn, member, now)
                        self._audit("compaction_child_collision_suspended", member_id=mid)
                        res_comp = {"decision": "suspended_collision", "member_id": mid}
                    else:
                        self._session_to_member.pop(old_sid, None)
                        member.session_lineage.add(old_sid)
                        self._retired_child_sessions[old_sid] = mid
                        member.child_session_id = new_sid
                        self._session_to_member[new_sid] = mid
                        self._persist_member(conn, member, now)
                        self._store.set_session_index(conn, old_sid, "child_retired", mid, member.execution_generation)
                        self._store.set_session_index(conn, new_sid, "child_active", mid, member.execution_generation)
                        self._audit("child_rotated", member_id=mid)
                        res_comp = {"decision": "child_rotated", "member_id": mid}
                elif old_sid in self._retired_child_sessions:
                    mid = self._retired_child_sessions[old_sid]
                    member = self._members.get(mid)
                    if member and member.status == "running":
                        member.status = "suspended"
                        member.suspension_reason = "compaction_stale_segment_conflict"
                        self._persist_member(conn, member, now)
                        self._audit("compaction_stale_suspended", member_id=mid)
                        res_comp = {"decision": "suspended_stale_segment", "member_id": mid}
                    else:
                        res_comp = {"decision": "ignored_unknown"}
                else:
                    res_comp = {"decision": "ignored_unknown"}
            return res_comp
        except StoreUnavailableError as exc:
            return {"decision": "store_unavailable", "error": str(exc)}

    def on_session_boundary(
        self,
        *,
        session_id: Optional[str] = None,
        old_session_id: Optional[str] = None,
        deleted_ids: Optional[list[str]] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del kwargs
        sids: set[str] = set()
        for sid in (session_id, old_session_id):
            if isinstance(sid, str) and sid.strip():
                sids.add(sid.strip())
        for sid in (deleted_ids or []):
            if isinstance(sid, str) and sid.strip():
                sids.add(sid.strip())
        closed_teams: list[str] = []
        stopped_members: list[str] = []
        if not sids:
            return {"closed_teams": closed_teams, "stopped_members": stopped_members}
        # Fast read-only short-circuit: ordinary session resets/deletes do ZERO SQLite writes!
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            if not any(
                (sid in self._owner_to_team or sid in self._owner_key_to_team or sid in self._session_to_member)
                for sid in sids
            ):
                return {"closed_teams": closed_teams, "stopped_members": stopped_members}
        try:
            with self._write_tx() as conn:
                now = self._clock()
                for sid in sids:
                    tid = self._owner_to_team.get(sid) or self._owner_key_to_team.get(sid)
                    if tid and tid in self._teams and self._teams[tid].status in ("open", "suspended"):
                        self._close_team_unlocked(conn, self._teams[tid], reason="session_boundary")
                        closed_teams.append(tid)
                    mid = self._session_to_member.pop(sid, None)
                    if mid and mid in self._members:
                        m = self._members[mid]
                        m.pending_continue_authorized = False
                        if m.status == "running":
                            m.status = "finished"
                        m.session_lineage.add(sid)
                        self._retired_child_sessions[sid] = mid
                        self._persist_member(conn, m, now)
                        self._store.set_session_index(conn, sid, "child_retired", mid, m.execution_generation)
                        stopped_members.append(mid)
        except StoreUnavailableError:
            return {"closed_teams": closed_teams, "stopped_members": stopped_members}
        return {"closed_teams": closed_teams, "stopped_members": stopped_members}

    def suspend_session_boundary(
        self,
        *,
        session_id: Optional[str] = None,
        old_session_id: Optional[str] = None,
        deleted_ids: Optional[list[str]] = None,
        reason: str = "disconnect",
    ) -> dict[str, Any]:
        """Suspend team/members while PRESERVING pending mail durably on disconnect/reap/restart/TUI interrupt."""
        sids: set[str] = set()
        for sid in (session_id, old_session_id):
            if isinstance(sid, str) and sid.strip():
                sids.add(sid.strip())
        for sid in (deleted_ids or []):
            if isinstance(sid, str) and sid.strip():
                sids.add(sid.strip())
        suspended_teams: list[str] = []
        suspended_members: list[str] = []
        if not sids:
            return {"suspended_teams": suspended_teams, "suspended_members": suspended_members}
        clean_reason = str(reason or "disconnect").strip()
        # Fast read-only short-circuit: ordinary sessions do ZERO SQLite writes!
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            if not any(
                (sid in self._owner_to_team or sid in self._owner_key_to_team or sid in self._session_to_member)
                for sid in sids
            ):
                return {"suspended_teams": suspended_teams, "suspended_members": suspended_members}
        try:
            with self._write_tx() as conn:
                now = self._clock()
                for sid in sids:
                    tid = self._owner_to_team.get(sid) or self._owner_key_to_team.get(sid)
                    if tid and tid in self._teams and self._teams[tid].status == "open":
                        team = self._teams[tid]
                        team.status = "suspended"
                        team.suspension_reason = clean_reason
                        for mid in self._team_members.get(team.team_id, []):
                            m = self._members[mid]
                            m.pending_continue_authorized = False
                            if m.status in ("running", "starting", "reserved"):
                                m.status = "suspended"
                                m.suspension_reason = clean_reason
                                suspended_members.append(m.member_id)
                            res = self._reservations.get(m.reservation_label)
                            if res and res.status in ("reserved", "starting"):
                                res.status = "revoked"
                                self._store.upsert_reservation(conn, res.to_db_row())
                            self._persist_member(conn, m, now)
                        if team.campaign_id:
                            conn.execute(
                                """
                                UPDATE campaign_writers
                                SET status = 'suspended', suspension_reason = ?, updated_at = ?
                                WHERE team_id = ? AND status = 'active'
                                """,
                                (clean_reason, now, team.team_id),
                            )
                        self._persist_team(conn, team, now)
                        self._audit("team_suspended", team_id=team.team_id, reason=clean_reason)
                        suspended_teams.append(tid)
                    mid = self._session_to_member.get(sid)
                    if mid and mid in self._members and mid not in suspended_members:
                        m = self._members[mid]
                        if m.status in ("running", "starting"):
                            m.status = "suspended"
                            m.suspension_reason = clean_reason
                            m.pending_continue_authorized = False
                            self._persist_member(conn, m, now)
                            suspended_members.append(mid)
                            self._audit("member_suspended", team_id=m.team_id, member_id=mid, reason=clean_reason)
        except StoreUnavailableError:
            return {"suspended_teams": suspended_teams, "suspended_members": suspended_members}
        return {"suspended_teams": suspended_teams, "suspended_members": suspended_members}

    def on_agent_loop_stopped(
        self,
        *,
        session_key: Optional[str] = None,
        platform: Optional[str] = None,
        reason: Optional[str] = None,
        invalidation_reason: Optional[str] = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Handle /stop & TUI interrupt across messaging and Desktop surfaces.

        - Messaging /stop (`stop_command`) and explicit `pre_command` (`/stop`, `/new`, `/reset`)
          close the team and revoke queued mail.
        - TUI/Desktop `agent_loop_stopped` (`platform="tui"`, `invalidation_reason="session_interrupt"`)
          is shared by Stop, WS orphan reaper, lease takeover, and dashboard shutdown; suspend team,
          members, and active campaign writer immediately (halting all delivery & writes) while
          preserving pending mail durably until explicit parent close or `/stop`/`/new`.
        """
        del kwargs
        key = str(session_key or "").strip()
        if not key:
            return {"closed_teams": [], "stopped_members": [], "suspended_teams": [], "suspended_members": []}
        plat = str(platform or "").strip().lower()
        inv = str(invalidation_reason or "").strip().lower()
        if plat == "tui" and inv == "session_interrupt":
            sres = self.suspend_session_boundary(session_id=key, reason=f"tui_interrupt:{inv}")
            if sres["suspended_teams"] or sres["suspended_members"]:
                self._audit(
                    "agent_loop_stopped_suspended",
                    platform=str(platform or ""),
                    reason=str(reason or ""),
                    invalidation_reason=str(invalidation_reason or ""),
                    suspended_teams=sres["suspended_teams"],
                    suspended_members=sres["suspended_members"],
                )
            return {
                "closed_teams": [],
                "stopped_members": [],
                "suspended_teams": sres["suspended_teams"],
                "suspended_members": sres["suspended_members"],
            }
        res = self.on_session_boundary(session_id=key)
        if res["closed_teams"] or res["stopped_members"]:
            self._audit(
                "agent_loop_stopped",
                platform=str(platform or ""),
                reason=str(reason or ""),
                invalidation_reason=str(invalidation_reason or ""),
                closed_teams=res["closed_teams"],
                stopped_members=res["stopped_members"],
            )
        return {**res, "suspended_teams": [], "suspended_members": []}

    def update_verified_route(
        self,
        child_session_id: str,
        *,
        provider: Optional[str],
        model: Optional[str],
        api_mode: Optional[str],
        base_url: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
    ) -> dict[str, Any]:
        if not child_session_id:
            return {"route_matched": True, "checked": False}
        # Ordinary chats return immediately with ZERO SQLite writes, ZERO fsyncs, and ZERO write_epoch bumps.
        observed = {
            "provider": str(provider or "").strip(),
            "model": str(model or "").strip(),
            "api_mode": str(api_mode or "").strip(),
            "base_url": str(base_url or "").split("?")[0].strip(),
        }
        if reasoning_effort is not None and str(reasoning_effort).strip():
            observed["reasoning_effort"] = str(reasoning_effort).strip()
        with self._lock:
            try:
                self.sync_from_store()
            except StoreUnavailableError:
                pass
            mid = self._session_to_member.get(child_session_id)
            if not mid:
                return {"route_matched": True, "checked": False}
            member = self._members.get(mid)
            if member is None:
                return {"route_matched": True, "checked": False}
            exp = member.expected_route
            mismatches_pre: list[str] = []
            if isinstance(exp, dict) and exp:
                for field_name in ("provider", "model", "api_mode", "reasoning_effort"):
                    exp_val = str(exp.get(field_name) or "").strip()
                    obs_val = str(observed.get(field_name) or "").strip()
                    if exp_val and obs_val and exp_val.lower() != obs_val.lower():
                        mismatches_pre.append(f"{field_name}: expected={exp_val} observed={obs_val}")
            if not mismatches_pre and member.verified_route == observed:
                return {"route_matched": True, "checked": True}
        try:
            with self._write_tx() as conn:
                mid = self._session_to_member.get(child_session_id)
                if not mid:
                    return {"route_matched": True, "checked": False}
                member = self._members.get(mid)
                if member is None:
                    return {"route_matched": True, "checked": False}
                member.verified_route = observed

                exp = member.expected_route
                mismatches: list[str] = []
                if isinstance(exp, dict) and exp:
                    for field_name in ("provider", "model", "api_mode", "reasoning_effort"):
                        exp_val = str(exp.get(field_name) or "").strip()
                        obs_val = str(observed.get(field_name) or "").strip()
                        if exp_val and obs_val and exp_val.lower() != obs_val.lower():
                            mismatches.append(f"{field_name}: expected={exp_val} observed={obs_val}")
                now = self._clock()
                if mismatches:
                    member.status = "suspended"
                    member.suspension_reason = "route_mismatch:" + ";".join(mismatches)
                    self._persist_member(conn, member, now)
                    self._audit(
                        "route_mismatch_suspended",
                        team_id=member.team_id,
                        member_id=member.member_id,
                        mismatches=mismatches,
                    )
                    res_route: dict[str, Any] = {"route_matched": False, "checked": True, "mismatches": mismatches}
                else:
                    self._persist_member(conn, member, now)
                    res_route = {"route_matched": True, "checked": True}
            return res_route
        except StoreUnavailableError:
            return {"route_matched": False, "checked": False, "error": "store_unavailable"}
