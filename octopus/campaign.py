"""Campaign Secretary authority isolation, exclusive writer claims, and pre_tool_call enforcement.

Zero imports from Hermes core. Pure Python stdlib backed by OctopusStore (private SQLite WAL).
Never mutates any Campaign Manager database directly; enforces strict parent-only and sole-Secretary
authority boundaries via Hermes's documented fail-closed pre_tool_call hook contract.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any, Callable, Optional

from . import coordination as coord
from .store import OctopusStore, StoreUnavailableError
from .teams import MemberRecord, TeamRecord, TeamRegistry


PARENT_ONLY_CAMPAIGN_TOOLS = frozenset({
    "campaign_reconcile",
    "campaign_finish",
    "campaign_abandon",
    "campaign_create",
})

SECRETARY_WRITE_TOOLS = frozenset({
    "campaign_work_package",
    "campaign_receipt",
    "campaign_update",
    "campaign_bind",
    "campaign_unbind",
})

READ_ONLY_CAMPAIGN_TOOLS = frozenset({
    "campaign_list",
    "campaign_search",
    "campaign_detail",
    "campaign_status",
    "campaign_preflight",
})

PROTECTED_CAMPAIGN_TOOLS = PARENT_ONLY_CAMPAIGN_TOOLS | SECRETARY_WRITE_TOOLS
ALL_CAMPAIGN_TOOLS = PROTECTED_CAMPAIGN_TOOLS | READ_ONLY_CAMPAIGN_TOOLS
PARENT_ACTORS = frozenset({"parent", "owner", "lead", "orchestrator", "codex-parent", "hermes-parent"})


# Only known tool names may supply binding evidence.
TRUSTED_CAMPAIGN_MCP_PREFIXES = (
    "mcp_agent_campaign_manager_campaign_",
    "mcp__agent-campaign-manager_campaign__",
    "mcp_agent-campaign-manager_campaign_",
)


def _canonical_campaign_tool(tool_name: str, *, pool: frozenset[str] = PROTECTED_CAMPAIGN_TOOLS) -> Optional[str]:
    """Broad match for DENY enforcement: bare native campaign-manager tools AND any MCP-prefixed campaign tool."""
    tname = str(tool_name or "").strip()
    if not tname:
        return None
    if tname in pool:
        return tname
    if tname.startswith("mcp"):
        for cand in pool:
            if tname.endswith("_" + cand) or tname.endswith("__" + cand):
                return cand
    return None


def _canonical_trusted_campaign_tool(tool_name: str, *, pool: frozenset[str] = ALL_CAMPAIGN_TOOLS) -> Optional[str]:
    """Strict match for GRANTING post_tool_call observation trust: bare native tools or known campaign-manager MCP prefixes only."""
    tname = str(tool_name or "").strip()
    if not tname:
        return None
    if tname in pool:
        return tname
    for prefix in TRUSTED_CAMPAIGN_MCP_PREFIXES:
        if tname.startswith(prefix):
            cand = tname[len(prefix):]
            if cand in pool:
                return cand
    return None


_ALLOWED_CAMPAIGN_LIFECYCLES = frozenset({
    "draft",
    "orienting",
    "ready",
    "executing",
    "verifying",
    "closing",
    "active",
    "in_progress",
    "running",
})

_BLOCKED_PREFLIGHT_STATUSES = frozenset({
    "blocked",
    "failed",
    "error",
    "denied",
    "rejected",
    "unready",
    "incomplete",
    "paused",
    "waiting_owner",
    "aborted",
    "closed",
    "closed_qualified",
    "abandoned",
    "cancelled",
})


def _is_bind_succeeded(parsed: dict[str, Any]) -> bool:
    """Require unambiguous positive campaign_bind confirmation: reject empty {} or non-BOUND_ACTIVE mode."""
    if not isinstance(parsed, dict) or not parsed:
        return False
    if parsed.get("ok") is False or parsed.get("error") or parsed.get("code"):
        return False
    if "mode" in parsed:
        return str(parsed.get("mode") or "").strip().upper() == "BOUND_ACTIVE"
    return bool(
        parsed.get("ok") is True
        or parsed.get("bound") is True
        or (isinstance(parsed.get("binding_token"), str) and parsed["binding_token"].strip())
    )


def _is_preflight_passed(parsed: dict[str, Any]) -> bool:
    """Require unambiguous positive preflight completion: reject blocked/paused/terminal lifecycles & empty dicts."""
    if not isinstance(parsed, dict) or not parsed:
        return False
    if parsed.get("ok") is False or parsed.get("error") or parsed.get("code"):
        return False
    # Older Campaign Manager versions omit this field on a full response.
    if "complete" in parsed and parsed["complete"] is not True:
        return False
    for bool_key in ("preflight_passed", "passed", "ready", "can_proceed", "allowed"):
        if parsed.get(bool_key) is False:
            return False
    if parsed.get("blocked") is True:
        return False
    blockers = parsed.get("blockers")
    if isinstance(blockers, list) and len(blockers) > 0:
        return False
    lifecycle_val = str(parsed.get("lifecycle") or "").strip().lower()
    if lifecycle_val and lifecycle_val not in _ALLOWED_CAMPAIGN_LIFECYCLES:
        return False
    status_val = str(parsed.get("status") or "").strip().lower()
    if status_val in _BLOCKED_PREFLIGHT_STATUSES:
        return False
    has_positive = bool(
        lifecycle_val
        or parsed.get("ok") is True
        or parsed.get("preflight_passed") is True
        or parsed.get("passed") is True
        or parsed.get("ready") is True
        or parsed.get("authority_order")
        or (parsed.get("version") is not None and not isinstance(parsed.get("version"), bool))
    )
    return has_positive


def _is_stale_version_error(parsed: dict[str, Any]) -> bool:
    """Recognize version conflicts in Campaign Manager responses."""
    if not isinstance(parsed, dict):
        return False
    code = str(parsed.get("code") or "").strip().lower()
    if code in ("stale_version", "version_conflict", "version_mismatch", "campaign_version_conflict"):
        return True
    err_text = f"{parsed.get('error') or ''} {parsed.get('message') or ''}".lower()
    return any(
        tok in err_text
        for tok in (
            "stale_version",
            "stale version",
            "version conflict",
            "version mismatch",
            "campaign_version_conflict",
            "expected_version",
        )
    )


def _synthetic_receipt_key(team_id: str, args_dict: dict[str, Any]) -> str:
    pkg = str(args_dict.get("work_package_id") or args_dict.get("package_id") or "wp-unknown").strip()
    kind = str(args_dict.get("kind") or "").strip()
    run_id = str(args_dict.get("run_id") or "").strip()
    digest = hashlib.sha256(json.dumps([team_id, pkg, kind, run_id], ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    return f"auto:{digest}"


def _canonical_protected_campaign_tool(tool_name: str) -> Optional[str]:
    return _canonical_campaign_tool(tool_name, pool=PROTECTED_CAMPAIGN_TOOLS)


def _can_renew_writer(row: Any, team: TeamRecord, member: MemberRecord) -> bool:
    """Only a later admitted run of the appointed Secretary can renew a claim."""
    return (
        row["team_id"] == team.team_id
        and row["secretary_member_id"] == team.secretary_member_id == member.member_id
        and 0 < int(row["secretary_generation"]) < member.execution_generation
        and (row["secretary_session_id"] == member.child_session_id
             or row["secretary_session_id"] in member.session_lineage)
    )


class CampaignGuard:
    """Enforces sole-Secretary campaign write claims and fail-closed pre_tool_call guards."""

    def __init__(
        self,
        registry: TeamRegistry,
        *,
        store: Optional[OctopusStore] = None,
        campaign_writes_enabled: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._registry = registry
        self._store = store if store is not None else registry.store
        self._clock = clock
        self.campaign_writes_enabled = bool(campaign_writes_enabled)

    # ------------------------------------------------------------------
    # pre_tool_call Fail-Closed Enforcement Hook
    # ------------------------------------------------------------------

    def evaluate_pre_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Optional[dict[str, Any]] = None,
        session_id: Optional[str] = None,
        in_delegated_child: Optional[bool] = None,
        **kwargs: Any,
    ) -> Optional[dict[str, str]]:
        """Return {'action': 'block', 'message': ...} to veto unauthorized campaign mutations, or None to allow.

        Inert for non-campaign tools and ordinary non-Octopus parent sessions.
        Fail-closed for missing/ambiguous identity, parent-only tools called by ANY child,
        non-Secretary child writes, stale/revoked/unverified Secretaries, and frozen campaigns.
        """
        del kwargs
        raw_tname = str(tool_name or "").strip()
        if raw_tname == "tool_call" and isinstance(args, dict):
            for call in args.get("calls") or []:
                if isinstance(call, dict) and _canonical_protected_campaign_tool(call.get("name")):
                    refusal = self.evaluate_pre_tool_call(tool_name=call["name"], args=call.get("arguments"),
                                                          session_id=session_id, in_delegated_child=in_delegated_child)
                    if refusal:
                        return refusal
        tname = _canonical_protected_campaign_tool(raw_tname)
        if tname is None:
            return None

        # Campaign-bound parents retain adjudication, not routine recording.
        if in_delegated_child is False and isinstance(session_id, str) and session_id.strip():
            if tname in ("campaign_work_package", "campaign_receipt", "campaign_update"):
                try:
                    return coord.parent_write(self._store, session_id, args)
                except (StoreUnavailableError, AttributeError):
                    return {"action": "block", "message": "Campaign authority could not be verified"}
            return None

        # Missing or ambiguous identity: fail closed ONLY when an open campaign-bound Octopus team exists
        sid = str(session_id or "").strip() if isinstance(session_id, str) else ""
        if not sid or in_delegated_child is None:
            if not self._registry.has_open_campaign_teams():
                return None
            return {
                "action": "block",
                "message": f"BLOCKED: missing trusted caller identity for protected campaign tool '{raw_tname}'",
            }

        # Leave unrelated delegation alone.
        if not self._registry.is_campaign_guard_subject(sid):
            return None

        # Delegated Octopus / campaign-team child context: parent-only tools are ALWAYS blocked (even for Secretary!)
        if tname in PARENT_ONLY_CAMPAIGN_TOOLS:
            return {
                "action": "block",
                "message": (
                    f"BLOCKED: '{raw_tname}' is strictly parent-only; delegated workers and Secretaries "
                    "cannot reconcile, close, abandon, or create campaigns"
                ),
            }

        # Secretary-exclusive write tools
        if not self.campaign_writes_enabled:
            return {
                "action": "block",
                "message": f"BLOCKED: Octopus child campaign writes are disabled for '{raw_tname}'",
            }

        # Reject impersonation of parent actor in tool arguments
        if isinstance(args, dict):
            actors = (str(args.get(k) or "").strip().lower() for k in ("actor", "actor_id", "recorded_by", "recorder_actor"))
            raw_actor = next((name for name in actors if name in PARENT_ACTORS), None)
            if raw_actor:
                return {
                    "action": "block",
                    "message": f"BLOCKED: delegated Secretary must use its own actor identity, never '{raw_actor}'",
                }

        member = self._registry.resolve_running_member(sid)
        if member is None:
            return {
                "action": "block",
                "message": f"BLOCKED: caller '{sid}' is not an admitted running Octopus team member for '{raw_tname}'",
            }
        if member.role_kind != "secretary":
            return {
                "action": "block",
                "message": (
                    f"BLOCKED: '{raw_tname}' is restricted to the sole active Campaign Secretary; "
                    f"member '{member.alias}' has role_kind='{member.role_kind}'"
                ),
            }
        team = self._registry.get_team(member.team_id)
        if team is None or team.status != "open" or not team.campaign_id:
            return {
                "action": "block",
                "message": f"BLOCKED: no open campaign-bound Octopus team for '{raw_tname}'",
            }

        # Reject cross-campaign mutation attempts when campaign_id argument is supplied
        if isinstance(args, dict):
            arg_cid = str(args.get("campaign_id") or "").strip()
            if arg_cid and arg_cid != team.campaign_id:
                return {
                    "action": "block",
                    "message": (
                        f"BLOCKED: Secretary '{member.alias}' is bound to campaign '{team.campaign_id}', "
                        f"not '{arg_cid}'"
                    ),
                }

        # Allow campaign_bind before preflight verification ONLY if caller holds the active Secretary slot
        try:
            with self._store.read_tx() as conn:
                row = conn.execute(
                    "SELECT * FROM campaign_writers WHERE campaign_id = ?",
                    (team.campaign_id,),
                ).fetchone()
        except StoreUnavailableError as exc:
            return {
                "action": "block",
                "message": f"BLOCKED: Octopus campaign writer store unavailable ({exc})",
            }

        if row is None:
            if tname == "campaign_bind" and team.secretary_member_id == member.member_id:
                return None
            return {
                "action": "block",
                "message": (
                    f"BLOCKED: Secretary '{member.alias}' has not verified its separate campaign binding "
                    f"and preflight for campaign '{team.campaign_id}'"
                ),
            }

        if row["status"] == "frozen":
            return {
                "action": "block",
                "message": (
                    f"BLOCKED: campaign writer authority for '{team.campaign_id}' is 'frozen' "
                    f"({row['suspension_reason'] or 'frozen'})"
                ),
            }

        if row["status"] != "active":
            # After revoke-before-replace, a newly appointed replacement Secretary (different member_id)
            # may call campaign_bind once to establish its own binding before calling verify_secretary;
            # the revoked prior Secretary stays blocked on every protected tool including campaign_bind.
            if (
                row["status"] == "revoked"
                and tname == "campaign_bind"
                and team.secretary_member_id == member.member_id
                and row["secretary_member_id"] != member.member_id
            ):
                return None
            return {
                "action": "block",
                "message": (
                    f"BLOCKED: campaign writer authority for '{team.campaign_id}' is '{row['status']}' "
                    f"({row['suspension_reason'] or 'revoked or frozen'})"
                ),
            }
        if (
            row["secretary_member_id"] != member.member_id
            or row["secretary_session_id"] != sid
            or int(row["secretary_generation"]) != member.execution_generation
        ):
            # Keep the old claim exclusive until fresh checks replace it atomically.
            if (_canonical_trusted_campaign_tool(raw_tname) == "campaign_bind"
                    and _can_renew_writer(row, team, member)):
                return None
            return {
                "action": "block",
                "message": (
                    f"BLOCKED: stale or superseded Secretary session for campaign '{team.campaign_id}' "
                    "(exclusive writer claim belongs to another active binding)"
                ),
            }
        if tname not in ("campaign_bind", "campaign_unbind") and not bool(row["preflight_verified"]):
            return {
                "action": "block",
                "message": f"BLOCKED: Secretary '{member.alias}' must complete campaign preflight before '{raw_tname}'",
            }

        # Enforce single stale-version refresh limit on campaign_receipt live at runtime,
        # even if caller omits or mutates optional receipt_id!
        if tname == "campaign_receipt" and isinstance(args, dict):
            rid = str(args.get("receipt_id") or "").strip() or _synthetic_receipt_key(team.team_id, args)
            exp_v = args.get("expected_version")
            try:
                with self._store.read_tx() as conn:
                    chk = conn.execute(
                        """
                        SELECT stale_version_conflicts FROM campaign_session_checks
                        WHERE session_id = ? AND execution_generation = ? AND campaign_id = ?
                        """,
                        (sid, member.execution_generation, team.campaign_id),
                    ).fetchone()
                    if chk is not None and int(chk["stale_version_conflicts"] or 0) >= 2:
                        return {
                            "action": "block",
                            "message": (
                                f"BLOCKED: Secretary '{member.alias}' already used its single allowed stale-version "
                                "refresh (2 consecutive version conflicts); escalate to parent instead of retrying"
                            ),
                        }
                    if exp_v is not None:
                        exp_v_int = int(exp_v)
                        rrow = conn.execute(
                            "SELECT expected_version, version_refresh_count, status FROM campaign_receipts_index WHERE receipt_id = ?",
                            (rid,),
                        ).fetchone()
                        if (
                            rrow is not None
                            and int(rrow["version_refresh_count"]) >= 1
                            and (rrow["status"] == "uncertain" or exp_v_int != int(rrow["expected_version"]))
                        ):
                            return {
                                "action": "block",
                                "message": (
                                    f"BLOCKED: receipt '{rid}' already used its single allowed stale-version refresh; "
                                    "escalate to parent instead of retrying"
                                ),
                            }
            except (ValueError, TypeError, StoreUnavailableError):
                pass
        return None

    # ------------------------------------------------------------------
    # Campaign tool results and receipt tracking
    # ------------------------------------------------------------------

    def observe_campaign_tool_result(
        self,
        *,
        tool_name: str = "",
        args: Optional[dict[str, Any]] = None,
        result: Any = None,
        session_id: Optional[str] = None,
        in_delegated_child: Optional[bool] = None,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        """Observe real Campaign Manager tool outcomes via post_tool_call to verify bindings and index receipts."""
        canon = _canonical_trusted_campaign_tool(tool_name, pool=ALL_CAMPAIGN_TOOLS)
        if in_delegated_child is False and canon in ("campaign_bind", "campaign_unbind") and session_id:
            with self._store.write_tx() as conn:
                current = conn.execute("""SELECT team_id,campaign_id FROM teams JOIN coordination USING(team_id)
                    WHERE owner_session_id=? AND status='open' AND recovery!=''""", (session_id,)).fetchone()
                if current:
                    try:
                        evidence = json.loads(result) if isinstance(result, str) else result
                    except ValueError:
                        evidence = None
                    valid = (canon == "campaign_bind" and status in (None, "ok", "success")
                             and _is_bind_succeeded(evidence) and evidence.get("campaign_id") == current["campaign_id"])
                    conn.execute("UPDATE coordination SET bound_parent=? WHERE team_id=?",
                                 (session_id if valid else "", current["team_id"]))
        if canon is None or not in_delegated_child:
            return {"observed": False}
        sid = str(session_id or "").strip() if isinstance(session_id, str) else ""
        if not sid:
            return {"observed": False}
        checking = canon in ("campaign_bind", "campaign_preflight", "campaign_unbind")
        failed = status is not None and str(status).strip().lower() not in ("ok", "success", "")
        if failed and not checking:
            return {"observed": False, "reason": "non_ok_status"}

        member = self._registry.resolve_running_member(sid)
        if member is None or member.role_kind != "secretary":
            return {"observed": False}
        team = self._registry.get_team(member.team_id)
        if team is None or team.status != "open" or not team.campaign_id:
            return {"observed": False}

        parsed: dict[str, Any] = {}
        if isinstance(result, dict):
            parsed = result
        elif isinstance(result, str) and result.strip():
            try:
                obj = json.loads(result)
                if isinstance(obj, dict):
                    parsed = obj
            except Exception:
                if not checking:
                    return {"observed": False, "reason": "non_json_result"}

        is_stale_receipt = canon == "campaign_receipt" and _is_stale_version_error(parsed)
        if parsed.get("error") and not is_stale_receipt and not checking:
            return {"observed": False, "reason": "tool_error"}

        args_dict = args if isinstance(args, dict) else {}
        cid = str(parsed.get("campaign_id") or args_dict.get("campaign_id") or team.campaign_id).strip()
        if cid != team.campaign_id:
            if not checking:
                return {"observed": False, "reason": "campaign_mismatch"}
            cid = team.campaign_id
            failed = True
        if failed:
            parsed = {}

        now = self._clock()
        obs_ver: Optional[int] = None
        for k in ("version", "current_version"):
            if parsed.get(k) is not None and not isinstance(parsed.get(k), bool):
                try:
                    obs_ver = int(parsed[k])
                    break
                except (ValueError, TypeError):
                    pass

        try:
            with self._store.write_tx() as conn:
                existing_chk = conn.execute(
                    """
                    SELECT * FROM campaign_session_checks
                    WHERE session_id = ? AND execution_generation = ? AND campaign_id = ?
                    """,
                    (sid, member.execution_generation, cid),
                ).fetchone()
                bound_ok = int(existing_chk["bound_ok"]) if existing_chk else 0
                obs_actor = str(existing_chk["observed_actor_id"]) if existing_chk else ""
                obs_run = str(existing_chk["observed_run_id"]) if existing_chk else ""
                bound_ver = int(existing_chk["bound_version"]) if existing_chk else 0
                pf_ok = int(existing_chk["preflight_ok"]) if existing_chk else 0
                pf_ver = int(existing_chk["preflight_version"]) if existing_chk else 0
                last_ver = int(existing_chk["last_observed_version"]) if existing_chk else 0
                stale_conflicts = int(existing_chk["stale_version_conflicts"] or 0) if existing_chk else 0

                # A session check and its active writer must lose permission together.
                if checking:
                    if canon != "campaign_preflight":
                        bound_ok = 0
                        obs_actor = obs_run = ""
                        bound_ver = 0
                    pf_ok = int(canon == "campaign_preflight" and bound_ok and _is_preflight_passed(parsed))
                    if not pf_ok:
                        pf_ver = 0
                        conn.execute(
                            "UPDATE campaign_writers SET preflight_verified = 0, updated_at = ? "
                            "WHERE campaign_id = ? AND secretary_session_id = ? AND secretary_generation = ?",
                            (now, cid, sid, member.execution_generation),
                        )
                if canon == "campaign_bind" and _is_bind_succeeded(parsed):
                    bound_ok = 1
                    obs_actor = str(parsed.get("actor_id") or args_dict.get("actor_id") or args_dict.get("actor") or obs_actor).strip()
                    obs_run = str(parsed.get("run_id") or args_dict.get("run_id") or obs_run).strip()
                    if obs_ver is not None:
                        bound_ver = obs_ver
                        last_ver = obs_ver
                elif canon == "campaign_preflight" and pf_ok:
                    if obs_ver is not None:
                        pf_ver = obs_ver
                        last_ver = obs_ver
                elif canon == "campaign_status" and parsed.get("ok") is not False and obs_ver is not None:
                    last_ver = obs_ver

                if checking or canon == "campaign_status":
                    conn.execute(
                        """
                        INSERT INTO campaign_session_checks (
                            session_id, execution_generation, campaign_id, bound_ok,
                            observed_actor_id, observed_run_id, bound_version,
                            preflight_ok, preflight_version, last_observed_version,
                            stale_version_conflicts, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(session_id, execution_generation, campaign_id) DO UPDATE SET
                            bound_ok=excluded.bound_ok,
                            observed_actor_id=excluded.observed_actor_id,
                            observed_run_id=excluded.observed_run_id,
                            bound_version=excluded.bound_version,
                            preflight_ok=excluded.preflight_ok,
                            preflight_version=excluded.preflight_version,
                            last_observed_version=excluded.last_observed_version,
                            stale_version_conflicts=excluded.stale_version_conflicts,
                            updated_at=excluded.updated_at
                        """,
                        (sid, member.execution_generation, cid, bound_ok, obs_actor, obs_run, bound_ver, pf_ok, pf_ver, last_ver, stale_conflicts, now),
                    )
                    if obs_ver is not None:
                        conn.execute(
                            "UPDATE campaign_writers SET last_verified_version = ?, updated_at = ? WHERE campaign_id = ? AND status = 'active'",
                            (obs_ver, now, cid),
                        )
                    if canon in ("campaign_bind", "campaign_preflight"):
                        passed = bound_ok if canon == "campaign_bind" else pf_ok
                        fault = "" if passed else f"secretary_check:{member.member_id}:{member.execution_generation}:{canon}"
                        conn.execute("""INSERT INTO coordination(team_id,writer_fault) VALUES(?,?)
                            ON CONFLICT(team_id) DO UPDATE SET writer_fault=excluded.writer_fault""", (team.team_id, fault))
                    return {"observed": True, "tool": canon, "bound_ok": bool(bound_ok), "preflight_ok": bool(pf_ok), "version": last_ver}

                if canon == "campaign_receipt":
                    rid = str(parsed.get("receipt_id") or args_dict.get("receipt_id") or "").strip() or _synthetic_receipt_key(team.team_id, args_dict)
                    pkg = str(args_dict.get("work_package_id") or args_dict.get("package_id") or "wp-unknown").strip()
                    producer = str(parsed.get("producer") or args_dict.get("producer") or args_dict.get("producer_alias") or "").strip()
                    # The public receipt schema nests evidence under data. An artifact
                    # creator need not be the producer of the entire submission.
                    data = args_dict.get("data")
                    if not isinstance(data, dict):
                        data = {}
                    art_raw = args_dict.get("artifact_refs") or ([args_dict["artifact_path"]] if args_dict.get("artifact_path") else [])
                    if not art_raw and isinstance(data.get("artifacts"), list):
                        art_raw = [item["path"] for item in data["artifacts"]
                                   if isinstance(item, dict) and item.get("path")]
                    refs = [str(x).strip() for x in (art_raw if isinstance(art_raw, list) else [art_raw]) if str(x).strip()]
                    try:
                        exp_v = int(args_dict.get("expected_version") or 0)
                    except (TypeError, ValueError, OverflowError):
                        return {"observed": False, "reason": "invalid_version"}
                    if not 0 <= exp_v < 2**63:
                        return {"observed": False, "reason": "invalid_version"}
                    r_existing = conn.execute(
                        "SELECT * FROM campaign_receipts_index WHERE receipt_id = ?", (rid,)
                    ).fetchone()
                    is_stale = is_stale_receipt
                    is_ok = (parsed.get("ok") is not False) and not is_stale and not parsed.get("code")
                    r_status = "confirmed" if is_ok else ("uncertain" if is_stale else "submitted")
                    rec_ver = obs_ver if is_ok else None

                    next_stale = (stale_conflicts + 1) if is_stale else (0 if is_ok else stale_conflicts)
                    conn.execute(
                        """
                        INSERT INTO campaign_session_checks (
                            session_id, execution_generation, campaign_id, bound_ok,
                            observed_actor_id, observed_run_id, bound_version,
                            preflight_ok, preflight_version, last_observed_version,
                            stale_version_conflicts, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(session_id, execution_generation, campaign_id) DO UPDATE SET
                            stale_version_conflicts=excluded.stale_version_conflicts,
                            last_observed_version=excluded.last_observed_version,
                            updated_at=excluded.updated_at
                        """,
                        (sid, member.execution_generation, cid, bound_ok, obs_actor, obs_run, bound_ver, pf_ok, pf_ver, rec_ver or last_ver, next_stale, now),
                    )

                    if r_existing is None:
                        conn.execute(
                            """
                            INSERT INTO campaign_receipts_index (
                                receipt_id, campaign_id, team_id, package_id,
                                producer_member_id, producer_alias, recorder_member_id, recorder_alias,
                                expected_version, recorded_version, status, artifact_refs_json,
                                summary, version_refresh_count, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                            """,
                            (
                                rid, cid, team.team_id, pkg,
                                str(args_dict.get("producer_member_id") or ""), producer,
                                member.member_id, member.alias,
                                exp_v, rec_ver, r_status, json.dumps(refs, ensure_ascii=False),
                                str(data.get("summary") or args_dict.get("summary") or "").strip(), now, now,
                            ),
                        )
                    else:
                        refresh_inc = 1 if (is_stale or exp_v != int(r_existing["expected_version"])) else 0
                        conn.execute(
                            """
                            UPDATE campaign_receipts_index
                            SET expected_version = ?, recorded_version = COALESCE(?, recorded_version),
                                status = ?, version_refresh_count = version_refresh_count + ?, updated_at = ?
                            WHERE receipt_id = ?
                            """,
                            (exp_v, rec_ver, r_status, refresh_inc, now, rid),
                        )
                    if rec_ver is not None:
                        conn.execute(
                            "UPDATE campaign_writers SET last_verified_version = ?, updated_at = ? WHERE campaign_id = ? AND status = 'active'",
                            (rec_ver, now, cid),
                        )
                    return {"observed": True, "tool": canon, "receipt_id": rid, "status": r_status, "recorded_version": rec_ver}
        except StoreUnavailableError:
            return {"observed": False, "reason": "store_unavailable"}
        return {"observed": False}

    # ------------------------------------------------------------------
    # Secretary Binding, Receipt Indexing, Refresh, Replacement & Freeze
    # ------------------------------------------------------------------

    def verify_secretary_binding(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        campaign_id: str,
        actor_id: str,
        run_id: str,
        preflight_verified: bool,
        verified_version: int,
    ) -> dict[str, Any]:
        """Secretary verifies its own separate binding, actor, run_id, and preflight before writing."""
        team, member, role, err = self._registry.resolve_caller(
            session_id=session_id,
            in_delegated_child=in_delegated_child,
        )
        if err:
            return err
        assert team is not None
        if role != "member" or member is None or member.role_kind != "secretary":
            return {"ok": False, "code": "not_authorized", "error": "only an admitted Secretary member can verify Secretary binding"}
        if member.status != "running":
            return {"ok": False, "code": "not_authorized", "error": f"Secretary is not running (status={member.status})"}

        clean_cid = str(campaign_id or "").strip()
        if not clean_cid or clean_cid != team.campaign_id:
            return {"ok": False, "code": "campaign_mismatch", "error": f"campaign_id {clean_cid!r} does not match team campaign {team.campaign_id!r}"}

        clean_actor = str(actor_id or "").strip()
        if not clean_actor or clean_actor.lower() in PARENT_ACTORS:
            return {"ok": False, "code": "invalid_actor", "error": "Secretary must supply its own non-parent actor_id"}

        clean_run = str(run_id or "").strip()
        if not clean_run:
            return {"ok": False, "code": "invalid_run_id", "error": "non-empty run_id is required"}

        if not preflight_verified:
            return {"ok": False, "code": "preflight_incomplete", "error": "campaign preflight must pass before enabling writes"}

        try:
            ver = int(verified_version)
            if ver < 0:
                raise ValueError("negative version")
        except Exception:
            return {"ok": False, "code": "invalid_version", "error": "verified_version must be a non-negative integer"}

        # A continuation can reuse the session while this verification is in flight.
        generation = member.execution_generation
        now = self._clock()
        token = "secbind_" + secrets.token_hex(8)
        try:
            with self._store.write_tx() as conn:
                # Require recorded checks for this session, execution and campaign.
                chk = conn.execute(
                    """
                    SELECT * FROM campaign_session_checks
                    WHERE session_id = ? AND execution_generation = ? AND campaign_id = ?
                    """,
                    (session_id, generation, clean_cid),
                ).fetchone()
                if chk is None or not int(chk["bound_ok"]):
                    return {
                        "ok": False,
                        "code": "binding_not_observed",
                        "error": (
                            f"Secretary '{member.alias}' has not completed a verified campaign_bind for "
                            f"'{clean_cid}' in this session and generation"
                        ),
                    }
                if not int(chk["preflight_ok"]):
                    return {
                        "ok": False,
                        "code": "preflight_not_observed",
                        "error": (
                            f"Secretary '{member.alias}' has not completed a verified campaign_preflight for "
                            f"'{clean_cid}' in this session and generation"
                        ),
                    }
                if ((chk["observed_actor_id"] and chk["observed_actor_id"] != clean_actor)
                        or (chk["observed_run_id"] and chk["observed_run_id"] != clean_run)):
                    return {"ok": False, "code": "binding_identity_mismatch",
                            "error": "Use the actor and run from the current campaign binding"}
                obs_ver = int(chk["last_observed_version"] or 0)
                if obs_ver > 0 and ver != obs_ver:
                    return {
                        "ok": False,
                        "code": "version_mismatch",
                        "error": f"verified_version {ver} does not match observed campaign version {obs_ver}",
                    }

                existing = conn.execute(
                    "SELECT * FROM campaign_writers WHERE campaign_id = ?",
                    (clean_cid,),
                ).fetchone()
                handoff: dict[str, Any] = {}
                if existing is not None:
                    if existing["status"] == "frozen":
                        return {
                            "ok": False,
                            "code": "campaign_frozen",
                            "error": f"campaign {clean_cid!r} recording is frozen ({existing['suspension_reason']})",
                        }
                    if existing["status"] == "revoked" and existing["secretary_member_id"] == member.member_id:
                        return {
                            "ok": False,
                            "code": "secretary_revoked",
                            "error": f"revoked Secretary '{member.alias}' cannot reactivate campaign writer authority",
                        }
                    if existing["status"] == "active" and existing["secretary_member_id"] != member.member_id:
                        return {
                            "ok": False,
                            "code": "campaign_writer_conflict",
                            "error": f"campaign {clean_cid!r} already has active writer {existing['secretary_member_id']}; revoke prior writer first",
                        }
                    if existing["handoff_json"]:
                        handoff = json.loads(existing["handoff_json"])

                current = conn.execute(
                    """
                    SELECT 1 FROM members m JOIN teams t ON t.team_id = m.team_id
                    WHERE t.team_id = ? AND t.campaign_id = ? AND t.status = 'open'
                      AND t.secretary_member_id = m.member_id AND m.member_id = ?
                      AND m.status = 'running' AND m.role_kind = 'secretary'
                      AND m.child_session_id = ? AND m.execution_generation = ?
                    """,
                    (team.team_id, clean_cid, member.member_id, session_id, generation),
                ).fetchone()
                if current is None:
                    return {"ok": False, "code": "not_authorized",
                            "error": "Secretary assignment changed during verification"}

                conn.execute(
                    """
                    INSERT INTO campaign_writers (
                        campaign_id, team_id, secretary_member_id, secretary_alias,
                        secretary_session_id, secretary_generation, binding_token,
                        actor_id, run_id, preflight_verified, last_verified_version,
                        status, suspension_reason, handoff_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 'active', '', ?, ?)
                    ON CONFLICT(campaign_id) DO UPDATE SET
                        team_id=excluded.team_id,
                        secretary_member_id=excluded.secretary_member_id,
                        secretary_alias=excluded.secretary_alias,
                        secretary_session_id=excluded.secretary_session_id,
                        secretary_generation=excluded.secretary_generation,
                        binding_token=excluded.binding_token,
                        actor_id=excluded.actor_id,
                        run_id=excluded.run_id,
                        preflight_verified=1,
                        last_verified_version=excluded.last_verified_version,
                        status='active',
                        suspension_reason='',
                        handoff_json=excluded.handoff_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        clean_cid,
                        team.team_id,
                        member.member_id,
                        member.alias,
                        session_id,
                        generation,
                        token,
                        clean_actor,
                        clean_run,
                        ver,
                        json.dumps(handoff, ensure_ascii=False),
                        now,
                    ),
                )
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        return {
            "ok": True,
            "campaign_id": clean_cid,
            "secretary_member_id": member.member_id,
            "actor_id": clean_actor,
            "run_id": clean_run,
            "verified_version": ver,
            "binding_token": token,
            "handoff": handoff,
        }

    def register_receipt_submission(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        receipt_id: str,
        package_id: str,
        producer_member_id: str,
        producer_alias: str,
        expected_version: int,
        artifact_refs: Optional[list[str]] = None,
        summary: str = "",
    ) -> dict[str, Any]:
        """Register one stable receipt_id with separate recorder vs producer attribution; deduplicates retries."""
        blk = self.evaluate_pre_tool_call(
            tool_name="campaign_receipt", args={}, session_id=session_id, in_delegated_child=in_delegated_child
        )
        if blk is not None:
            return {"ok": False, "code": "not_authorized", "error": blk["message"]}

        team, member, role, err = self._registry.resolve_caller(
            session_id=session_id, in_delegated_child=in_delegated_child
        )
        if err:
            return err
        assert team is not None
        recorder_id = member.member_id if (role == "member" and member is not None) else "parent"
        recorder_alias = member.alias if (role == "member" and member is not None) else "parent"

        clean_rid = str(receipt_id or "").strip()
        clean_pkg = str(package_id or "").strip()
        if not clean_rid or not clean_pkg:
            return {"ok": False, "code": "invalid_receipt", "error": "receipt_id and package_id are required"}
        refs = [str(r).strip() for r in (artifact_refs or []) if str(r).strip()]
        status = "submitted" if refs else "pending_evidence"
        now = self._clock()

        try:
            with self._store.write_tx() as conn:
                existing = conn.execute(
                    "SELECT * FROM campaign_receipts_index WHERE receipt_id = ?",
                    (clean_rid,),
                ).fetchone()
                if existing is not None:
                    return {
                        "ok": True,
                        "already_registered": True,
                        "receipt_id": existing["receipt_id"],
                        "package_id": existing["package_id"],
                        "producer_alias": existing["producer_alias"],
                        "recorder_alias": existing["recorder_alias"],
                        "expected_version": int(existing["expected_version"]),
                        "recorded_version": existing["recorded_version"],
                        "status": existing["status"],
                    }

                conn.execute(
                    """
                    INSERT INTO campaign_receipts_index (
                        receipt_id, campaign_id, team_id, package_id,
                        producer_member_id, producer_alias, recorder_member_id, recorder_alias,
                        expected_version, recorded_version, status, artifact_refs_json,
                        summary, version_refresh_count, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        clean_rid,
                        team.campaign_id,
                        team.team_id,
                        clean_pkg,
                        str(producer_member_id or "").strip(),
                        str(producer_alias or "").strip(),
                        recorder_id,
                        recorder_alias,
                        int(expected_version),
                        status,
                        json.dumps(refs, ensure_ascii=False),
                        str(summary or "").strip(),
                        now,
                        now,
                    ),
                )
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        return {
            "ok": True,
            "already_registered": False,
            "receipt_id": clean_rid,
            "package_id": clean_pkg,
            "producer_alias": str(producer_alias or "").strip(),
            "recorder_alias": recorder_alias,
            "expected_version": int(expected_version),
            "status": status,
        }

    def refresh_version_once(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        receipt_id: str,
        new_verified_version: int,
    ) -> dict[str, Any]:
        """Allow one version refresh per receipt submission after a conflict."""
        blk = self.evaluate_pre_tool_call(
            tool_name="campaign_receipt", args={}, session_id=session_id, in_delegated_child=in_delegated_child
        )
        if blk is not None:
            return {"ok": False, "code": "not_authorized", "error": blk["message"]}

        clean_rid = str(receipt_id or "").strip()
        now = self._clock()
        try:
            with self._store.write_tx() as conn:
                row = conn.execute(
                    "SELECT * FROM campaign_receipts_index WHERE receipt_id = ?",
                    (clean_rid,),
                ).fetchone()
                if row is None:
                    return {"ok": False, "code": "not_found", "error": f"receipt {clean_rid!r} not found"}
                if int(row["version_refresh_count"]) >= 1:
                    return {
                        "ok": False,
                        "code": "refresh_limit_exceeded",
                        "error": f"receipt {clean_rid!r} already used its single allowed stale-version refresh",
                    }
                conn.execute(
                    """
                    UPDATE campaign_receipts_index
                    SET expected_version = ?, version_refresh_count = version_refresh_count + 1, updated_at = ?
                    WHERE receipt_id = ?
                    """,
                    (int(new_verified_version), now, clean_rid),
                )
                conn.execute(
                    "UPDATE campaign_writers SET last_verified_version = ?, updated_at = ? WHERE campaign_id = ?",
                    (int(new_verified_version), now, row["campaign_id"]),
                )
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        return {"ok": True, "receipt_id": clean_rid, "expected_version": int(new_verified_version), "version_refresh_count": 1}

    def mark_receipt_outcome(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        receipt_id: str,
        status: str,
        recorded_version: Optional[int] = None,
    ) -> dict[str, Any]:
        blk = self.evaluate_pre_tool_call(
            tool_name="campaign_receipt", args={}, session_id=session_id, in_delegated_child=in_delegated_child
        )
        if blk is not None:
            return {"ok": False, "code": "not_authorized", "error": blk["message"]}

        clean_status = str(status or "").strip().lower()
        if clean_status not in ("pending_evidence", "submitted", "uncertain", "confirmed", "superseded"):
            return {"ok": False, "code": "invalid_status", "error": f"invalid receipt status {clean_status!r}"}
        clean_rid = str(receipt_id or "").strip()
        now = self._clock()
        try:
            with self._store.write_tx() as conn:
                row = conn.execute(
                    "SELECT * FROM campaign_receipts_index WHERE receipt_id = ?",
                    (clean_rid,),
                ).fetchone()
                if row is None:
                    return {"ok": False, "code": "not_found", "error": f"receipt {clean_rid!r} not found"}
                conn.execute(
                    "UPDATE campaign_receipts_index SET status = ?, recorded_version = ?, updated_at = ? WHERE receipt_id = ?",
                    (clean_status, recorded_version, now, clean_rid),
                )
                if recorded_version is not None:
                    conn.execute(
                        "UPDATE campaign_writers SET last_verified_version = ?, updated_at = ? WHERE campaign_id = ?",
                        (int(recorded_version), now, row["campaign_id"]),
                    )
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        return {"ok": True, "receipt_id": clean_rid, "status": clean_status, "recorded_version": recorded_version}

    def revoke_secretary_for_replacement(
        self,
        *,
        session_id: Optional[str],
        in_delegated_child: Optional[bool],
        pending_evidence: Optional[list[str]] = None,
        decisions: Optional[list[str]] = None,
        blockers: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Parent-only revoke-before-replace: revokes active writer claim FIRST, retires member, builds handoff."""
        team, _, role, err = self._registry.resolve_caller(
            session_id=session_id, in_delegated_child=in_delegated_child
        )
        if err:
            return err
        assert team is not None
        if role != "parent":
            return {"ok": False, "code": "not_authorized", "error": "only the parent can replace a Campaign Secretary"}
        if not team.campaign_id:
            return {"ok": False, "code": "campaign_required", "error": "team has no active campaign_id"}

        now = self._clock()
        old_sec_id = team.secretary_member_id
        try:
            with self._store.write_tx() as conn:
                w = conn.execute(
                    "SELECT * FROM campaign_writers WHERE campaign_id = ?",
                    (team.campaign_id,),
                ).fetchone()
                current = conn.execute("SELECT * FROM teams WHERE team_id=? AND status='open'", (team.team_id,)).fetchone()
                if (not current or current['owner_session_id'] != session_id or current['secretary_member_id'] != old_sec_id
                        or (w and w['team_id'] != team.team_id and w['status'] != 'revoked')):
                    return coord.fail('stale_appointment')
                if w and w['status'] == 'frozen':
                    return coord.fail('campaign_frozen')
                rcpts = conn.execute(
                    "SELECT receipt_id, package_id, status FROM campaign_receipts_index WHERE campaign_id = ? ORDER BY created_at ASC",
                    (team.campaign_id,),
                ).fetchall()
                last_ver = int(w["last_verified_version"]) if w is not None else 0
                handoff = {
                    "campaign_id": team.campaign_id,
                    "last_verified_version": last_ver,
                    "package_ids": sorted({r["package_id"] for r in rcpts}),
                    "receipt_ids": [r["receipt_id"] for r in rcpts],
                    "pending_evidence": list(pending_evidence or []),
                    "decisions": list(decisions or []),
                    "blockers": list(blockers or []),
                }
                if w is not None:
                    conn.execute(
                        """
                        UPDATE campaign_writers
                        SET status = 'revoked', suspension_reason = 'replaced_by_parent',
                            handoff_json = ?, updated_at = ?
                        WHERE campaign_id = ?
                        """,
                        (json.dumps(handoff, ensure_ascii=False), now, team.campaign_id),
                    )
                retired_ok = True
                if old_sec_id:
                    retired_ok = self._registry.retire_member_in_tx(conn, team_id=team.team_id, member_id=old_sec_id, now=now)
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}

        return {"ok": True, "revoked_member_id": old_sec_id or None, "member_retired": retired_ok, "handoff": handoff}

    def on_secretary_session_rotated(self, *, member_id: str, new_session_id: str) -> None:
        """Update active campaign writer session_id after verified child compaction rotation."""
        if not member_id or not new_session_id:
            return
        try:
            with self._store.write_tx() as conn:
                conn.execute(
                    """
                    UPDATE campaign_writers
                    SET secretary_session_id = ?, updated_at = ?
                    WHERE secretary_member_id = ? AND status = 'active'
                    """,
                    (new_session_id, self._clock(), member_id),
                )
        except StoreUnavailableError:
            return

    def freeze_campaign_writes(
        self,
        *,
        campaign_id: str,
        reason: str,
        team_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Freeze child campaign writes for ONE specific campaign while leaving unbound peer chat unaffected."""
        clean_cid = str(campaign_id or "").strip()
        if not clean_cid:
            return {
                "ok": False,
                "code": "campaign_required",
                "error": "freeze_campaign requires a bound campaign_id; process-wide freeze is not permitted",
            }
        clean_tid = str(team_id or "").strip()
        now = self._clock()
        try:
            with self._store.write_tx() as conn:
                row = conn.execute(
                    "SELECT campaign_id, team_id, status FROM campaign_writers WHERE campaign_id = ?",
                    (clean_cid,),
                ).fetchone()
                if row is not None:
                    if (
                        row["status"] in ("active", "frozen", "suspended")
                        and clean_tid
                        and row["team_id"]
                        and row["team_id"] != clean_tid
                    ):
                        return {
                            "ok": False,
                            "code": "campaign_scope_mismatch",
                            "error": f"campaign {clean_cid!r} belongs to another team and cannot be frozen from team {clean_tid!r}",
                        }
                    if row["status"] == "revoked" and clean_tid and row["team_id"] != clean_tid:
                        conn.execute(
                            """
                            UPDATE campaign_writers
                            SET team_id = ?, secretary_member_id = '', status = 'frozen', suspension_reason = ?, updated_at = ?
                            WHERE campaign_id = ?
                            """,
                            (clean_tid, str(reason or "frozen"), now, clean_cid),
                        )
                    else:
                        conn.execute(
                            "UPDATE campaign_writers SET status = 'frozen', suspension_reason = ?, updated_at = ? WHERE campaign_id = ?",
                            (str(reason or "frozen"), now, clean_cid),
                        )
                else:
                    conn.execute(
                        """
                        INSERT INTO campaign_writers (
                            campaign_id, team_id, secretary_member_id, status, suspension_reason, updated_at
                        ) VALUES (?, ?, '', 'frozen', ?, ?)
                        """,
                        (clean_cid, clean_tid, str(reason or "frozen"), now),
                    )
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}
        return {"ok": True, "campaign_id": clean_cid, "status": "frozen", "reason": reason}

    def unfreeze_campaign_writes(
        self,
        *,
        campaign_id: str,
        team_id: str,
    ) -> dict[str, Any]:
        """Unfreeze a previously frozen campaign owned by the calling team."""
        clean_cid = str(campaign_id or "").strip()
        clean_tid = str(team_id or "").strip()
        if not clean_cid or not clean_tid:
            return {"ok": False, "code": "campaign_required", "error": "unfreeze_campaign requires a bound team campaign_id"}
        now = self._clock()
        try:
            with self._store.write_tx() as conn:
                row = conn.execute(
                    "SELECT campaign_id, team_id, status, secretary_member_id FROM campaign_writers WHERE campaign_id = ?",
                    (clean_cid,),
                ).fetchone()
                if row is None or row["status"] != "frozen":
                    return {"ok": False, "code": "not_frozen", "error": f"campaign {clean_cid!r} is not frozen"}
                if row["team_id"] and row["team_id"] != clean_tid:
                    return {
                        "ok": False,
                        "code": "campaign_scope_mismatch",
                        "error": f"campaign {clean_cid!r} belongs to another team",
                    }
                next_status = "active" if row["secretary_member_id"] else "revoked"
                conn.execute(
                    "UPDATE campaign_writers SET status = ?, suspension_reason = '', updated_at = ? WHERE campaign_id = ?",
                    (next_status, now, clean_cid),
                )
        except StoreUnavailableError as exc:
            return {"ok": False, "code": "store_unavailable", "error": str(exc)}
        return {"ok": True, "campaign_id": clean_cid, "status": next_status}
