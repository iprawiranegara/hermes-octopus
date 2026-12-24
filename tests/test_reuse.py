"""Tests for reuse."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from octopus.delivery import DeliveryEngine, DeliveryPolicy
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


class TestWorkerReuseAndContinuation(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 5_000_000.0
        self.reg = TeamRegistry(clock=lambda: self.now)
        self.policy = DeliveryPolicy(max_body_bytes=512, max_outstanding_per_recipient=8, max_deliveries_per_team=32)
        self.engine = DeliveryEngine(self.reg, self.policy, clock=lambda: self.now)

        self.reg.open_team(session_id="parent-1", in_delegated_child=False, conversation_id="conv-reuse")
        self.ra = self.reg.reserve_member(
            session_id="parent-1", in_delegated_child=False, alias="SpecA", purpose="Hold A",
            expected_route={"provider": "example-provider", "model": "example/chat-model"},
        )
        self.rb = self.reg.reserve_member(
            session_id="parent-1", in_delegated_child=False, alias="SpecB", purpose="Hold B",
            expected_route={"provider": "example-provider", "model": "example/chat-model"},
        )
        for label, csid, csub, turn in (
            (self.ra["reservation_label"], "child-a-s1", "sub-a", "t1"),
            (self.rb["reservation_label"], "child-b-s1", "sub-b", "t2"),
        ):
            self.reg.on_subagent_start(
                parent_session_id="parent-1", parent_turn_id=turn, child_session_id=csid,
                child_subagent_id=csub, child_role="leaf", child_goal=f"[octopus:{label}] Original goal",
            )
            self.reg.on_post_tool_call(
                tool_name="delegate_task", args={}, result=json.dumps({"subagent_ids": [csub]}),
                session_id="parent-1", turn_id=turn, status="ok",
            )

    def test_finish_vs_send_race_both_orders_and_verified_parent_continue_delivers_pending_mail(self) -> None:
        # Order 1: Enqueue wins BEFORE finish -> mail stays queued after stop without auto-start
        m1 = self.engine.send_message(
            session_id="child-a-s1", in_delegated_child=True, to="SpecB", request_id="race-1", kind="question", body="Before finish"
        )
        self.assertTrue(m1["ok"])
        self.assertEqual(m1["status"], "queued")

        stop_b = self.reg.on_subagent_stop(parent_session_id="parent-1", child_session_id="child-b-s1", child_status="completed")
        self.assertEqual(stop_b["decision"], "finished")
        self.assertIsNone(self.reg.resolve_running_member("child-b-s1"))

        # Order 2: Finish wins BEFORE enqueue -> returns status='pending_resume' and retains mail!
        m2 = self.engine.send_message(
            session_id="child-a-s1", in_delegated_child=True, to="SpecB", request_id="race-2", kind="question", body="After finish"
        )
        self.assertTrue(m2["ok"])
        self.assertEqual(m2["status"], "pending_resume")

        # Parent authorizes native continue (without forwarding question text) -> generation 1 -> 2!
        self.reg.on_tool_start(
            tool_name="delegate_task", args={"action": "continue", "subagent_id": "sub-b", "message": "Check pending peer mail"},
            session_id="parent-1", turn_id="t-cont-1",
        )
        st_cont = self.reg.on_subagent_start(
            parent_session_id="parent-1", parent_turn_id="t-cont-1", child_session_id="child-b-s1",
            child_subagent_id="sub-b", child_role="leaf", child_goal=f"[octopus:{self.rb['reservation_label']}] Original goal",
        )
        self.assertEqual(st_cont["decision"], "provisional_continue")
        adm = self.reg.on_post_tool_call(
            tool_name="delegate_task", args={"action": "continue"}, result=json.dumps({"subagent_ids": ["sub-b"]}),
            session_id="parent-1", turn_id="t-cont-1", status="ok",
        )
        self.assertEqual(adm["admitted"], ["sub-b"])
        mem_b = self.reg.get_member(self.rb["member_id"])
        assert mem_b is not None
        self.assertEqual(mem_b.status, "running")
        self.assertEqual(mem_b.execution_generation, 2)

        # BOTH retained messages deliver cleanly on gen 2!
        out = self.engine.transform_llm_request(
            _chat_req(), session_id="child-b-s1", api_mode="chat_completions", api_request_id="b-gen2-1", api_call_count=1
        )
        assert out is not None
        env = json.loads("\n".join(out["request"]["messages"][-1]["content"][1]["text"].splitlines()[2:-1]))
        self.assertEqual(env["recipient"]["generation"], 2)
        self.assertEqual([n["msg_id"] for n in env["notes"]], [m1["msg_id"], m2["msg_id"]])

    def test_failed_continue_expired_history_retains_finished_member_and_pending_mail(self) -> None:
        self.reg.on_subagent_stop(parent_session_id="parent-1", child_session_id="child-b-s1", child_status="completed")
        m = self.engine.send_message(
            session_id="child-a-s1", in_delegated_child=True, to="SpecB", request_id="exp-hist", kind="question", body="Keep me pending"
        )
        self.assertEqual(m["status"], "pending_resume")

        # Parent tries continue, but Hermes returns expired/missing transcript error!
        self.reg.on_tool_start(
            tool_name="delegate_task", args={"action": "continue", "subagent_id": "sub-b"}, session_id="parent-1", turn_id="t-fail-cont"
        )
        adm = self.reg.on_post_tool_call(
            tool_name="delegate_task", args={"action": "continue"},
            result=json.dumps({"error": "Subagent 'sub-b' has no saved transcript to continue from."}),
            session_id="parent-1", turn_id="t-fail-cont", status="error",
        )
        self.assertEqual(adm["admitted"], [])
        mem_b = self.reg.get_member(self.rb["member_id"])
        assert mem_b is not None
        self.assertEqual(mem_b.status, "finished")
        self.assertEqual(mem_b.execution_generation, 1)
        self.assertFalse(mem_b.pending_continue_authorized)
        # Mail remains queued (not lost or revoked)!
        st = self.engine.get_status(session_id="child-a-s1", in_delegated_child=True)
        self.assertEqual(st["messages"][0]["delivery_state"], "queued")

    def test_reject_replay_by_different_child_retired_member_duplicate_live_run_and_route_change(self) -> None:
        self.reg.on_subagent_stop(parent_session_id="parent-1", child_session_id="child-b-s1", child_status="completed")

        # 1. Different child replaying SpecB's label is rejected even with continue authorized
        self.reg.on_tool_start(
            tool_name="delegate_task", args={"action": "continue", "subagent_id": "sub-b"}, session_id="parent-1", turn_id="t-c2"
        )
        replay = self.reg.on_subagent_start(
            parent_session_id="parent-1", parent_turn_id="t-c2", child_session_id="child-impostor",
            child_subagent_id="sub-impostor", child_role="leaf", child_goal=f"[octopus:{self.rb['reservation_label']}] Original goal",
        )
        self.assertEqual(replay["decision"], "rejected_label_replay")

        # 2. Duplicate live run on already-running SpecA is rejected
        dup_live = self.reg.on_subagent_start(
            parent_session_id="parent-1", parent_turn_id="t-dup", child_session_id="child-a-s2",
            child_subagent_id="sub-a", child_role="leaf", child_goal=f"[octopus:{self.ra['reservation_label']}] Original goal",
        )
        self.assertEqual(dup_live["decision"], "rejected_label_replay")

        # 3. Retired member can NEVER resume
        self.reg.retire_member(session_id="parent-1", in_delegated_child=False, member="SpecB")
        self.reg.on_tool_start(
            tool_name="delegate_task", args={"action": "continue", "subagent_id": "sub-b"}, session_id="parent-1", turn_id="t-ret"
        )
        retired_try = self.reg.on_subagent_start(
            parent_session_id="parent-1", parent_turn_id="t-ret", child_session_id="child-b-s2",
            child_subagent_id="sub-b", child_role="leaf", child_goal=f"[octopus:{self.rb['reservation_label']}] Original goal",
        )
        self.assertEqual(retired_try["decision"], "rejected_label_replay")

        # 4. Route mismatch on running member suspends delivery immediately
        chk = self.reg.update_verified_route(
            "child-a-s1", provider="alternate-provider", model="wrong/model", api_mode="chat_completions"
        )
        self.assertFalse(chk["route_matched"])
        self.assertEqual(self.reg.get_member(self.ra["member_id"]).status, "suspended")  # type: ignore[union-attr]
        self.assertIsNone(self.reg.resolve_running_member("child-a-s1"))


if __name__ == "__main__":
    unittest.main()
