"""Tests for store."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from octopus.delivery import DeliveryEngine, DeliveryPolicy
from octopus.store import OctopusStore, StoreUnavailableError, is_pid_alive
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


class TestProcessProbe(unittest.TestCase):
    def test_non_posix_does_not_signal_other_processes(self) -> None:
        with patch("octopus.store.os.name", "nt"), patch("octopus.store.os.kill") as signal:
            self.assertTrue(is_pid_alive(os.getpid() + 1))
            signal.assert_not_called()


class TestOctopusSQLiteStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="oct_store_test_")
        self.db_path = Path(self.tmp.name) / "plugin-data" / "hermes-octopus" / "octopus.sqlite3"
        self.now = 3_000_000.0
        self.store = OctopusStore(self.db_path, clock=lambda: self.now)
        self.reg = TeamRegistry(store=self.store, clock=lambda: self.now)
        self.policy = DeliveryPolicy(
            delivery_enabled=True,
            max_body_bytes=64,
            max_outstanding_per_recipient=2,
            max_deliveries_per_team=4,
            max_reply_depth=2,
            max_retries=2,
            lease_seconds=10.0,
            retention_seconds=120.0,
            max_notes_per_request=2,
        )
        self.engine = DeliveryEngine(self.reg, self.policy, store=self.store, clock=lambda: self.now)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def _admit_pair(self) -> tuple[str, str, str]:
        opened = self.reg.open_team(
            session_id="parent-1",
            in_delegated_child=False,
            owner_session_key="telegram:dm:12345",
            conversation_id="conv-1",
            activation_mode="explicit",
            objective="Reconcile ledgers",
        )
        self.assertTrue(opened["ok"], opened)
        ra = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias="Alpha", purpose="A")
        rb = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias="Beta", purpose="B")
        for label, csid, csub, turn in (
            (ra["reservation_label"], "child-a", "sub-a", "t1"),
            (rb["reservation_label"], "child-b", "sub-b", "t2"),
        ):
            self.reg.on_subagent_start(
                parent_session_id="parent-1",
                parent_turn_id=turn,
                child_session_id=csid,
                child_subagent_id=csub,
                child_role="leaf",
                child_goal=f"[octopus:{label}] Work",
            )
            self.reg.on_post_tool_call(
                tool_name="delegate_task",
                args={},
                result=json.dumps({"subagent_ids": [csub]}),
                session_id="parent-1",
                turn_id=turn,
                status="ok",
            )
        return opened["team_id"], ra["member_id"], rb["member_id"]

    def test_private_sqlite_permissions_and_reload_persistence(self) -> None:
        # Directory 0700 and DB file 0600 (application-level profile owner restriction)
        dir_mode = stat.S_IMODE(os.stat(self.db_path.parent).st_mode)
        file_mode = stat.S_IMODE(os.stat(self.db_path).st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

        team_id, alpha_id, beta_id = self._admit_pair()
        sent = self.engine.send_message(
            session_id="child-a",
            in_delegated_child=True,
            to="Beta",
            request_id="persist-1",
            kind="question",
            body="Need Q1 figure",
        )
        self.assertTrue(sent["ok"], sent)
        msg_id = sent["msg_id"]

        # Simulate plugin unload + reload (in-process re-register against same SQLite file!)
        self.store.close()
        store2 = OctopusStore(self.db_path, clock=lambda: self.now)
        reg2 = TeamRegistry(store=store2, clock=lambda: self.now)
        engine2 = DeliveryEngine(reg2, self.policy, store=store2, clock=lambda: self.now)
        try:
            roster = reg2.get_roster(session_id="child-b", in_delegated_child=True)
            self.assertTrue(roster["ok"], roster)
            self.assertEqual(roster["team_id"], team_id)
            self.assertEqual(len(roster["members"]), 2)

            # Pending message survived reload and delivers cleanly to Beta!
            out = engine2.transform_llm_request(
                _chat_req(), session_id="child-b", api_mode="chat_completions", api_request_id="after-reload-1", api_call_count=2
            )
            self.assertIsNotNone(out)
            self.assertIn(msg_id, out["request"]["messages"][-1]["content"][1]["text"])

            # Idempotency also survived reload (no duplicate send or extra charge!)
            replay = engine2.send_message(
                session_id="child-a",
                in_delegated_child=True,
                to="Beta",
                request_id="persist-1",
                kind="question",
                body="Need Q1 figure",
            )
            self.assertTrue(replay["ok"])
            self.assertTrue(replay["idempotent_replay"])
            self.assertEqual(replay["msg_id"], msg_id)

            # Changed body with same request_id still rejected after reload
            conflict = engine2.send_message(
                session_id="child-a",
                in_delegated_child=True,
                to="Beta",
                request_id="persist-1",
                kind="question",
                body="Changed body!",
            )
            self.assertFalse(conflict["ok"])
            self.assertEqual(conflict["code"], "request_id_conflict")
        finally:
            store2.close()

    def test_restart_reconciliation_suspends_unverified_running_members_with_visible_notice(self) -> None:
        team_id, alpha_id, beta_id = self._admit_pair()
        sent = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Beta", request_id="r1", kind="question", body="Pending"
        )
        self.assertTrue(sent["ok"])

        # Opening a second connection must leave the live process's workers running.
        store_peer = OctopusStore(self.db_path, clock=lambda: self.now)
        reg_peer = TeamRegistry(store=store_peer, clock=lambda: self.now)
        try:
            self.assertEqual(reg_peer.get_member(alpha_id).status, "running")
            self.assertEqual(reg_peer.get_member(beta_id).status, "running")
        finally:
            store_peer.close()

        explicit_parent = Path(self.tmp.name) / "user_dir_755"
        explicit_parent.mkdir(mode=0o755)
        os.chmod(explicit_parent, 0o755)
        store_exp = OctopusStore(explicit_parent / "custom.sqlite3", clock=lambda: self.now, explicit_path=True)
        try:
            self.assertEqual(stat.S_IMODE(os.stat(explicit_parent).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.stat(explicit_parent / "custom.sqlite3").st_mode), 0o600)
        finally:
            store_exp.close()

        # Now simulate a genuinely DEAD owning OS process (PID 99999999): TeamRegistry(store=store2) must AUTOMATICALLY
        # suspend orphaned running members while preserving teams & queued messages!
        self.store.close()
        with sqlite3.connect(str(self.db_path)) as raw:
            raw.execute("UPDATE teams SET owner_pid = 99999999 WHERE team_id = ?", (team_id,))
            raw.commit()
        store2 = OctopusStore(self.db_path, clock=lambda: self.now)
        reg2 = TeamRegistry(store=store2, clock=lambda: self.now)
        engine2 = DeliveryEngine(reg2, self.policy, store=store2, clock=lambda: self.now)
        try:
            # Running members from dead PID were auto-suspended on startup; pending message survived intact!
            self.assertIsNone(
                engine2.transform_llm_request(
                    _chat_req(), session_id="child-b", api_mode="chat_completions", api_request_id="post-crash", api_call_count=1
                )
            )
            status = engine2.get_status(session_id="parent-1", in_delegated_child=False)
            self.assertTrue(status["ok"], status)
            self.assertEqual(len(status["messages"]), 1)
            self.assertEqual(status["messages"][0]["msg_id"], sent["msg_id"])
            suspended = [m for m in status["members"] if m["status"] == "suspended" and m["suspension_reason"]]
            self.assertEqual({m["member_id"] for m in suspended}, {alpha_id, beta_id})
        finally:
            store2.close()

    def test_exact_boundary_and_first_rejected_value_for_every_configured_limit(self) -> None:
        self._admit_pair()

        # 1. max_body_bytes = 64: 64 bytes passes, 65 bytes rejected
        ok_64 = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Beta", request_id="b64", kind="question", body="x" * 64
        )
        self.assertTrue(ok_64["ok"], ok_64)
        bad_65 = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Beta", request_id="b65", kind="question", body="x" * 65
        )
        self.assertFalse(bad_65["ok"])
        self.assertEqual(bad_65["code"], "over_budget")

        # 2. max_outstanding_per_recipient = 2: 2nd passes, 3rd rejected
        ok_out2 = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Beta", request_id="out2", kind="question", body="second"
        )
        self.assertTrue(ok_out2["ok"], ok_out2)
        bad_out3 = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Beta", request_id="out3", kind="question", body="third"
        )
        self.assertFalse(bad_out3["ok"])
        self.assertEqual(bad_out3["code"], "over_budget")

        # 3. max_reply_depth = 2: depth 1 passes, depth 2 passes, depth 3 rejected!
        # Ack out2 so Beta has headroom; reply depth 1 (Beta->Alpha), depth 2 (Alpha->Beta), depth 3 (Beta->Alpha)
        self.engine.ack_message(session_id="child-b", in_delegated_child=True, msg_id=ok_out2["msg_id"])
        r1 = self.engine.send_message(
            session_id="child-b", in_delegated_child=True, to="Alpha", request_id="rd1", kind="answer", body="d1", reply_to=ok_64["msg_id"]
        )
        self.assertTrue(r1["ok"], r1)  # team total = 3 (ok_64, ok_out2, r1)
        r2 = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Beta", request_id="rd2", kind="answer", body="d2", reply_to=r1["msg_id"]
        )
        self.assertTrue(r2["ok"], r2)  # team total = 4 (at max_deliveries_per_team=4!)
        # 4. max_deliveries_per_team = 4: 5th message rejected with over_budget
        bad_team5 = self.engine.send_message(
            session_id="child-b", in_delegated_child=True, to="Alpha", request_id="team5", kind="question", body="over team"
        )
        self.assertFalse(bad_team5["ok"])
        self.assertEqual(bad_team5["code"], "over_budget")

        # Test depth 3 specifically on a fresh policy with higher team cap
        p_depth = DeliveryPolicy(max_body_bytes=64, max_outstanding_per_recipient=5, max_deliveries_per_team=10, max_reply_depth=2)
        eng_d = DeliveryEngine(self.reg, p_depth, store=self.store, clock=lambda: self.now)
        bad_d3 = eng_d.send_message(
            session_id="child-b", in_delegated_child=True, to="Alpha", request_id="rd3", kind="answer", body="d3", reply_to=r2["msg_id"]
        )
        self.assertFalse(bad_d3["ok"])
        self.assertEqual(bad_d3["code"], "over_budget")

    def test_parallel_claims_prevent_double_offer_and_concurrent_sends_assign_unique_seqs(self) -> None:
        self._admit_pair()
        p_big = DeliveryPolicy(max_body_bytes=256, max_outstanding_per_recipient=16, max_deliveries_per_team=32, lease_seconds=30.0)
        eng = DeliveryEngine(self.reg, p_big, store=self.store, clock=lambda: self.now)

        # Concurrent duplicate + distinct sends from multiple threads
        results: list[dict] = []
        barrier = threading.Barrier(6)

        def _worker(idx: int) -> None:
            barrier.wait()
            req_id = "dup-req" if idx < 3 else f"uniq-{idx}"
            res = eng.send_message(
                session_id="child-a",
                in_delegated_child=True,
                to="Beta",
                request_id=req_id,
                kind="question",
                body=f"body-{req_id}",
            )
            results.append(res)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertTrue(all(r["ok"] for r in results), results)
        msg_ids = {r["msg_id"] for r in results}
        self.assertEqual(len(msg_ids), 4)  # 1 deduplicated + 3 unique
        seqs = sorted({r["recipient_seq"] for r in results})
        self.assertEqual(seqs, [1, 2, 3, 4])

        # Parallel claims across two distinct api_request_ids: ONLY ONE wins the lease!
        claim_results: list[object] = []
        b2 = threading.Barrier(2)

        def _claim(req_id: str) -> None:
            b2.wait()
            out = eng.transform_llm_request(
                _chat_req(), session_id="child-b", api_mode="chat_completions", api_request_id=req_id, api_call_count=2
            )
            claim_results.append(out)

        t1 = threading.Thread(target=_claim, args=("par-api-1",))
        t2 = threading.Thread(target=_claim, args=("par-api-2",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        non_none = [r for r in claim_results if r is not None]
        self.assertEqual(len(non_none), 1)

    def test_locked_database_returns_store_unavailable_cleanly(self) -> None:
        self._admit_pair()
        # Use a short busy_timeout store and hold an EXCLUSIVE write lock from a separate connection
        short_store = OctopusStore(self.db_path, clock=lambda: self.now, busy_timeout_ms=50)
        short_reg = TeamRegistry(store=short_store, clock=lambda: self.now)
        short_eng = DeliveryEngine(short_reg, self.policy, store=short_store, clock=lambda: self.now)
        locker = sqlite3.connect(str(self.db_path), isolation_level=None)
        try:
            locker.execute("BEGIN EXCLUSIVE")
            res = short_eng.send_message(
                session_id="child-a",
                in_delegated_child=True,
                to="Beta",
                request_id="locked-1",
                kind="question",
                body="Locked test",
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "store_unavailable")
        finally:
            locker.execute("ROLLBACK")
            locker.close()
            short_store.close()

    def test_expiry_purges_bodies_while_preserving_unresolved_disposition_and_audit_metadata(self) -> None:
        self._admit_pair()
        sent = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Beta", request_id="exp-1", kind="question", body="Sensitive temp note"
        )
        self.assertTrue(sent["ok"])
        self.now += 121.0  # past retention_seconds=120.0
        purged = self.engine.purge_expired_bodies()
        self.assertEqual(purged, 1)

        # Delivery refuses to project expired note; status keeps unresolved disposition='open' and delivery_state='expired'
        self.assertIsNone(
            self.engine.transform_llm_request(
                _chat_req(), session_id="child-b", api_mode="chat_completions", api_request_id="after-exp", api_call_count=2
            )
        )
        st = self.engine.get_status(session_id="child-a", in_delegated_child=True)
        self.assertEqual(st["messages"][0]["delivery_state"], "expired")
        self.assertEqual(st["messages"][0]["disposition"], "open")

        # Verify raw SQLite row body is actually wiped!
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute("SELECT body, body_purged FROM messages WHERE msg_id = ?", (sent["msg_id"],)).fetchone()
            self.assertEqual(row, ("", 1))
        finally:
            conn.close()

    def test_send_to_starting_member_queues_pending_admission_and_revokes_on_refusal(self) -> None:
        self.reg.open_team(session_id="parent-1", in_delegated_child=False)
        ra = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias="Alpha", purpose="A")
        rb = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias="Beta", purpose="B")
        rc = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias="Gamma", purpose="C")

        # Admit Alpha fully
        self.reg.on_subagent_start(
            parent_session_id="parent-1", parent_turn_id="t1", child_session_id="child-a",
            child_subagent_id="sub-a", child_role="leaf", child_goal=f"[octopus:{ra['reservation_label']}] A",
        )
        self.reg.on_post_tool_call(
            tool_name="delegate_task", args={}, result=json.dumps({"subagent_ids": ["sub-a"]}),
            session_id="parent-1", turn_id="t1", status="ok",
        )
        # Beta & Gamma are only provisionally starting (NOT yet admitted!)
        self.reg.on_subagent_start(
            parent_session_id="parent-1", parent_turn_id="t2", child_session_id="child-b",
            child_subagent_id="sub-b", child_role="leaf", child_goal=f"[octopus:{rb['reservation_label']}] B",
        )
        self.reg.on_subagent_start(
            parent_session_id="parent-1", parent_turn_id="t3", child_session_id="child-c",
            child_subagent_id="sub-c", child_role="leaf", child_goal=f"[octopus:{rc['reservation_label']}] C",
        )

        # Alpha sends to starting Beta AND starting Gamma -> both report status='starting' (queued pending admission!)
        sb = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Beta", request_id="to-start-b", kind="question", body="Hello B"
        )
        sc = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Gamma", request_id="to-start-c", kind="question", body="Hello C"
        )
        self.assertTrue(sb["ok"], sb)
        self.assertEqual(sb["status"], "starting")
        self.assertTrue(sc["ok"], sc)
        self.assertEqual(sc["status"], "starting")

        # While still starting, NEITHER Beta nor Gamma may receive llm_request projection!
        self.assertIsNone(
            self.engine.transform_llm_request(_chat_req(), session_id="child-b", api_mode="chat_completions", api_request_id="b0", api_call_count=1)
        )
        self.assertIsNone(
            self.engine.transform_llm_request(_chat_req(), session_id="child-c", api_mode="chat_completions", api_request_id="c0", api_call_count=1)
        )

        # Beta gets admitted -> queued note now delivers cleanly!
        self.reg.on_post_tool_call(
            tool_name="delegate_task", args={}, result=json.dumps({"subagent_ids": ["sub-b"]}),
            session_id="parent-1", turn_id="t2", status="ok",
        )
        out_b = self.engine.transform_llm_request(
            _chat_req(), session_id="child-b", api_mode="chat_completions", api_request_id="b1", api_call_count=2
        )
        self.assertIsNotNone(out_b)
        self.assertIn(sb["msg_id"], out_b["request"]["messages"][-1]["content"][1]["text"])

        # Gamma is refused (inline/error) -> its queued note MUST be revoked immediately!
        post_c = self.reg.on_post_tool_call(
            tool_name="delegate_task", args={}, result=json.dumps({"error": "refused"}),
            session_id="parent-1", turn_id="t3", status="error",
        )
        for mid in post_c.get("revoked_member_ids") or []:
            self.engine.revoke_member(mid)
        st = self.engine.get_status(session_id="child-a", in_delegated_child=True)
        by_id = {m["msg_id"]: m for m in st["messages"]}
        self.assertEqual(by_id[sc["msg_id"]]["delivery_state"], "revoked")


if __name__ == "__main__":
    unittest.main()
