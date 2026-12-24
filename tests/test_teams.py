"""Tests for teams."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[1]
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from octopus.teams import TeamRegistry  # noqa: E402


class TestTeamAuthorityAndBinding(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_000_000.0
        self.reg = TeamRegistry(clock=lambda: self.now, reservation_ttl_seconds=60.0)

    def _open_and_reserve_two(self, parent_sid: str = "parent-1", conv_id: str = "conv-1"):
        opened = self.reg.open_team(session_id=parent_sid, in_delegated_child=False, conversation_id=conv_id)
        self.assertTrue(opened["ok"], opened)
        r_a = self.reg.reserve_member(
            session_id=parent_sid,
            in_delegated_child=False,
            alias="Analyst-A",
            purpose="Inspect report A",
            write_scope=["docs/report-a.md"],
            expected_route={"provider": "example-provider", "model": "example/chat-model", "api_mode": "chat_completions"},
        )
        r_b = self.reg.reserve_member(
            session_id=parent_sid,
            in_delegated_child=False,
            alias="Analyst-B",
            purpose="Inspect report B",
            write_scope=["docs/report-b.md"],
            expected_route={"provider": "example-provider", "model": "example/chat-model", "api_mode": "chat_completions"},
        )
        self.assertTrue(r_a["ok"] and r_b["ok"], (r_a, r_b))
        return opened["team_id"], r_a, r_b

    def test_unknown_missing_and_child_callers_rejected(self) -> None:
        res_missing = self.reg.open_team(session_id="", in_delegated_child=False)
        self.assertFalse(res_missing["ok"])
        self.assertEqual(res_missing["code"], "identity_unavailable")

        res_child = self.reg.open_team(session_id="child-1", in_delegated_child=True)
        self.assertFalse(res_child["ok"])
        self.assertEqual(res_child["code"], "not_authorized")

        team_id, _, _ = self._open_and_reserve_two("parent-1", "conv-1")

        # Child cannot reserve, revise, retire, or close
        for op in (
            lambda: self.reg.reserve_member(session_id="child-1", in_delegated_child=True, alias="Rogue", purpose="x"),
            lambda: self.reg.close_team(session_id="child-1", in_delegated_child=True),
        ):
            r = op()
            self.assertFalse(r["ok"])
            self.assertEqual(r["code"], "not_authorized")

        # Unknown non-child session NEVER defaults to owning parent-1's team
        cross_reserve = self.reg.reserve_member(session_id="other-parent", in_delegated_child=False, alias="X", purpose="y")
        self.assertFalse(cross_reserve["ok"])
        self.assertEqual(cross_reserve["code"], "not_authorized")

        cross_roster = self.reg.get_roster(session_id="other-parent", in_delegated_child=False)
        self.assertFalse(cross_roster["ok"])
        self.assertEqual(cross_roster["code"], "not_authorized")

        # Cross-chat targeting by explicit team_id also denied
        cross_close = self.reg.close_team(session_id="other-parent", in_delegated_child=False, team_id=team_id)
        self.assertFalse(cross_close["ok"])
        self.assertEqual(cross_close["code"], "not_authorized")

    def test_duplicate_alias_write_conflict_and_cross_chat_isolation(self) -> None:
        self._open_and_reserve_two("parent-1", "conv-1")

        # Duplicate normalized alias rejected
        dup = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias=" analyst-a ", purpose="dup")
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["code"], "duplicate_alias")

        # Overlapping write scopes rejected (exact, parent dir, child path)
        for bad_path in ("docs/report-a.md", "docs", "docs/report-a.md/section1"):
            ov = self.reg.reserve_member(
                session_id="parent-1",
                in_delegated_child=False,
                alias=f"Writer-{bad_path.replace('/', '-')}",
                purpose="overlap",
                write_scope=[bad_path],
            )
            self.assertFalse(ov["ok"], f"expected conflict for {bad_path}")
            self.assertEqual(ov["code"], "write_conflict")

        # Separate chat can use the same aliases independently
        t2 = self.reg.open_team(session_id="parent-2", in_delegated_child=False, conversation_id="conv-2")
        self.assertTrue(t2["ok"])
        r2 = self.reg.reserve_member(session_id="parent-2", in_delegated_child=False, alias="Analyst-A", purpose="Other chat")
        self.assertTrue(r2["ok"], r2)

    def test_provisional_start_and_verified_background_admission_with_shared_conversation_id(self) -> None:
        _, r_a, r_b = self._open_and_reserve_two("parent-1", "shared-conv-1")
        label_a = r_a["reservation_label"]
        label_b = r_b["reservation_label"]

        # Independent dispatch 1: Worker A constructed -> provisional 'starting' only
        st_a = self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="turn-1",
            parent_subagent_id=None,
            child_session_id="child-sess-a",
            child_subagent_id="sub-a",
            child_role="leaf",
            child_goal=f"[octopus:{label_a}] Read report A",
        )
        self.assertEqual(st_a["decision"], "provisional_starting")

        # Before admission confirmation, A is starting (NOT finished, NOT routable!)
        self.assertIsNone(self.reg.resolve_running_member("child-sess-a"))
        roster_before = self.reg.get_roster(session_id="parent-1", in_delegated_child=False)
        by_alias = {m["alias"]: m for m in roster_before["members"]}
        self.assertEqual(by_alias["Analyst-A"]["status"], "starting")

        # Unadmitted child cannot read roster yet
        unadmitted_roster = self.reg.get_roster(session_id="child-sess-a", in_delegated_child=True)
        self.assertFalse(unadmitted_roster["ok"])
        self.assertEqual(unadmitted_roster["code"], "not_authorized")

        # post_tool_call confirms background dispatch for sub-a
        adm_a = self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={"tasks": [{"goal": f"[octopus:{label_a}] Read report A"}]},
            result=json.dumps({
                "status": "dispatched",
                "mode": "background",
                "count": 1,
                "delegation_id": "deleg-1",
                "subagent_ids": ["sub-a"],
            }),
            session_id="parent-1",
            status="ok",
        )
        self.assertEqual(adm_a["admitted"], ["sub-a"])
        mem_a = self.reg.resolve_running_member("child-sess-a")
        self.assertIsNotNone(mem_a)
        assert mem_a is not None
        self.assertEqual(mem_a.execution_generation, 1)

        # Independent dispatch 2: Worker B constructed & admitted in a separate call
        self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="turn-1",
            parent_subagent_id=None,
            child_session_id="child-sess-b",
            child_subagent_id="sub-b",
            child_role="leaf",
            child_goal=f"[octopus:{label_b}] Read report B",
        )
        adm_b = self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={"tasks": [{"goal": f"[octopus:{label_b}] Read report B"}]},
            result=json.dumps({
                "status": "dispatched",
                "mode": "background",
                "count": 1,
                "delegation_id": "deleg-2",
                "subagent_ids": ["sub-b"],
            }),
            session_id="parent-1",
            status="ok",
        )
        self.assertEqual(adm_b["admitted"], ["sub-b"])

        # Both A and B see reciprocal roster with NO raw session_id or transcript path leakage
        for sid, expected_self in (("child-sess-a", "Analyst-A"), ("child-sess-b", "Analyst-B")):
            roster = self.reg.get_roster(
                session_id=sid,
                in_delegated_child=True,
                conversation_id="shared-conv-1",
            )
            self.assertTrue(roster["ok"], roster)
            self.assertEqual(roster["caller_alias"], expected_self)
            self.assertEqual({m["alias"] for m in roster["members"]}, {"Analyst-A", "Analyst-B"})
            raw_json = json.dumps(roster)
            self.assertNotIn("child-sess-a", raw_json)
            self.assertNotIn("child-sess-b", raw_json)
            self.assertNotIn("parent-1", raw_json)

    def test_refusal_inline_fallback_missing_receipt_and_non_leaf_rejected(self) -> None:
        _, r_a, r_b = self._open_and_reserve_two("parent-1", "conv-1")

        # 1. Non-leaf child role rejected
        non_leaf = self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t1",
            parent_subagent_id=None,
            child_session_id="orch-child",
            child_subagent_id="sub-orch",
            child_role="orchestrator",
            child_goal=f"[octopus:{r_a['reservation_label']}] Orch attempt",
        )
        self.assertEqual(non_leaf["decision"], "rejected_non_leaf")

        # 2. Admission refusal without subagent_stop revokes provisional binding
        self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t1",
            parent_subagent_id=None,
            child_session_id="child-refused",
            child_subagent_id="sub-refused",
            child_role="leaf",
            child_goal=f"[octopus:{r_a['reservation_label']}] Refused task",
        )
        rev = self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={},
            result=json.dumps({"status": "error", "error": "pool full", "refused": [{"reason": "admission_failed"}]}),
            session_id="parent-1",
            status="error",
        )
        self.assertEqual(rev["revoked"], ["sub-refused"])
        self.assertIsNone(self.reg.resolve_running_member("child-refused"))

        # 3. Inline capacity fallback revokes tentative binding
        self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t2",
            parent_subagent_id=None,
            child_session_id="child-inline",
            child_subagent_id="sub-inline",
            child_role="leaf",
            child_goal=f"[octopus:{r_b['reservation_label']}] Inline fallback",
        )
        rev_inline = self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={},
            result=json.dumps({"results": [{"task_index": 0, "status": "completed", "summary": "ran sync"}], "note": "sync fallback"}),
            session_id="parent-1",
            status="ok",
        )
        self.assertEqual(rev_inline["revoked"], ["sub-inline"])
        self.assertIsNone(self.reg.resolve_running_member("child-inline"))

        # 4. Orphan reservation expires cleanly with missing receipt
        r_c = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias="Orphan-C", purpose="orphan")
        self.assertTrue(r_c["ok"])
        self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t3",
            parent_subagent_id=None,
            child_session_id="child-orphan",
            child_subagent_id="sub-orphan",
            child_role="leaf",
            child_goal=f"[octopus:{r_c['reservation_label']}] Missing receipt",
        )
        self.now += 61.0
        expired = self.reg.expire_stale_reservations()
        self.assertIn(r_c["reservation_label"], expired)
        self.assertIsNone(self.reg.resolve_running_member("child-orphan"))

    def test_label_replay_rejected_and_authorized_continue_bumps_generation(self) -> None:
        _, r_a, _ = self._open_and_reserve_two("parent-1", "conv-1")
        label_a = r_a["reservation_label"]

        # Admit A gen 1
        self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t1",
            parent_subagent_id=None,
            child_session_id="child-a-1",
            child_subagent_id="sub-a",
            child_role="leaf",
            child_goal=f"[octopus:{label_a}] Task A",
        )
        self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={},
            result=json.dumps({"status": "dispatched", "mode": "background", "count": 1, "subagent_ids": ["sub-a"]}),
            session_id="parent-1",
            status="ok",
        )

        # Replay while running is rejected even by same subagent_id or different subagent_id
        rep_running = self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t2",
            parent_subagent_id=None,
            child_session_id="child-impostor",
            child_subagent_id="sub-impostor",
            child_role="leaf",
            child_goal=f"[octopus:{label_a}] Impostor",
        )
        self.assertEqual(rep_running["decision"], "rejected_label_replay")

        # Finish gen 1
        self.reg.on_subagent_stop(parent_session_id="parent-1", child_session_id="child-a-1", child_status="completed")
        self.assertIsNone(self.reg.resolve_running_member("child-a-1"))

        # Replay by DIFFERENT child after finish is rejected
        rep_other = self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t3",
            parent_subagent_id=None,
            child_session_id="child-other",
            child_subagent_id="sub-other",
            child_role="leaf",
            child_goal=f"[octopus:{label_a}] Replay after finish",
        )
        self.assertEqual(rep_other["decision"], "rejected_label_replay")

        # Parent authorizes native continue via on_tool_start -> same child_subagent_id accepted -> gen 2 on admission
        self.reg.on_tool_start(
            tool_name="delegate_task",
            args={"action": "continue", "subagent_id": "sub-a", "message": "Resume and check peer mail"},
            session_id="parent-1",
            turn_id="t4",
        )
        cont_start = self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t4",
            parent_subagent_id=None,
            child_session_id="child-a-1",
            child_subagent_id="sub-a",
            child_role="leaf",
            child_goal=f"[octopus:{label_a}] Task A",
        )
        self.assertEqual(cont_start["decision"], "provisional_continue")
        cont_adm = self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={"action": "continue", "subagent_id": "sub-a"},
            result=json.dumps({"status": "dispatched", "mode": "background", "count": 1, "subagent_ids": ["sub-a"]}),
            session_id="parent-1",
            status="ok",
        )
        self.assertEqual(cont_adm["admitted"], ["sub-a"])
        mem = self.reg.resolve_running_member("child-a-1")
        assert mem is not None
        self.assertEqual(mem.member_id, r_a["member_id"])
        self.assertEqual(mem.execution_generation, 2)

        # Retired member can never resume and alias cannot be recycled
        self.reg.retire_member(session_id="parent-1", in_delegated_child=False, member="Analyst-A")
        recycle = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias="Analyst-A", purpose="new")
        self.assertFalse(recycle["ok"])
        self.assertEqual(recycle["code"], "duplicate_alias")

    def test_compaction_in_place_rotating_and_stale_stop_guard(self) -> None:
        _, r_a, r_b = self._open_and_reserve_two("parent-1", "conv-1")
        for label, csid, csub in ((r_a["reservation_label"], "child-a-1", "sub-a"), (r_b["reservation_label"], "child-b-1", "sub-b")):
            self.reg.on_subagent_start(
                parent_session_id="parent-1",
                parent_turn_id="t1",
                parent_subagent_id=None,
                child_session_id=csid,
                child_subagent_id=csub,
                child_role="leaf",
                child_goal=f"[octopus:{label}] Work",
            )
            self.reg.on_post_tool_call(
                tool_name="delegate_task",
                args={},
                result=json.dumps({"status": "dispatched", "mode": "background", "count": 1, "subagent_ids": [csub]}),
                session_id="parent-1",
                status="ok",
            )

        # In-place compaction preserves generation & session
        self.reg.on_post_compaction(session_id="child-a-1", old_session_id="child-a-1")
        mem_a = self.reg.resolve_running_member("child-a-1")
        assert mem_a is not None
        self.assertEqual(mem_a.execution_generation, 1)

        # Rotating compaction moves ONLY child A, invalidates child-a-1, leaves child-b-1 untouched
        self.reg.on_post_compaction(session_id="child-a-2", old_session_id="child-a-1")
        self.assertIsNone(self.reg.resolve_running_member("child-a-1"))
        self.assertIsNotNone(self.reg.resolve_running_member("child-a-2"))
        self.assertIsNotNone(self.reg.resolve_running_member("child-b-1"))

        # Delayed stop carrying retired child-a-1 MUST NOT retire child-a-2!
        stale_stop = self.reg.on_subagent_stop(parent_session_id="parent-1", child_session_id="child-a-1", child_status="completed")
        self.assertEqual(stale_stop["decision"], "ignored_stale_segment")
        self.assertIsNotNone(self.reg.resolve_running_member("child-a-2"))

        # Rotating parent compaction moves ownership and invalidates old parent session
        self.reg.on_post_compaction(session_id="parent-2", old_session_id="parent-1")
        self.assertFalse(self.reg.get_roster(session_id="parent-1", in_delegated_child=False)["ok"])
        self.assertTrue(self.reg.get_roster(session_id="parent-2", in_delegated_child=False)["ok"])

    def test_documented_subagent_ids_admission_turn_correlation_and_route_mismatch_suspension(self) -> None:
        _, r_a, r_b = self._open_and_reserve_two("parent-1", "conv-1")

        # 1. Admission works using documented subagent_ids without relying on undocumented status/mode fields
        self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="turn-alpha",
            parent_subagent_id=None,
            child_session_id="child-doc-a",
            child_subagent_id="sub-doc-a",
            child_role="leaf",
            child_goal=f"[octopus:{r_a['reservation_label']}] Doc-only receipt",
        )
        # Wrong turn_id on post_tool_call MUST NOT admit or revoke another turn's provisional candidate
        wrong_turn = self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={},
            result=json.dumps({"subagent_ids": ["sub-doc-a"]}),
            session_id="parent-1",
            turn_id="turn-OTHER",
            status="ok",
        )
        self.assertEqual(wrong_turn["admitted"], [])
        self.assertEqual(wrong_turn["revoked"], [])
        self.assertIsNone(self.reg.resolve_running_member("child-doc-a"))

        # Matching turn_id with documented subagent_ids admits cleanly
        right_turn = self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={},
            result=json.dumps({"subagent_ids": ["sub-doc-a"]}),
            session_id="parent-1",
            turn_id="turn-alpha",
            status="ok",
        )
        self.assertEqual(right_turn["admitted"], ["sub-doc-a"])
        mem_a = self.reg.resolve_running_member("child-doc-a")
        self.assertIsNotNone(mem_a)

        # 2. Route verification: matching route stays running; mismatched model/provider/api_mode suspends member!
        ok_route = self.reg.update_verified_route(
            "child-doc-a",
            provider="example-provider",
            model="example/chat-model",
            api_mode="chat_completions",
            base_url="https://api.example.invalid/v1",
        )
        self.assertTrue(ok_route["route_matched"])
        self.assertIsNotNone(self.reg.resolve_running_member("child-doc-a"))

        bad_route = self.reg.update_verified_route(
            "child-doc-a",
            provider="other-provider",
            model="wrong-model",
            api_mode="chat_completions",
        )
        self.assertFalse(bad_route["route_matched"])
        self.assertIsNone(self.reg.resolve_running_member("child-doc-a"))
        self.assertEqual(self.reg.get_member(r_a["member_id"]).status, "suspended")  # type: ignore[union-attr]

        # 3. on_subagent_stop with missing parent_session_id suspends ambiguous child rather than silently accepting
        self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="turn-beta",
            parent_subagent_id=None,
            child_session_id="child-doc-b",
            child_subagent_id="sub-doc-b",
            child_role="leaf",
            child_goal=f"[octopus:{r_b['reservation_label']}] Beta",
        )
        self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={},
            result=json.dumps({"subagent_ids": ["sub-doc-b"]}),
            session_id="parent-1",
            turn_id="turn-beta",
            status="ok",
        )
        stop_no_parent = self.reg.on_subagent_stop(parent_session_id=None, child_session_id="child-doc-b", child_status="completed")
        self.assertEqual(stop_no_parent["decision"], "suspended_missing_parent")
        self.assertEqual(self.reg.get_member(r_b["member_id"]).status, "suspended")  # type: ignore[union-attr]

    def test_agent_loop_stopped_revokes_team_or_member_delivery(self) -> None:
        _, r_a, _ = self._open_and_reserve_two("parent-1", "conv-1")
        self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t1",
            parent_subagent_id=None,
            child_session_id="child-stop-a",
            child_subagent_id="sub-stop-a",
            child_role="leaf",
            child_goal=f"[octopus:{r_a['reservation_label']}] Work",
        )
        self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={},
            result=json.dumps({"subagent_ids": ["sub-stop-a"]}),
            session_id="parent-1",
            turn_id="t1",
            status="ok",
        )
        self.assertIsNotNone(self.reg.resolve_running_member("child-stop-a"))
        stopped = self.reg.on_agent_loop_stopped(session_key="parent-1", platform="tui", reason="user_stop", invalidation_reason="stop_command")
        self.assertTrue(stopped["closed_teams"])
        self.assertIsNone(self.reg.resolve_running_member("child-stop-a"))


if __name__ == "__main__":
    unittest.main()
