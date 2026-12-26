"""Hermes Octopus native plugin entry point.

Uses ONLY documented public Hermes plugin registration interfaces (ctx.register_tool,
ctx.register_hook, ctx.register_middleware, ctx.register_skill, ctx.on_unload,
ctx.get_config, ctx.in_delegated_child, ctx.state.sdk_data_dir / ctx.state.data_dir,
ctx.sessions.identity, ctx.inject_message, ctx.profile_name).
Zero imports from Hermes core, zero tool overrides, zero monkey-patching.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from .octopus import coordination as coord
from .octopus.campaign import CampaignGuard
from .octopus.delivery import DeliveryEngine, DeliveryPolicy
from .octopus.store import OctopusStore, StoreUnavailableError
from .octopus.teams import EXPLICIT_FINALIZE_CLOSE_REASONS, TeamRegistry

_PLUGIN_DIR = Path(__file__).resolve().parent


_SKILL_NAME = "hermes-octopus-mode"
_SKILL_DESCRIPTION = "Use on request for direct messages between Hermes workers."


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _resolve_db_path(ctx: Any) -> tuple[Optional[str], bool]:
    """Return (db_path_or_None, is_explicit_user_config); refuses silent :memory: fallback."""
    explicit = str(ctx.get_config("db_path", "") or "").strip()
    if explicit:
        return explicit, True
    try:
        st = getattr(ctx, "state", None)
        if callable(st):
            st = st()
        if st is not None:
            for attr in ("sdk_data_dir", "data_dir"):
                data_dir = getattr(st, attr, None)
                if isinstance(data_dir, (str, Path)) and str(data_dir).strip():
                    return str(Path(data_dir) / "octopus.sqlite3"), False
    except Exception:
        pass
    return None, False


def _resolve_session_key(ctx: Any) -> str:
    sessions = getattr(ctx, "sessions", None)
    if sessions is not None:
        id_fn = getattr(sessions, "identity", None)
        if callable(id_fn):
            try:
                rec = id_fn()
                if isinstance(rec, dict) and isinstance(rec.get("key"), str):
                    return rec["key"].strip()
            except Exception:
                pass
    return ""


def _resolve_profile_name(ctx: Any) -> str:
    try:
        prof = getattr(ctx, "profile_name", None)
        if callable(prof):
            prof = prof()
        if isinstance(prof, str):
            return prof.strip()
    except Exception:
        pass
    return ""


def _load_policy(ctx: Any) -> tuple[Optional[DeliveryPolicy], Optional[str]]:
    try:
        policy = DeliveryPolicy(
            delivery_enabled=bool(ctx.get_config("delivery_enabled", True)),
            max_body_bytes=int(ctx.get_config("max_body_bytes", 4096)),
            max_outstanding_per_recipient=int(ctx.get_config("max_outstanding_per_recipient", 16)),
            max_deliveries_per_team=int(ctx.get_config("max_deliveries_per_team", 64)),
            max_reply_depth=int(ctx.get_config("max_reply_depth", 8)),
            max_retries=int(ctx.get_config("max_retries", 3)),
            lease_seconds=float(ctx.get_config("lease_seconds", 30.0)),
            retention_seconds=float(ctx.get_config("retention_seconds", 3600.0)),
            observation_log_path=str(ctx.get_config("observation_log_path", "") or ""),
        )
        return policy, None
    except Exception as exc:
        return None, f"invalid Octopus policy limits: {exc}"


def register(ctx: Any) -> None:
    """Register bundled skill, Octopus tools, lifecycle/guard hooks, and llm_request middleware."""
    skill_path = _PLUGIN_DIR / "skills" / _SKILL_NAME / "SKILL.md"
    ctx.register_skill(
        name=_SKILL_NAME,
        path=skill_path,
        description=_SKILL_DESCRIPTION,
        frontmatter={"name": _SKILL_NAME, "description": _SKILL_DESCRIPTION},
    )

    policy, policy_error = _load_policy(ctx)
    res_ttl = ctx.get_config("reservation_ttl_seconds", 300.0)
    try:
        res_ttl_f = float(res_ttl)
        if res_ttl_f <= 0:
            raise ValueError("reservation_ttl_seconds must be positive")
    except Exception as exc:
        policy_error = policy_error or f"invalid reservation_ttl_seconds: {exc}"
        res_ttl_f = 300.0

    store_error: Optional[str] = None
    db_path, is_explicit_db_path = _resolve_db_path(ctx)
    store: Optional[OctopusStore] = None
    if db_path is None:
        store_error = "durable plugin data directory unavailable (refusing silent :memory: fallback)"
    else:
        try:
            store = OctopusStore(db_path, explicit_path=is_explicit_db_path)
        except StoreUnavailableError as exc:
            store_error = str(exc)

    registry = TeamRegistry(store=store, reservation_ttl_seconds=res_ttl_f) if store is not None else None
    delivery = DeliveryEngine(registry, policy, store=store) if (registry is not None and policy is not None) else None
    campaign_writes_enabled = bool(ctx.get_config("campaign_writes_enabled", True))
    campaign = (
        CampaignGuard(registry, store=store, campaign_writes_enabled=campaign_writes_enabled)
        if registry is not None
        else None
    )

    # ------------------------------------------------------------------
    # Tool Handlers (override=False strictly enforced)
    # ------------------------------------------------------------------

    def handle_octopus_team(args: Any, *, session_id: Any = None, conversation_id: Any = None, **kwargs: Any) -> str:
        del kwargs
        if policy_error:
            return _dump({"ok": False, "code": "invalid_policy", "error": policy_error})
        if store_error or registry is None or delivery is None or campaign is None:
            return _dump({"ok": False, "code": "store_unavailable", "error": store_error or "store not initialized"})
        args = args if isinstance(args, dict) else {}
        action = str(args.get("action") or "").strip().lower()
        in_child = bool(ctx.in_delegated_child())

        if action in ("resolve", "inspect", "recover_writer", "ack_event", "end_wave", "resume_wave"):
            result = coord.control(store, session_id, in_child, args, _resolve_session_key(ctx))
            if result.get("ok") and (action == "resume_wave" or result.get("decision") == "transfer"):
                coord.check_parent(store, ctx, session_id)
            return _dump(result)
        if action == "open":
            return _dump(
                registry.open_team(
                    session_id=session_id,
                    in_delegated_child=in_child,
                    conversation_id=conversation_id,
                    owner_session_key=_resolve_session_key(ctx),
                    profile_name=_resolve_profile_name(ctx),
                    activation_mode=str(args.get("activation_mode") or "explicit"),
                    objective=str(args.get("objective") or ""),
                    campaign_id=args.get("campaign_id"),
                )
            )
        if action == "reserve":
            return _dump(
                registry.reserve_member(
                    session_id=session_id,
                    in_delegated_child=in_child,
                    alias=args.get("alias", ""),
                    purpose=args.get("purpose", ""),
                    write_scope=args.get("write_scope"),
                    expected_route=args.get("expected_route"),
                    role_kind=str(args.get("role_kind") or "worker"),
                    team_id=args.get("team_id"),
                )
            )
        if action == "revise":
            return _dump(
                registry.revise_member(
                    session_id=session_id,
                    in_delegated_child=in_child,
                    member=args.get("member", ""),
                    purpose=args.get("purpose"),
                    write_scope=args.get("write_scope"),
                    team_id=args.get("team_id"),
                )
            )
        if action == "retire":
            team, _, role, err = registry.resolve_caller(session_id=session_id, in_delegated_child=in_child)
            if err:
                return _dump(err)
            if role != "parent" or team is None:
                return _dump({"ok": False, "code": "not_authorized", "error": "delegated children cannot retire teammates"})
            # The registry checks pending work inside the retirement transaction.
            res = registry.retire_member(
                session_id=session_id,
                in_delegated_child=in_child,
                member=args.get("member", ""),
                team_id=args.get("team_id"),
                force=args.get("force") is True,
            )
            if res.get("ok") and res.get("member_id"):
                delivery.revoke_member(res["member_id"])
            return _dump(res)
        if action == "close":
            team, _, role, err = registry.resolve_caller(
                session_id=session_id,
                in_delegated_child=in_child,
                allow_suspended_parent=True,
            )
            if err:
                return _dump(err)
            if role != "parent" or team is None:
                return _dump({"ok": False, "code": "not_authorized", "error": "delegated children cannot close teams"})
            res = registry.close_team(
                session_id=session_id,
                in_delegated_child=in_child,
                team_id=args.get("team_id"),
                force=args.get("force") is True,
                reason=args.get("reason"),
            )
            if res.get("ok") and res.get("team_id"):
                delivery.revoke_team(res["team_id"])
            return _dump(res)
        if action == "verify_secretary":
            return _dump(
                campaign.verify_secretary_binding(
                    session_id=session_id,
                    in_delegated_child=in_child,
                    campaign_id=str(args.get("campaign_id") or ""),
                    actor_id=str(args.get("actor_id") or ""),
                    run_id=str(args.get("run_id") or ""),
                    preflight_verified=bool(args.get("preflight_verified", False)),
                    verified_version=int(args.get("verified_version", 0)),
                )
            )
        if action == "replace_secretary":
            res = campaign.revoke_secretary_for_replacement(
                session_id=session_id,
                in_delegated_child=in_child,
                pending_evidence=args.get("pending_evidence"),
                decisions=args.get("decisions"),
                blockers=args.get("blockers"),
            )
            if res.get("ok") and res.get("revoked_member_id"):
                delivery.revoke_member(res["revoked_member_id"])
            return _dump(res)
        if action == "freeze_campaign":
            team, _, role, err = registry.resolve_caller(session_id=session_id, in_delegated_child=in_child)
            if err:
                return _dump(err)
            if role != "parent" or team is None:
                return _dump({"ok": False, "code": "not_authorized", "error": "only the parent can freeze campaign writes"})
            if not team.campaign_id:
                return _dump({"ok": False, "code": "no_campaign_bound", "error": "freeze_campaign requires an open campaign-bound team"})
            req_cid = str(args.get("campaign_id") or "").strip()
            if req_cid and req_cid != team.campaign_id:
                return _dump({
                    "ok": False,
                    "code": "campaign_scope_mismatch",
                    "error": f"team is bound to campaign {team.campaign_id!r}, not {req_cid!r}",
                })
            reason = str(args.get("reason") or "parent_frozen").strip()
            return _dump(campaign.freeze_campaign_writes(campaign_id=team.campaign_id, team_id=team.team_id, reason=reason))
        if action == "unfreeze_campaign":
            team, _, role, err = registry.resolve_caller(session_id=session_id, in_delegated_child=in_child)
            if err:
                return _dump(err)
            if role != "parent" or team is None:
                return _dump({"ok": False, "code": "not_authorized", "error": "only the parent can unfreeze campaign writes"})
            if not team.campaign_id:
                return _dump({"ok": False, "code": "no_campaign_bound", "error": "unfreeze_campaign requires an open campaign-bound team"})
            req_cid = str(args.get("campaign_id") or "").strip()
            if req_cid and req_cid != team.campaign_id:
                return _dump({
                    "ok": False,
                    "code": "campaign_scope_mismatch",
                    "error": f"team is bound to campaign {team.campaign_id!r}, not {req_cid!r}",
                })
            return _dump(campaign.unfreeze_campaign_writes(campaign_id=team.campaign_id, team_id=team.team_id))
        return _dump(
            {
                "ok": False,
                "code": "invalid_action",
                "error": (
                    "action must be one of open, reserve, revise, retire, close, resolve, inspect, "
                    "recover_writer, ack_event, end_wave, resume_wave, "
                    "verify_secretary, replace_secretary, freeze_campaign, unfreeze_campaign"
                ),
            }
        )

    def handle_octopus_roster(args: Any, *, session_id: Any = None, conversation_id: Any = None, **kwargs: Any) -> str:
        del args, kwargs
        if policy_error:
            return _dump({"ok": False, "code": "invalid_policy", "error": policy_error})
        if store_error or registry is None:
            return _dump({"ok": False, "code": "store_unavailable", "error": store_error or "store not initialized"})
        return _dump(
            registry.get_roster(
                session_id=session_id,
                in_delegated_child=bool(ctx.in_delegated_child()),
                conversation_id=conversation_id,
            )
        )

    def handle_octopus_send(args: Any, *, session_id: Any = None, **kwargs: Any) -> str:
        del kwargs
        if policy_error:
            return _dump({"ok": False, "code": "invalid_policy", "error": policy_error})
        if store_error or delivery is None:
            return _dump({"ok": False, "code": "store_unavailable", "error": store_error or "delivery engine not loaded"})
        args = args if isinstance(args, dict) else {}
        result = delivery.send_message(
            session_id=session_id,
            in_delegated_child=bool(ctx.in_delegated_child()),
            to=args.get("to", ""),
            request_id=args.get("request_id", ""),
            kind=args.get("kind", "question"),
            body=args.get("body", ""),
            expected_assignment_revision=args.get("expected_assignment_revision"),
            evidence=args.get("evidence"),
            reply_to=args.get("reply_to"),
        )
        if result.get("ok"):
            if ctx.in_delegated_child():
                coord.check_worker(store, registry, ctx, session_id)
            else:
                coord.check_parent(store, ctx, session_id)
        return _dump(result)

    def handle_octopus_ack(args: Any, *, session_id: Any = None, **kwargs: Any) -> str:
        del kwargs
        if store_error or delivery is None:
            return _dump({"ok": False, "code": "store_unavailable", "error": store_error or "delivery engine not loaded"})
        args = args if isinstance(args, dict) else {}
        return _dump(
            delivery.ack_message(
                session_id=session_id,
                in_delegated_child=bool(ctx.in_delegated_child()),
                msg_id=args.get("msg_id", ""),
                disposition=args.get("disposition"),
            )
        )

    def handle_octopus_inbox(args: Any, *, session_id: Any = None, **kwargs: Any) -> str:
        del kwargs
        if store_error or delivery is None:
            return _dump({"ok": False, "code": "store_unavailable", "error": store_error or "delivery engine not loaded"})
        args = args if isinstance(args, dict) else {}
        return _dump(
            delivery.read_inbox(
                session_id=session_id,
                in_delegated_child=bool(ctx.in_delegated_child()),
                msg_id=args.get("msg_id"),
                include_acknowledged=bool(args.get("include_acknowledged", False)),
            )
        )

    def handle_octopus_status(args: Any, *, session_id: Any = None, **kwargs: Any) -> str:
        del args, kwargs
        if store_error or delivery is None:
            return _dump({"ok": False, "code": "store_unavailable", "error": store_error or "delivery engine not loaded"})
        return _dump(
            delivery.get_status(
                session_id=session_id,
                in_delegated_child=bool(ctx.in_delegated_child()),
            )
        )

    tool_specs = [
        (
            "octopus_team",
            "Parent manages team membership and closure. An appointed Secretary verifies its own campaign binding. Campaign-bound recording requires a Secretary or explicit recovery.",
            {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "open",
                            "reserve",
                            "revise",
                            "retire",
                            "close",
                            "resolve", "inspect", "recover_writer", "ack_event", "end_wave", "resume_wave",
                            "verify_secretary",
                            "replace_secretary",
                            "freeze_campaign",
                            "unfreeze_campaign",
                        ],
                    },
                    "alias": {"type": "string", "description": "Task-specific worker display name (unique in open team)."},
                    "purpose": {"type": "string", "description": "Concise worker responsibility."},
                    "write_scope": {"type": "array", "items": {"type": "string"}, "description": "Disjoint writable paths (empty = read-only)."},
                    "role_kind": {"type": "string", "enum": ["worker", "secretary"], "description": "Member role kind (worker or dedicated campaign secretary)."},
                    "activation_mode": {"type": "string", "enum": ["explicit", "persistent", "runtime"], "description": "Explicit activation reason."},
                    "objective": {"type": "string", "description": "The user's objective in their own words."},
                    "campaign_id": {"type": "string", "description": "Optional active campaign identifier."},
                    "reason": {"type": "string", "description": "Required for decisions and forced close (up to 512 characters)."},
                    "notice": {"type": "string", "description": "Current notice ID returned by status."},
                    "msg_id": {"type": "string", "description": "Message for inspect or resolve."},
                    "decision": {"type": "string", "enum": ["accepted", "waived", "superseded", "transfer"]},
                    "expected_route": {"type": "object", "description": "Optional expected route metadata."},
                    "member": {"type": "string", "description": "Member alias or member_id for revise/retire."},
                    "team_id": {"type": "string", "description": "Optional team_id."},
                    "force": {"type": "boolean", "description": "Optional override for retire/close when unresolved questions exist."},
                    "actor_id": {"type": "string", "description": "Secretary actor identity for verify_secretary."},
                    "run_id": {"type": "string", "description": "Secretary run identity for verify_secretary."},
                    "preflight_verified": {"type": "boolean", "description": "Whether Secretary preflight passed."},
                    "verified_version": {"type": "integer", "description": "Campaign version verified by Secretary."},
                    "pending_evidence": {"type": "array", "items": {"type": "string"}, "description": "Pending evidence paths for Secretary replacement handoff."},
                    "decisions": {"type": "array", "items": {"type": "string"}, "description": "Controlling decisions for Secretary replacement handoff."},
                    "blockers": {"type": "array", "items": {"type": "string"}, "description": "Open blockers for Secretary replacement handoff."},
                },
                "required": ["action"],
            },
            handle_octopus_team,
        ),
        (
            "octopus_roster",
            "List visible teammates, roles, responsibilities, assignment revisions, and availability in the current Octopus team.",
            {"type": "object", "properties": {}},
            handle_octopus_roster,
        ),
        (
            "octopus_send",
            "Send an attributed peer message or linked reply directly to a bound teammate without parent relay.",
            {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Recipient alias or immutable member_id."},
                    "request_id": {"type": "string", "description": "Caller-chosen idempotency key for this logical send."},
                    "kind": {"type": "string", "enum": ["question", "answer", "evidence", "status", "escalation", "verification", "material", "submission"]},
                    "body": {"type": "string", "description": "Bounded peer message body."},
                    "expected_assignment_revision": {"type": "integer", "description": "Optional observed recipient assignment revision."},
                    "evidence": {"type": "array", "items": {"type": "string"}, "description": "Optional concise evidence pointers."},
                    "reply_to": {"type": "string", "description": "Optional msg_id being answered (atomically acknowledges it)."},
                },
                "required": ["to", "request_id", "kind", "body"],
            },
            handle_octopus_send,
        ),
        (
            "octopus_ack",
            "Explicitly acknowledge receipt of a delivered peer message ID (or parent disposition adjudication); acknowledgement does not approve content.",
            {
                "type": "object",
                "properties": {
                    "msg_id": {"type": "string", "description": "Message ID observed in peer mail or team status."},
                    "disposition": {"type": "string", "enum": ["open", "answered", "escalated", "withdrawn"]},
                },
                "required": ["msg_id"],
            },
            handle_octopus_ack,
        ),
        (
            "octopus_inbox",
            "Recovery-only read of pending peer messages, or lookup of an acknowledged message by msg_id reference (never use as a polling loop).",
            {
                "type": "object",
                "properties": {
                    "msg_id": {"type": "string", "description": "Optional specific msg_id to retrieve by reference (including acknowledged notes)."},
                    "include_acknowledged": {"type": "boolean", "description": "Optional: include previously acknowledged messages."},
                },
            },
            handle_octopus_inbox,
        ),
        (
            "octopus_status",
            "Inspect metadata-only delivery states, unresolved questions, and member suspensions (sender's own messages or parent team overview).",
            {"type": "object", "properties": {}},
            handle_octopus_status,
        ),
    ]

    for name, desc, params, handler in tool_specs:
        ctx.register_tool(
            name=name,
            toolset="octopus",
            schema={"name": name, "description": desc, "parameters": params},
            handler=handler,
            description=desc,
            override=False,
        )

    # ------------------------------------------------------------------
    # Lifecycle, Guard & Observer Hooks + LLM Request Middleware
    # ------------------------------------------------------------------

    def _pre_tool_call(*, tool_name: Any = "", args: Any = None, session_id: Any = None, **kwargs: Any) -> Any:
        if campaign is None:
            return None
        if tool_name == "delegate_task" and not ctx.in_delegated_child():
            return coord.delegation_guard(store, session_id, args if isinstance(args, dict) else {})
        return campaign.evaluate_pre_tool_call(
            tool_name=str(tool_name or ""),
            args=args if isinstance(args, dict) else {},
            session_id=session_id,
            in_delegated_child=bool(ctx.in_delegated_child()),
            **kwargs,
        )

    ctx.register_hook("pre_tool_call", _pre_tool_call)

    def _on_tool_start(**kwargs: Any) -> None:
        if registry is not None:
            registry.on_tool_start(**kwargs)

    def _on_subagent_start(**kwargs: Any) -> Any:
        if registry is not None:
            return registry.on_subagent_start(**kwargs)
        return None

    def _on_post_tool_call(**kwargs: Any) -> Any:
        if registry is None:
            return None
        res = registry.on_post_tool_call(**kwargs)
        if delivery is not None:
            for mid in res.get("revoked_member_ids") or []:
                delivery.revoke_member(mid)
        if campaign is not None:
            observation = campaign.observe_campaign_tool_result(
                tool_name=str(kwargs.get("tool_name") or ""),
                args=kwargs.get("args") if isinstance(kwargs.get("args"), dict) else {},
                result=kwargs.get("result"),
                session_id=kwargs.get("session_id"),
                in_delegated_child=bool(ctx.in_delegated_child()),
                status=kwargs.get("status"),
            )
            if observation.get("tool") in ("campaign_bind", "campaign_preflight"):
                coord.check_worker(store, registry, ctx, kwargs.get("session_id"))
        return res

    def _on_subagent_stop(**kwargs: Any) -> Any:
        if registry is not None:
            result = registry.on_subagent_stop(**kwargs)
            if result.get("decision") == "finished":
                coord.check_worker(store, registry, ctx, kwargs.get("child_session_id"))
            return result
        return None

    def _on_post_compaction(**kwargs: Any) -> Any:
        if registry is None:
            return None
        res = registry.on_post_compaction(**kwargs)
        if campaign is not None and res.get("decision") == "child_rotated" and res.get("member_id"):
            new_sid = str(kwargs.get("session_id") or "").strip()
            if new_sid:
                campaign.on_secretary_session_rotated(member_id=res["member_id"], new_session_id=new_sid)
        return res

    ctx.register_hook("on_tool_start", _on_tool_start)
    ctx.register_hook("subagent_start", _on_subagent_start)
    ctx.register_hook("post_tool_call", _on_post_tool_call)
    ctx.register_hook("subagent_stop", _on_subagent_stop)
    ctx.register_hook("post_compaction", _on_post_compaction)

    def _on_boundary(*, session_id: Any = None, old_session_id: Any = None, deleted_ids: Any = None, **kwargs: Any) -> None:
        del kwargs
        if registry is None:
            return
        res = registry.on_session_boundary(session_id=session_id, old_session_id=old_session_id, deleted_ids=deleted_ids)
        if delivery is not None:
            for tid in res.get("closed_teams") or []:
                delivery.revoke_team(tid)
            for mid in res.get("stopped_members") or []:
                delivery.revoke_member(mid)

    for event_name in ("on_session_reset", "on_session_delete"):
        ctx.register_hook(event_name, _on_boundary)

    def _on_finalize(
        *,
        session_id: Any = None,
        old_session_id: Any = None,
        deleted_ids: Any = None,
        reason: Any = None,
        **kwargs: Any,
    ) -> None:
        """Close on explicit user reset/close reasons; suspend & preserve mail on disconnects/reaps/shutdowns."""
        del kwargs
        if registry is None:
            return
        clean_reason = str(reason or "").strip().lower()
        if clean_reason in EXPLICIT_FINALIZE_CLOSE_REASONS:
            res = registry.on_session_boundary(session_id=session_id, old_session_id=old_session_id, deleted_ids=deleted_ids)
            if delivery is not None:
                for tid in res.get("closed_teams") or []:
                    delivery.revoke_team(tid)
                for mid in res.get("stopped_members") or []:
                    delivery.revoke_member(mid)
            return
        registry.suspend_session_boundary(
            session_id=session_id,
            old_session_id=old_session_id,
            deleted_ids=deleted_ids,
            reason=f"session_finalize:{clean_reason or 'automatic'}",
        )

    ctx.register_hook("on_session_finalize", _on_finalize)

    def _on_loop_stopped(*, session_key: Any = None, platform: Any = None, reason: Any = None, invalidation_reason: Any = None, **kwargs: Any) -> None:
        del kwargs
        if registry is None:
            return
        res = registry.on_agent_loop_stopped(
            session_key=session_key,
            platform=platform,
            reason=reason,
            invalidation_reason=invalidation_reason,
        )
        if delivery is not None:
            for tid in res.get("closed_teams") or []:
                delivery.revoke_team(tid)
            for mid in res.get("stopped_members") or []:
                delivery.revoke_member(mid)

    ctx.register_hook("agent_loop_stopped", _on_loop_stopped)

    def _on_pre_command(
        *,
        command: Any = "",
        session_key: Any = None,
        platform: Any = None,
        surface: Any = None,
        **kwargs: Any,
    ) -> None:
        del kwargs
        if registry is None:
            return
        cmd = str(command or "").strip().lower().lstrip("/")
        if cmd not in ("stop", "new", "reset"):
            return
        res = registry.on_agent_loop_stopped(
            session_key=session_key,
            platform=platform or surface,
            reason=f"pre_command:{cmd}",
            invalidation_reason=f"/{cmd}",
        )
        if delivery is not None:
            for tid in res.get("closed_teams") or []:
                delivery.revoke_team(tid)
            for mid in res.get("stopped_members") or []:
                delivery.revoke_member(mid)

    ctx.register_hook("pre_command", _on_pre_command)

    def _pre_api_request(**kwargs: Any) -> None:
        sid = str(kwargs.get("session_id") or "")
        req = kwargs.get("request")
        effort = ""
        if isinstance(req, dict):
            body = req.get("body") if isinstance(req.get("body"), dict) else req
            for container in (body, req):
                if not isinstance(container, dict):
                    continue
                raw_eff = (
                    container.get("reasoning_effort")
                    or (container.get("extra_body") or {}).get("reasoning_effort")
                    or (container.get("reasoning") or {}).get("effort")
                )
                if isinstance(raw_eff, str) and raw_eff.strip():
                    effort = raw_eff.strip()
                    break
        if sid and registry is not None:
            registry.update_verified_route(
                sid,
                provider=kwargs.get("provider"),
                model=kwargs.get("model"),
                api_mode=kwargs.get("api_mode"),
                base_url=kwargs.get("base_url"),
                reasoning_effort=effort or None,
            )
        if delivery is not None:
            delivery.observe_pre_api_request(**kwargs)

    ctx.register_hook("pre_api_request", _pre_api_request)

    def _llm_request_middleware(request: Any, **kwargs: Any) -> Any:
        if delivery is None:
            return None
        transformed = delivery.transform_llm_request(request, **kwargs)
        coord.check_worker(store, registry, ctx, kwargs.get("session_id"))
        return transformed

    ctx.register_middleware("llm_request", _llm_request_middleware)

    def _on_unload() -> None:
        # Close SQLite handle cleanly WITHOUT clearing durable SQLite tables so in-process reloads preserve state!
        if store is not None:
            store.close()

    ctx.on_unload(_on_unload)
