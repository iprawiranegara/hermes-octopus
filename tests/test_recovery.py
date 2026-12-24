"""Tests for recovery."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from octopus.delivery import DeliveryEngine, DeliveryPolicy
from octopus.store import OctopusStore
from octopus.teams import TeamRegistry


def _chat_req(tool_content: str = '{"ok": true}') -> dict:
    return {
        "model": "example/chat-model",
        "messages": [
            {"role": "system", "content": "System"},
            {"role": "user", "content": "Work"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "step", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": tool_content},
        ],
    }


class TestCompactionAndRestartRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="oct_rec_test_")
        self.db_path = Path(self.tmp.name) / "octopus.sqlite3"
        self.now = 6_000_000.0
        self.store = OctopusStore(self.db_path, clock=lambda: self.now)
        self.reg = TeamRegistry(store=self.store, clock=lambda: self.now)
        self.policy = DeliveryPolicy(max_body_bytes=512, max_outstanding_per_recipient=8, max_deliveries_per_team=32)
        self.engine = DeliveryEngine(self.reg, self.policy, store=self.store, clock=lambda: self.now)

        self.reg.open_team(session_id="parent-s1", in_delegated_child=False, conversation_id="shared-conv")
        self.ra = self.reg.reserve_member(session_id="parent-s1", in_delegated_child=False, alias="LaneA", purpose="A")
        self.rb = self.reg.reserve_member(session_id="parent-s1", in_delegated_child=False, alias="LaneB", purpose="B")
        for label, csid, csub, turn in (
            (self.ra["reservation_label"], "child-a-s1", "sub-a", "t1"),
            (self.rb["reservation_label"], "child-b-s1", "sub-b", "t2"),
        ):
            self.reg.on_subagent_start(
                parent_session_id="parent-s1", parent_turn_id=turn, child_session_id=csid,
                child_subagent_id=csub, child_role="leaf", child_goal=f"[octopus:{label}] Work",
            )
            self.reg.on_post_tool_call(
                tool_name="delegate_task", args={}, result=json.dumps({"subagent_ids": [csub]}),
                session_id="parent-s1", turn_id=turn, status="ok",
            )

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_parent_and_child_in_place_and_rotating_compaction_isolates_siblings_and_blocks_old_segments(self) -> None:
        # 1. In-place compaction on parent and child preserves sessions & generation=1
        self.assertEqual(self.reg.on_post_compaction(session_id="parent-s1", old_session_id="parent-s1")["decision"], "in_place_preserved")
        self.assertEqual(self.reg.on_post_compaction(session_id="child-b-s1", old_session_id="child-b-s1")["decision"], "in_place_preserved")
        self.assertEqual(self.reg.get_member(self.rb["member_id"]).execution_generation, 1)  # type: ignore[union-attr]

        # 2. Rotating compaction on parent moves ONLY parent; old parent session is rejected!
        p_rot = self.reg.on_post_compaction(session_id="parent-s2", old_session_id="parent-s1")
        self.assertEqual(p_rot["decision"], "parent_rotated")
        self.assertFalse(self.reg.get_roster(session_id="parent-s1", in_delegated_child=False)["ok"])
        self.assertTrue(self.reg.get_roster(session_id="parent-s2", in_delegated_child=False)["ok"])

        # 3. Queue mail to LaneB, then rotate ONLY child-b-s1 -> child-b-s2 (sibling child-a-s1 MUST stay untouched!)
        sent = self.engine.send_message(
            session_id="child-a-s1", in_delegated_child=True, to="LaneB", request_id="comp-1", kind="question", body="Across rotation"
        )
        self.assertTrue(sent["ok"])
        c_rot = self.reg.on_post_compaction(session_id="child-b-s2", old_session_id="child-b-s1")
        self.assertEqual(c_rot["decision"], "child_rotated")

        # Sibling child-a-s1 unchanged!
        self.assertEqual(self.reg.resolve_running_member("child-a-s1").member_id, self.ra["member_id"])  # type: ignore[union-attr]
        # Old child-b-s1 CANNOT consume mail or call tools!
        self.assertIsNone(
            self.engine.transform_llm_request(_chat_req(), session_id="child-b-s1", api_mode="chat_completions", api_request_id="old-seg", api_call_count=2)
        )
        self.assertFalse(self.engine.read_inbox(session_id="child-b-s1", in_delegated_child=True)["ok"])

        # New child-b-s2 preserves generation=1 and receives the pending note cleanly!
        out = self.engine.transform_llm_request(
            _chat_req(), session_id="child-b-s2", api_mode="chat_completions", api_request_id="new-seg", api_call_count=2
        )
        assert out is not None
        self.assertIn(sent["msg_id"], out["request"]["messages"][-1]["content"][1]["text"])

        # Delayed stop for old rotated segment child-b-s1 MUST NOT stop active child-b-s2!
        stale_stop = self.reg.on_subagent_stop(parent_session_id="parent-s2", child_session_id="child-b-s1", child_status="completed")
        self.assertEqual(stale_stop["decision"], "ignored_stale_segment")
        self.assertEqual(self.reg.get_member(self.rb["member_id"]).status, "running")  # type: ignore[union-attr]

        # Delayed stale compaction event naming already-retired child-b-s1 suspends member visibly!
        stale_comp = self.reg.on_post_compaction(session_id="child-b-s3", old_session_id="child-b-s1")
        self.assertEqual(stale_comp["decision"], "suspended_stale_segment")
        self.assertEqual(self.reg.get_member(self.rb["member_id"]).status, "suspended")  # type: ignore[union-attr]

    def test_rotation_persists_across_disposable_restart_and_reset_revokes_pending_mail(self) -> None:
        self.reg.on_post_compaction(session_id="parent-s2", old_session_id="parent-s1")
        self.reg.on_post_compaction(session_id="child-b-s2", old_session_id="child-b-s1")
        sent = self.engine.send_message(
            session_id="child-a-s1", in_delegated_child=True, to="LaneB", request_id="restart-1", kind="question", body="Survive restart"
        )
        self.assertTrue(sent["ok"])

        # Reopen DB on simulated disposable restart: old rotated segments stay retired, running members suspend if not live
        self.store.close()
        store2 = OctopusStore(self.db_path, clock=lambda: self.now)
        reg2 = TeamRegistry(store=store2, clock=lambda: self.now)
        eng2 = DeliveryEngine(reg2, self.policy, store=store2, clock=lambda: self.now)
        try:
            self.assertFalse(reg2.get_roster(session_id="parent-s1", in_delegated_child=False)["ok"])
            self.assertTrue(reg2.get_roster(session_id="parent-s2", in_delegated_child=False)["ok"])
            # Restart reconciliation suspends unverified active members (no auto-restart!)
            rec = reg2.reconcile_after_restart(live_session_ids=set())
            self.assertEqual(len(rec["suspended_members"]), 2)
            # Parent session reset closes team and revokes pending mail cleanly
            bnd = reg2.on_session_boundary(session_id="parent-s2")
            for tid in bnd["closed_teams"]:
                eng2.revoke_team(tid)
            self.assertEqual(len(bnd["closed_teams"]), 1)
            # Late send after reset rejected
            late = eng2.send_message(
                session_id="parent-s2", in_delegated_child=False, to="LaneB", request_id="late-1", kind="status", body="Too late"
            )
            self.assertFalse(late["ok"])
        finally:
            store2.close()


if __name__ == "__main__":
    unittest.main()
