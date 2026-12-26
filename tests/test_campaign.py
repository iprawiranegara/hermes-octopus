"""Tests for campaign."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from octopus.campaign import (
    CampaignGuard,
    PARENT_ONLY_CAMPAIGN_TOOLS,
    SECRETARY_WRITE_TOOLS,
)
from octopus.delivery import DeliveryEngine, DeliveryPolicy
from octopus.store import OctopusStore
from octopus.teams import TeamRegistry


class TestCampaignSecretaryIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="oct_camp_test_")
        self.db_path = Path(self.tmp.name) / "octopus.sqlite3"
        self.now = 7_000_000.0
        self.store = OctopusStore(self.db_path, clock=lambda: self.now)
        self.reg = TeamRegistry(store=self.store, clock=lambda: self.now)
        self.policy = DeliveryPolicy(max_body_bytes=1024, max_outstanding_per_recipient=8, max_deliveries_per_team=32)
        self.engine = DeliveryEngine(self.reg, self.policy, store=self.store, clock=lambda: self.now)
        self.camp = CampaignGuard(self.reg, store=self.store, campaign_writes_enabled=True, clock=lambda: self.now)

        self.team = self.reg.open_team(
            session_id="parent-1",
            in_delegated_child=False,
            conversation_id="conv-camp-1",
            campaign_id="camp-disposable-001",
            objective="Verify isolated campaign writes",
        )
        self.assertTrue(self.team["ok"], self.team)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def _admit(self, parent_sid: str, label: str, csid: str, csub: str, turn_id: str) -> None:
        self.reg.on_subagent_start(
            parent_session_id=parent_sid,
            parent_turn_id=turn_id,
            child_session_id=csid,
            child_subagent_id=csub,
            child_role="leaf",
            child_goal=f"[octopus:{label}] Work",
        )
        adm = self.reg.on_post_tool_call(
            tool_name="delegate_task",
            args={},
            result=json.dumps({"subagent_ids": [csub]}),
            session_id=parent_sid,
            turn_id=turn_id,
            status="ok",
        )
        self.assertEqual(adm["admitted"], [csub], adm)

    def _observe_bind_and_preflight(
        self, child_sid: str, campaign_id: str, actor_id: str, run_id: str, version: int
    ) -> None:
        r_bind = self.camp.observe_campaign_tool_result(
            tool_name="campaign_bind",
            args={"campaign_id": campaign_id, "actor_id": actor_id, "run_id": run_id},
            result=json.dumps({"ok": True, "campaign_id": campaign_id, "version": version, "actor_id": actor_id, "run_id": run_id}),
            session_id=child_sid,
            in_delegated_child=True,
            status="ok",
        )
        self.assertTrue(r_bind["observed"], r_bind)
        r_pf = self.camp.observe_campaign_tool_result(
            tool_name="campaign_preflight",
            args={"campaign_id": campaign_id},
            result=json.dumps({"ok": True, "campaign_id": campaign_id, "preflight_passed": True, "version": version}),
            session_id=child_sid,
            in_delegated_child=True,
            status="ok",
        )
        self.assertTrue(r_pf["observed"], r_pf)

    def test_writer_renewal_requires_a_matching_prior_claim(self) -> None:
        from types import SimpleNamespace
        from octopus.campaign import _can_renew_writer

        team = SimpleNamespace(team_id="team", secretary_member_id="recorder")
        member = SimpleNamespace(member_id="recorder", execution_generation=3,
                                 child_session_id="now", session_lineage={"before"})
        claim = dict(team_id="team", secretary_member_id="recorder",
                     secretary_generation=1, secretary_session_id="before")
        self.assertTrue(_can_renew_writer(claim, team, member))
        for mismatch in ({"team_id": "other"}, {"secretary_member_id": "other"},
                         {"secretary_generation": 0}, {"secretary_generation": 3},
                         {"secretary_generation": 4}, {"secretary_session_id": "unrelated"}):
            self.assertFalse(_can_renew_writer(claim | mismatch, team, member), mismatch)
        team.secretary_member_id = "other"
        self.assertFalse(_can_renew_writer(claim, team, member))
        team.secretary_member_id = "recorder"
        member.member_id = "other"
        self.assertFalse(_can_renew_writer(claim, team, member))

    def test_delayed_verification_cannot_restore_an_older_generation(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch

        cid = "camp-disposable-001"
        slot = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False,
                                       alias="Recorder", purpose="Record work", role_kind="secretary")
        label = slot["reservation_label"]
        self._admit("parent-1", label, "recorder", "agent-recorder", "start")
        checks = dict(session_id="recorder", in_delegated_child=True, campaign_id=cid,
                      actor_id="Recorder", run_id="run-demo", preflight_verified=True, verified_version=2)
        self._observe_bind_and_preflight("recorder", cid, "Recorder", "run-demo", 2)
        self.assertTrue(self.camp.verify_secretary_binding(**checks)["ok"])
        other = TeamRegistry(store=self.store, clock=lambda: self.now)
        delayed = CampaignGuard(other, store=self.store, campaign_writes_enabled=True, clock=lambda: self.now)
        sampled, release = Event(), Event()
        resolve = other.resolve_caller

        def pause_after_lookup(**kwargs):
            snapshot = resolve(**kwargs)
            sampled.set()
            self.assertTrue(release.wait(10))
            return snapshot

        with patch.object(other, "resolve_caller", pause_after_lookup), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(delayed.verify_secretary_binding, **checks)
            try:
                self.assertTrue(sampled.wait(10))
                self.reg.on_subagent_stop(parent_session_id="parent-1", child_session_id="recorder",
                                          child_status="completed")
                self.reg.on_tool_start(tool_name="delegate_task", session_id="parent-1", turn_id="resume",
                                       args={"action": "continue", "subagent_id": "agent-recorder"})
                self._admit("parent-1", label, "recorder", "agent-recorder", "resume")
                self._observe_bind_and_preflight("recorder", cid, "Recorder", "run-demo", 2)
                current = self.camp.verify_secretary_binding(**checks)
                self.assertTrue(current["ok"], current)
            finally:
                release.set()
            refused = pending.result(timeout=10)
            self.assertFalse(refused["ok"], "old verification replaced the current writer")
            self.assertEqual(refused["code"], "not_authorized")
        with self.store.read_tx() as conn:
            row = conn.execute("SELECT secretary_generation, binding_token FROM campaign_writers").fetchone()
            self.assertEqual(tuple(row), (2, current["binding_token"]))

    def test_continued_secretary_must_renew_before_writing(self) -> None:
        cid = "camp-disposable-001"
        slot = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False,
                                       alias="Recorder", purpose="Record work", role_kind="secretary")
        label = slot["reservation_label"]
        sid = "recorder"
        self._admit("parent-1", label, sid, "agent-recorder", "start")
        child = dict(session_id=sid, in_delegated_child=True)
        identity = dict(campaign_id=cid, actor_id="Recorder", run_id="run-demo")
        verify = self.camp.verify_secretary_binding
        guard = self.camp.evaluate_pre_tool_call
        observe = self.camp.observe_campaign_tool_result
        self._observe_bind_and_preflight(sid, cid, "Recorder", "run-demo", 2)
        initial = verify(**child, **identity, preflight_verified=True, verified_version=2)
        self.assertTrue(initial["ok"], initial)

        for generation, next_sid in ((2, sid), (3, "resumed")):
            stop = self.reg.on_subagent_stop(parent_session_id="parent-1", child_session_id=sid,
                                             child_status="completed")
            self.assertEqual(stop["decision"], "finished")
            self.assertEqual(guard(**child, tool_name="campaign_bind")["action"], "block")
            turn = f"resume-{generation}"
            self.reg.on_tool_start(tool_name="delegate_task", session_id="parent-1", turn_id=turn,
                                   args={"action": "continue", "subagent_id": "agent-recorder"})
            self._admit("parent-1", label, next_sid, "agent-recorder", turn)
            if next_sid != sid:
                self.assertEqual(guard(**child, tool_name="campaign_receipt")["action"], "block")
            sid = next_sid
            child["session_id"] = sid
            self.assertEqual(self.reg.get_member(slot["member_id"]).execution_generation, generation)
            checks = dict(**child, **identity, preflight_verified=True, verified_version=2)
            self.assertEqual(verify(**checks)["code"], "binding_not_observed")
            for tool in (SECRETARY_WRITE_TOOLS - {"campaign_bind"}) | PARENT_ONLY_CAMPAIGN_TOOLS:
                denied = guard(**child, tool_name=tool)
                self.assertIsNotNone(denied, tool)
                self.assertEqual(denied["action"], "block", tool)
            self.assertEqual(guard(**child, tool_name="campaign_bind", args={"campaign_id": "other"})["action"], "block")
            self.assertIsNone(guard(**child, tool_name="campaign_bind", args=identity))
            denied = guard(**child, tool_name="mcp_unknown_campaign_bind")
            self.assertIsNotNone(denied, "unknown binding tool")
            self.assertEqual(denied["action"], "block")
            observe(**child, tool_name="campaign_preflight", result={"ok": True, "version": 2})
            observe(**child, tool_name="campaign_bind", args=identity, result={"ok": True, "version": 2})
            self.assertFalse(verify(**checks)["ok"], "preflight before binding was accepted")
            self.assertEqual(verify(**checks)["code"], "preflight_not_observed")
            observe(**child, tool_name="campaign_preflight", result={"ok": True, "version": 2})
            observe(**child, tool_name="campaign_preflight", result={"complete": False, "version": 2})
            self.assertEqual(verify(**checks)["code"], "preflight_not_observed")
            observe(**child, tool_name="campaign_preflight", result={"ok": True, "version": 2})
            observe(**child, tool_name="campaign_bind", args=identity, result={"error": "denied"}, status="error")
            self.assertEqual(verify(**checks)["code"], "binding_not_observed")
            observe(**child, tool_name="campaign_bind", args=identity, result={"ok": True, "version": 2})
            self.assertEqual(verify(**checks)["code"], "preflight_not_observed")
            observe(**child, tool_name="campaign_preflight", result={"ok": True, "version": 2})
            self.assertEqual(guard(**child, tool_name="campaign_receipt")["action"], "block")
            for wrong in ({"actor_id": "Other"}, {"run_id": "other-run"}):
                refused = verify(**(checks | wrong))
                self.assertFalse(refused["ok"], wrong)
                self.assertEqual(refused["code"], "binding_identity_mismatch")
            self.assertEqual(guard(**child, tool_name="campaign_receipt")["action"], "block")
            renewed = verify(**checks)
            self.assertTrue(renewed["ok"], renewed)
            self.assertNotEqual(renewed["binding_token"], initial["binding_token"])
            initial = renewed
            self.assertIsNone(guard(**child, tool_name="campaign_receipt"))
            with self.store.read_tx() as conn:
                rows = conn.execute("SELECT secretary_session_id, secretary_generation, secretary_member_id "
                                    "FROM campaign_writers WHERE status = 'active'").fetchall()
                self.assertEqual([tuple(r) for r in rows], [(sid, generation, slot["member_id"])])

        receipt = observe(**child, tool_name="campaign_receipt", args={"receipt_id": "sample-receipt"},
                          result={"ok": True, "campaign_id": cid, "version": 3})
        self.assertEqual(receipt["status"], "confirmed")
        self.assertEqual(receipt["recorded_version"], 3)

    def test_registry_reset_removes_verified_campaign_session(self) -> None:
        cid = "camp-disposable-001"
        slot = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False,
                                       alias="Recorder", purpose="Record work", role_kind="secretary")
        self._admit("parent-1", slot["reservation_label"], "recorder", "agent-recorder", "turn-bind")
        self._observe_bind_and_preflight("recorder", cid, "Recorder", "run-demo", 2)
        check = self.camp.verify_secretary_binding(
            session_id="recorder", in_delegated_child=True, campaign_id=cid,
            actor_id="Recorder", run_id="run-demo", preflight_verified=True, verified_version=2,
        )
        self.assertTrue(check["ok"], check)
        with self.store.read_tx() as conn:
            row = conn.execute("SELECT bound_ok, preflight_ok FROM campaign_session_checks "
                               "WHERE session_id = ? AND campaign_id = ?", ("recorder", cid)).fetchone()
            self.assertEqual(tuple(row), (1, 1))
        self.reg.clear()
        with self.store.read_tx() as conn:
            for table in ("campaign_session_checks", "campaign_writers", "teams"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
        self.assertIsNone(self.reg.get_team(self.team["team_id"]))

    def test_campaign_parent_retains_reconciliation_not_recording(self) -> None:
        self.assertFalse(self.reg.get_team(self.team["team_id"]).secretary_member_id)
        worker = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False,
                                         alias="Reader", purpose="Inspect example")
        self._admit("parent-1", worker["reservation_label"], "reader", "agent-reader", "turn-a")
        for tool in ("campaign_work_package", "campaign_receipt", "campaign_reconcile"):
            verdict = self.camp.evaluate_pre_tool_call(
                tool_name=tool, session_id="parent-1", in_delegated_child=False)
            if tool == "campaign_reconcile":
                self.assertIsNone(verdict)
            else:
                self.assertEqual(verdict["action"], "block")
            denied = self.camp.evaluate_pre_tool_call(
                tool_name=tool, session_id="reader", in_delegated_child=True)
            self.assertEqual(denied["action"], "block")
        self.assertFalse(self.reg.get_team(self.team["team_id"]).secretary_member_id)

    def test_incomplete_preflight_blocks_initial_and_existing_writer(self) -> None:
        cid = "camp-disposable-001"
        slot = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False,
                                       alias="Recorder", purpose="Record work", role_kind="secretary")
        self._admit("parent-1", slot["reservation_label"], "recorder", "agent-recorder", "turn-b")
        child = dict(session_id="recorder", in_delegated_child=True)
        verify = dict(**child, campaign_id=cid, actor_id="recorder", run_id="run-1",
                      preflight_verified=True, verified_version=2)
        observe = self.camp.observe_campaign_tool_result
        observe(**child, tool_name="campaign_bind", args={"actor": "recorder", "run_id": "run-1"},
                result={"mode": "BOUND_ACTIVE", "version": 2, "campaign_id": cid})
        def preflight(complete):
            return observe(**child, tool_name="campaign_preflight", result={
                "complete": complete, "campaign_id": cid, "lifecycle": "EXECUTING", "version": 2})
        self.assertFalse(preflight(False)["preflight_ok"])
        self.assertEqual(self.camp.verify_secretary_binding(**verify)["code"], "preflight_not_observed")
        self.assertTrue(preflight(True)["preflight_ok"])
        self.assertTrue(self.camp.verify_secretary_binding(**verify)["ok"])
        self.assertIsNone(self.camp.evaluate_pre_tool_call(**child, tool_name="campaign_receipt"))
        self.assertFalse(preflight(False)["preflight_ok"])
        self.assertEqual(self.camp.evaluate_pre_tool_call(**child, tool_name="campaign_receipt")["action"], "block")
        self.assertTrue(preflight(True)["preflight_ok"])
        self.assertTrue(self.camp.verify_secretary_binding(**verify)["ok"])
        self.assertIsNone(self.camp.evaluate_pre_tool_call(**child, tool_name="campaign_receipt"))

        for invalid in ({"error": "failed"}, {"complete": None, "version": 2},
                        {"campaign_id": "other", "version": 2}, "not JSON"):
            observe(**child, tool_name="campaign_preflight", result=invalid)
            self.assertEqual(self.camp.evaluate_pre_tool_call(**child, tool_name="campaign_receipt")["action"], "block")
            self.assertTrue(preflight(True)["preflight_ok"])
            self.assertEqual(self.camp.evaluate_pre_tool_call(**child, tool_name="campaign_receipt")["action"], "block")
            self.assertTrue(self.camp.verify_secretary_binding(**verify)["ok"])
        observe(**child, tool_name="campaign_unbind", result={"mode": "UNBOUND"})
        self.assertFalse(preflight(True)["preflight_ok"])
        self.assertEqual(self.camp.verify_secretary_binding(**verify)["code"], "binding_not_observed")

    def test_public_receipt_data_preserves_producer_and_artifact(self) -> None:
        child = dict(session_id="recorder", in_delegated_child=True)
        cid = "camp-disposable-001"
        slot = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False,
                                       alias="Recorder", purpose="Record work", role_kind="secretary")
        self._admit("parent-1", slot["reservation_label"], "recorder", "agent-recorder", "turn-c")
        self._observe_bind_and_preflight("recorder", cid, "Recorder", "run-demo", 2)
        check = self.camp.verify_secretary_binding(**child, campaign_id=cid, actor_id="Recorder",
            run_id="run-demo", preflight_verified=True, verified_version=2)
        self.assertTrue(check["ok"], check)
        args = {"actor": "Recorder", "run_id": "run-demo", "work_package_id": "pkg",
                "expected_version": 2, "kind": "evidence", "receipt_id": "example-receipt",
                "data": {"summary": "Reader: checked the sample.", "artifacts": [
                    {"artifact_id": "sample", "creator": "Reader", "path": "sample.txt", "risk": "standard"}]}}
        self.camp.observe_campaign_tool_result(**child, tool_name="campaign_receipt", args=args,
            result={"campaign_id": cid, "version": 3})
        with self.store.read_tx() as conn:
            row = conn.execute("SELECT * FROM campaign_receipts_index WHERE receipt_id = ?",
                               (args["receipt_id"],)).fetchone()
        self.assertEqual(row["summary"], args["data"]["summary"])
        self.assertEqual(json.loads(row["artifact_refs_json"]), ["sample.txt"])
        self.assertEqual(row["recorder_alias"], "Recorder")

    def test_ordinary_non_octopus_child_remains_100_percent_inert(self) -> None:
        # 1. With no team open anywhere, ordinary child MUST pass through untouched
        with tempfile.TemporaryDirectory() as tmp2:
            s0 = OctopusStore(Path(tmp2) / "empty.sqlite3", clock=lambda: self.now)
            r0 = TeamRegistry(store=s0, clock=lambda: self.now)
            c0 = CampaignGuard(r0, store=s0, clock=lambda: self.now)
            try:
                for tname in ("campaign_bind", "campaign_receipt", "campaign_work_package", "campaign_update", "campaign_reconcile"):
                    self.assertIsNone(
                        c0.evaluate_pre_tool_call(tool_name=tname, args={}, session_id="ordinary-child", in_delegated_child=True)
                    )
            finally:
                s0.close()

        # 2. Even when parent-1 has an open campaign Octopus team, an unrelated ordinary child from parent-ordinary stays untouched!
        self.reg.on_subagent_start(
            parent_session_id="parent-ordinary",
            parent_turn_id="t-ord",
            child_session_id="ordinary-child-other-chat",
            child_subagent_id="sub-ord",
            child_role="leaf",
            child_goal="Return evidence via campaign_receipt",
        )
        self.assertIsNone(
            self.camp.evaluate_pre_tool_call(
                tool_name="campaign_receipt", args={}, session_id="ordinary-child-other-chat", in_delegated_child=True
            )
        )

        # 3. Conversely, an untagged child spawned by parent-1 (who owns an open campaign Octopus team) IS guarded!
        self.reg.on_subagent_start(
            parent_session_id="parent-1",
            parent_turn_id="t-untagged",
            child_session_id="untagged-child-of-campaign-team",
            child_subagent_id="sub-untagged",
            child_role="leaf",
            child_goal="Sneak a campaign write without [octopus:...] tag",
        )
        blk = self.camp.evaluate_pre_tool_call(
            tool_name="campaign_receipt", args={}, session_id="untagged-child-of-campaign-team", in_delegated_child=True
        )
        self.assertIsNotNone(blk)
        self.assertEqual(blk["action"], "block")

    def test_forbidden_actions_blocked_first_parent_only_non_secretary_missing_identity_and_simultaneous_secretaries(self) -> None:
        # Reserve one ordinary worker and one Secretary
        rw = self.reg.reserve_member(
            session_id="parent-1", in_delegated_child=False, alias="Researcher-W", purpose="Investigate", role_kind="worker"
        )
        rs = self.reg.reserve_member(
            session_id="parent-1", in_delegated_child=False, alias="Ledger-Scribe", purpose="Maintain campaign ledger", role_kind="secretary"
        )
        self.assertTrue(rw["ok"] and rs["ok"])

        # Simultaneous second Secretary in SAME team rejected!
        rs_dup = self.reg.reserve_member(
            session_id="parent-1", in_delegated_child=False, alias="Second-Scribe", purpose="Duplicate", role_kind="secretary"
        )
        self.assertFalse(rs_dup["ok"])
        self.assertEqual(rs_dup["code"], "secretary_already_assigned")

        # Simultaneous second Secretary in ANOTHER team on the SAME campaign_id rejected!
        self.reg.open_team(session_id="parent-other", in_delegated_child=False, campaign_id="camp-disposable-001")
        rs_cross = self.reg.reserve_member(
            session_id="parent-other", in_delegated_child=False, alias="Other-Scribe", purpose="Cross-team", role_kind="secretary"
        )
        self.assertFalse(rs_cross["ok"])
        self.assertEqual(rs_cross["code"], "secretary_already_assigned")

        self._admit("parent-1", rw["reservation_label"], "child-w", "sub-w", "t1")
        self._admit("parent-1", rs["reservation_label"], "child-s", "sub-s", "t2")

        v_no_bind = self.camp.verify_secretary_binding(
            session_id="child-s",
            in_delegated_child=True,
            campaign_id="camp-disposable-001",
            actor_id="secretary:Ledger-Scribe",
            run_id="run-s-1",
            preflight_verified=True,
            verified_version=2,
        )
        self.assertFalse(v_no_bind["ok"])
        self.assertEqual(v_no_bind["code"], "binding_not_observed")
        # Still blocked on campaign_receipt!
        self.assertIsNotNone(
            self.camp.evaluate_pre_tool_call(tool_name="campaign_receipt", args={}, session_id="child-s", in_delegated_child=True)
        )

        # Observe campaign_bind ONLY -> still refused for missing preflight!
        self.camp.observe_campaign_tool_result(
            tool_name="campaign_bind",
            args={"campaign_id": "camp-disposable-001", "actor_id": "secretary:Ledger-Scribe", "run_id": "run-s-1"},
            result=json.dumps({"ok": True, "campaign_id": "camp-disposable-001", "version": 2}),
            session_id="child-s",
            in_delegated_child=True,
            status="ok",
        )
        v_no_pf = self.camp.verify_secretary_binding(
            session_id="child-s",
            in_delegated_child=True,
            campaign_id="camp-disposable-001",
            actor_id="secretary:Ledger-Scribe",
            run_id="run-s-1",
            preflight_verified=True,
            verified_version=2,
        )
        self.assertFalse(v_no_pf["ok"])
        self.assertEqual(v_no_pf["code"], "preflight_not_observed")

        # Observe campaign_preflight -> NOW verify_secretary succeeds!
        self.camp.observe_campaign_tool_result(
            tool_name="campaign_preflight",
            args={"campaign_id": "camp-disposable-001"},
            result=json.dumps({"ok": True, "campaign_id": "camp-disposable-001", "preflight_passed": True, "version": 2}),
            session_id="child-s",
            in_delegated_child=True,
            status="ok",
        )
        v = self.camp.verify_secretary_binding(
            session_id="child-s",
            in_delegated_child=True,
            campaign_id="camp-disposable-001",
            actor_id="secretary:Ledger-Scribe",
            run_id="run-s-1",
            preflight_verified=True,
            verified_version=2,
        )
        self.assertTrue(v["ok"], v)

        # 1. Parent-only tools MUST be blocked for BOTH ordinary worker AND verified Secretary!
        for tool_name in sorted(PARENT_ONLY_CAMPAIGN_TOOLS):
            bw = self.camp.evaluate_pre_tool_call(tool_name=tool_name, args={}, session_id="child-w", in_delegated_child=True)
            bs = self.camp.evaluate_pre_tool_call(tool_name=tool_name, args={}, session_id="child-s", in_delegated_child=True)
            self.assertIsNotNone(bw, f"worker must be blocked on {tool_name}")
            self.assertEqual(bw["action"], "block")
            self.assertIsNotNone(bs, f"secretary must be blocked on {tool_name}")
            self.assertEqual(bs["action"], "block")

        # 2. Non-Secretary worker MUST be blocked on ALL Secretary write tools!
        for tool_name in sorted(SECRETARY_WRITE_TOOLS):
            bw = self.camp.evaluate_pre_tool_call(tool_name=tool_name, args={}, session_id="child-w", in_delegated_child=True)
            self.assertIsNotNone(bw, f"ordinary worker must be blocked on {tool_name}")
            self.assertEqual(bw["action"], "block")

        # 3. Missing identity MUST fail closed on protected campaign tools!
        for bad_sid, bad_flag in (("", True), (None, True), ("child-s", None)):
            bm = self.camp.evaluate_pre_tool_call(
                tool_name="campaign_receipt", args={}, session_id=bad_sid, in_delegated_child=bad_flag
            )
            self.assertIsNotNone(bm)
            self.assertEqual(bm["action"], "block")

        # 4. Secretary impersonating parent actor in args MUST be blocked!
        imp = self.camp.evaluate_pre_tool_call(
            tool_name="campaign_receipt",
            args={"actor": "parent", "receipt_id": "rcpt-1"},
            session_id="child-s",
            in_delegated_child=True,
        )
        self.assertIsNotNone(imp)
        self.assertEqual(imp["action"], "block")

        # 5. Verified Secretary IS allowed on campaign_receipt with its own actor!
        ok_sec = self.camp.evaluate_pre_tool_call(
            tool_name="campaign_receipt",
            args={"actor": "secretary:Ledger-Scribe", "receipt_id": "rcpt-1"},
            session_id="child-s",
            in_delegated_child=True,
        )
        self.assertIsNone(ok_sec)

        # 6. Parent (and ordinary non-Octopus parent chats) remain completely allowed!
        self.assertIsNone(
            self.camp.evaluate_pre_tool_call(tool_name="campaign_reconcile", args={}, session_id="parent-1", in_delegated_child=False)
        )
        self.assertIsNone(
            self.camp.evaluate_pre_tool_call(tool_name="campaign_finish", args={}, session_id="ordinary-chat-99", in_delegated_child=False)
        )

    def test_secretary_receipt_attribution_lost_ack_dedup_single_stale_refresh_and_revoke_before_replace(self) -> None:
        rw = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias="Worker-W", purpose="Compute")
        rs1 = self.reg.reserve_member(
            session_id="parent-1", in_delegated_child=False, alias="Scribe-1", purpose="Secretary", role_kind="secretary"
        )
        self._admit("parent-1", rw["reservation_label"], "child-w", "sub-w", "t1")
        self._admit("parent-1", rs1["reservation_label"], "child-s1", "sub-s1", "t2")

        # Before preflight verification, Secretary writes are blocked!
        pre_block = self.camp.evaluate_pre_tool_call(
            tool_name="campaign_receipt", args={"receipt_id": "rcpt-a"}, session_id="child-s1", in_delegated_child=True
        )
        self.assertIsNotNone(pre_block)
        self.assertEqual(pre_block["action"], "block")

        # Verify Scribe-1 own binding & preflight (after real post_tool_call observation!)
        self._observe_bind_and_preflight("child-s1", "camp-disposable-001", "secretary:Scribe-1", "run-s1", 3)
        v1 = self.camp.verify_secretary_binding(
            session_id="child-s1", in_delegated_child=True, campaign_id="camp-disposable-001",
            actor_id="secretary:Scribe-1", run_id="run-s1", preflight_verified=True, verified_version=3,
        )
        self.assertTrue(v1["ok"], v1)

        # Record receipt distinguishing recorder (Scribe-1) from producer (Worker-W)
        sub = self.camp.register_receipt_submission(
            session_id="child-s1", in_delegated_child=True,
            receipt_id="rcpt-pkg1-001", package_id="pkg-1",
            producer_member_id=rw["member_id"], producer_alias="Worker-W",
            expected_version=3, artifact_refs=["evidence/check1.json"],
            summary="Worker-W: check C passed; ready for parent review",
        )
        self.assertTrue(sub["ok"], sub)
        self.assertEqual(sub["recorder_alias"], "Scribe-1")
        self.assertEqual(sub["producer_alias"], "Worker-W")

        # Simulated lost acknowledgement -> lookup existing receipt_id prevents duplicate submission!
        dup = self.camp.register_receipt_submission(
            session_id="child-s1", in_delegated_child=True,
            receipt_id="rcpt-pkg1-001", package_id="pkg-1",
            producer_member_id=rw["member_id"], producer_alias="Worker-W",
            expected_version=3, artifact_refs=["evidence/check1.json"],
            summary="Worker-W: check C passed; ready for parent review",
        )
        self.assertTrue(dup["ok"])
        self.assertTrue(dup["already_registered"])
        self.assertEqual(dup["receipt_id"], "rcpt-pkg1-001")

        # Stale version conflict: refresh ONCE succeeds, SECOND refresh refused!
        ref1 = self.camp.refresh_version_once(
            session_id="child-s1", in_delegated_child=True, receipt_id="rcpt-pkg1-001", new_verified_version=4
        )
        self.assertTrue(ref1["ok"], ref1)
        self.assertEqual(ref1["expected_version"], 4)
        ref2 = self.camp.refresh_version_once(
            session_id="child-s1", in_delegated_child=True, receipt_id="rcpt-pkg1-001", new_verified_version=5
        )
        self.assertFalse(ref2["ok"])
        self.assertEqual(ref2["code"], "refresh_limit_exceeded")

        # Mark receipt confirmed at version 4
        conf = self.camp.mark_receipt_outcome(
            session_id="child-s1", in_delegated_child=True, receipt_id="rcpt-pkg1-001", status="confirmed", recorded_version=4
        )
        self.assertTrue(conf["ok"], conf)

        # Revoke-before-replace: revoke Scribe-1 FIRST -> old Scribe-1 immediately blocked!
        rev = self.camp.revoke_secretary_for_replacement(
            session_id="parent-1", in_delegated_child=False,
            pending_evidence=["evidence/pkg2-pending.json"],
            decisions=["Use the sample baseline"],
            blockers=["Awaiting verifier check on pkg-2"],
        )
        self.assertTrue(rev["ok"], rev)
        self.assertEqual(rev["handoff"]["last_verified_version"], 4)
        self.assertIn("rcpt-pkg1-001", rev["handoff"]["receipt_ids"])

        # Old writer Scribe-1 MUST NOW BE BLOCKED on every campaign write including campaign_bind
        for tname in ("campaign_bind", "campaign_receipt"):
            old_blocked = self.camp.evaluate_pre_tool_call(
                tool_name=tname, args={"receipt_id": "rcpt-stale"}, session_id="child-s1", in_delegated_child=True
            )
            self.assertIsNotNone(old_blocked)
            self.assertEqual(old_blocked["action"], "block")
        # Even if old member status were manually forced back to running (simulating retire failure), verify_secretary refuses!
        self.reg._members[rs1["member_id"]].status = "running"
        self.reg._session_to_member["child-s1"] = rs1["member_id"]
        react = self.camp.verify_secretary_binding(
            session_id="child-s1", in_delegated_child=True, campaign_id="camp-disposable-001",
            actor_id="secretary:Scribe-1", run_id="run-s1", preflight_verified=True, verified_version=3,
        )
        self.assertFalse(react["ok"])
        self.assertEqual(react["code"], "secretary_revoked")
        self.reg._members[rs1["member_id"]].status = "retired"
        self.reg._session_to_member.pop("child-s1", None)

        # Appoint replacement Scribe-2, admit -> CAN call campaign_bind before verify_secretary, STILL blocked on campaign_receipt!
        rs2 = self.reg.reserve_member(
            session_id="parent-1", in_delegated_child=False, alias="Scribe-2", purpose="Replacement Secretary", role_kind="secretary"
        )
        self.assertTrue(rs2["ok"], rs2)
        self._admit("parent-1", rs2["reservation_label"], "child-s2", "sub-s2", "t3")
        self.assertIsNone(
            self.camp.evaluate_pre_tool_call(
                tool_name="campaign_bind", args={"campaign_id": "camp-disposable-001"},
                session_id="child-s2", in_delegated_child=True,
            )
        )
        s2_pre_verify = self.camp.evaluate_pre_tool_call(
            tool_name="campaign_receipt", args={"campaign_id": "camp-disposable-001"},
            session_id="child-s2", in_delegated_child=True,
        )
        self.assertIsNotNone(s2_pre_verify)
        self.assertEqual(s2_pre_verify["action"], "block")

        self._observe_bind_and_preflight("child-s2", "camp-disposable-001", "secretary:Scribe-2", "run-s2", 4)
        v2 = self.camp.verify_secretary_binding(
            session_id="child-s2", in_delegated_child=True, campaign_id="camp-disposable-001",
            actor_id="secretary:Scribe-2", run_id="run-s2", preflight_verified=True, verified_version=4,
        )
        self.assertTrue(v2["ok"], v2)
        self.assertEqual(v2["handoff"]["decisions"], ["Use the sample baseline"])
        # Live post_tool_call observation of campaign_receipt indexes into campaign_receipts_index!
        obs_rcpt = self.camp.observe_campaign_tool_result(
            tool_name="campaign_receipt",
            args={
                "campaign_id": "camp-disposable-001", "receipt_id": "rcpt-2", "work_package_id": "wp-2",
                "producer": "Worker-W", "recorder_actor": "secretary:Scribe-2", "artifact_path": "ev/2.json", "expected_version": 4,
            },
            result=json.dumps({"ok": True, "receipt_id": "rcpt-2", "version": 5}),
            session_id="child-s2",
            in_delegated_child=True,
            status="ok",
        )
        self.assertTrue(obs_rcpt["observed"], obs_rcpt)
        self.assertEqual(obs_rcpt["recorded_version"], 5)
        self.assertIsNone(
            self.camp.evaluate_pre_tool_call(
                tool_name="campaign_receipt", args={"actor": "secretary:Scribe-2", "campaign_id": "camp-disposable-001", "receipt_id": "rcpt-2"},
                session_id="child-s2", in_delegated_child=True,
            )
        )
        # Cross-campaign mutation attempt blocked even for verified Secretary!
        cross_camp = self.camp.evaluate_pre_tool_call(
            tool_name="campaign_receipt", args={"actor": "secretary:Scribe-2", "campaign_id": "camp-FOREIGN-999"},
            session_id="child-s2", in_delegated_child=True,
        )
        self.assertIsNotNone(cross_camp)
        self.assertEqual(cross_camp["action"], "block")
        # MCP-prefixed parent-only tool blocked even if raw MCP server exposed!
        mcp_blk = self.camp.evaluate_pre_tool_call(
            tool_name="mcp__agent-campaign-manager__campaign_reconcile", args={},
            session_id="child-s2", in_delegated_child=True,
        )
        self.assertIsNotNone(mcp_blk)
        self.assertEqual(mcp_blk["action"], "block")

        # Compaction rotation of Scribe-2 migrates writer session & blocks old rotated segment!
        self.reg.on_post_compaction(session_id="child-s2-rot", old_session_id="child-s2")
        self.camp.on_secretary_session_rotated(member_id=rs2["member_id"], new_session_id="child-s2-rot")
        self.assertIsNotNone(
            self.camp.evaluate_pre_tool_call(
                tool_name="campaign_receipt", args={}, session_id="child-s2", in_delegated_child=True
            )
        )
        self.assertIsNone(
            self.camp.evaluate_pre_tool_call(
                tool_name="campaign_receipt", args={"actor": "secretary:Scribe-2"}, session_id="child-s2-rot", in_delegated_child=True
            )
        )

    def test_freeze_campaign_writes_blocks_campaign_while_keeping_peer_communication_usable(self) -> None:
        rw = self.reg.reserve_member(session_id="parent-1", in_delegated_child=False, alias="Worker-A", purpose="A")
        rs = self.reg.reserve_member(
            session_id="parent-1", in_delegated_child=False, alias="Scribe-1", purpose="Secretary", role_kind="secretary"
        )
        self._admit("parent-1", rw["reservation_label"], "child-a", "sub-a", "t1")
        self._admit("parent-1", rs["reservation_label"], "child-s", "sub-s", "t2")
        self._observe_bind_and_preflight("child-s", "camp-disposable-001", "secretary:Scribe-1", "run-s1", 1)
        self.camp.verify_secretary_binding(
            session_id="child-s", in_delegated_child=True, campaign_id="camp-disposable-001",
            actor_id="secretary:Scribe-1", run_id="run-s1", preflight_verified=True, verified_version=1,
        )

        # Freeze campaign recording (e.g. if coverage check fails)
        self.camp.freeze_campaign_writes(campaign_id="camp-disposable-001", reason="coverage_incomplete")
        blk = self.camp.evaluate_pre_tool_call(
            tool_name="campaign_receipt", args={}, session_id="child-s", in_delegated_child=True
        )
        self.assertIsNotNone(blk)
        self.assertEqual(blk["action"], "block")

        # Unbound peer communication STILL works independently!
        sent = self.engine.send_message(
            session_id="child-a", in_delegated_child=True, to="Scribe-1", request_id="unbound-1", kind="status", body="Still talking"
        )
        self.assertTrue(sent["ok"], sent)


if __name__ == "__main__":
    unittest.main()
