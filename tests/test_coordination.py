"""Exercise the plugin through its registered tools and lifecycle callbacks."""
import json
from pathlib import Path
import tempfile
import unittest

from test_registration import RecordingPluginContext, _load_plugin_package


class Coordination(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = RecordingPluginContext({"lease_seconds": 0.000001}, data_dir=Path(tmp.name), session_key="ses_test")
        self.events = []
        self.ctx.inject_message = lambda text, **kw: self.events.append((text, kw)) is None
        self.plugin = _load_plugin_package("test_octopus_coordination")
        self.plugin.register(self.ctx)
        self.addCleanup(self.ctx.unload_callbacks[0])

    def call(self, tool="team", who="parent", **args):
        self.ctx.set_in_delegated_child(who != "parent")
        handler = self.ctx.tools["octopus_" + tool]["handler"]
        return json.loads(handler(args, session_id=who))

    def hook(self, name, **args):
        return self.ctx.hooks[name][0](**args)

    def start(self, name, role="worker"):
        r = self.call(action="reserve", alias=name, purpose="Check examples", role_kind=role)
        self.assertTrue(r["ok"], r)
        goal = f"[octopus:{r['reservation_label']}] Check examples"
        self.hook("subagent_start", parent_session_id="parent", parent_turn_id=name,
                  child_session_id=name, child_subagent_id="sub-" + name, child_role="leaf", child_goal=goal)
        result = self.hook("post_tool_call", tool_name="delegate_task", args={}, session_id="parent",
                           result=json.dumps({"subagent_ids": ["sub-" + name]}), turn_id=name, status="ok")
        self.assertEqual(result["admitted"], ["sub-" + name])

    def finish(self, name):
        self.hook("subagent_stop", parent_session_id="parent", child_session_id=name, child_status="completed")

    def pair(self, **args):
        opened = self.call(action="open", objective="Review examples", **args)
        self.assertTrue(opened["ok"], opened)
        self.start("First")
        self.start("Second")
        return opened["team_id"]

    def send(self, key="q", kind="question"):
        r = self.call("send", "First", to="Second", request_id=key, kind=kind, body="private example")
        self.assertTrue(r["ok"], r)
        return r["msg_id"]

    def test_delivery_is_not_acceptance(self):
        self.pair()
        mid = self.send()
        self.assertTrue(self.call("ack", "Second", msg_id=mid, disposition="answered")["ok"])
        self.assertFalse(self.call(action="close")["ok"])
        self.assertTrue(self.call("send", "Second", to="First", request_id="a", reply_to=mid,
                                  kind="answer", body="Check the tutorial")["ok"])
        self.assertEqual(self.call("status")["dependencies"][0]["state"], "answered")
        self.assertFalse(self.call(action="close", force=True)["ok"])
        args = dict(action="resolve", msg_id=mid, decision="accepted", reason="Verified the tutorial")
        self.assertFalse(self.call(who="First", **args)["ok"])
        self.assertTrue(self.call(**args)["ok"])
        self.assertTrue(self.call(action="close")["ok"])

    def test_transfer_and_force(self):
        self.pair()
        mid = self.send(kind="verification")
        self.start("Third")
        self.assertTrue(self.call(action="resolve", msg_id=mid, decision="transfer", member="Third",
                                  reason="Different specialism")["ok"])
        self.assertEqual(self.call("status")["unresolved_count"], 1)
        self.assertFalse(self.call(action="close", force="false", reason="test")["ok"])
        self.assertEqual(self.call(action="close", force=True, reason="Cancelled review")["exceptions"], [mid])

    def guard(self, name, args=None, session="parent"):
        self.ctx.set_in_delegated_child(False)
        return self.hook("pre_tool_call", tool_name=name, args=args or {}, session_id=session)

    def test_secretary_and_explicit_recovery(self):
        self.pair(campaign_id="example")
        self.assertIsNone(self.guard("campaign_receipt", session="other"))
        self.assertTrue(self.guard("campaign_receipt"))
        self.assertIsNone(self.guard("campaign_reconcile"))
        self.start("Recorder", "secretary")
        self.assertFalse(self.call(action="recover_writer", reason="unavailable")["ok"])
        self.assertTrue(self.call(action="replace_secretary")["ok"])
        self.assertFalse(self.call(action="recover_writer")["ok"])
        self.assertTrue(self.call(action="recover_writer", reason="Recorder offline")["ok"])
        self.hook("post_tool_call", tool_name="campaign_bind", session_id="parent", args={},
                  result={"mode": "BOUND_ACTIVE", "campaign_id": "example"}, status="ok")
        self.assertIsNone(self.guard("campaign_receipt", {"campaign_id": "example"}))
        self.assertTrue(self.guard("campaign_receipt", {"campaign_id": "different"}))
        self.start("Replacement", "secretary")
        self.assertTrue(self.guard("campaign_work_package"))
        self.assertTrue(self.guard("tool_call", {"calls": [{"name": "campaign_receipt", "arguments": {}}]}))
        self.assertTrue(self.call("send", "First", to="Replacement", kind="submission", request_id="report",
                                  body="Report ready", evidence=["package:example"])["ok"])
        self.assertFalse(self.call(action="close")["ok"])

    def test_idle_wake_coalesces_and_never_relays_peer_input(self):
        self.pair()
        self.finish("Second")
        self.send("info", "evidence")
        self.assertFalse(self.events)
        mid = self.send()
        self.assertEqual(self.send(), mid)
        self.send("more", "material")
        self.assertEqual(len(self.events), 1)
        text, opts = self.events[0]
        self.assertNotIn("private example", text)
        self.assertEqual(opts["session_key"], "ses_test")
        status = self.call("status")
        self.assertEqual(status["unresolved_count"], 2)
        notice = status["coordination"]["notice"]
        self.assertIn(notice, text)
        self.assertFalse(self.call(action="ack_event", notice="old")["ok"])
        self.assertTrue(self.call(action="ack_event", notice=notice)["ok"])
        self.send("next")
        self.assertEqual(len(self.events), 2)
        self.hook("on_session_reset", session_id="parent")
        self.assertFalse(self.call("send", "First", to="Second", body="late", request_id="late")["ok"])
        self.assertEqual(len(self.events), 2)

    def test_finish_after_send_and_denied_permission(self):
        self.pair()
        self.ctx.inject_message = lambda *a, **k: False
        self.send()
        self.assertFalse(self.events)
        self.finish("Second")
        self.assertEqual(self.call("status").get("coordination", {}).get("wake_state"), "refused")
        self.assertEqual(self.call("status")["unresolved_count"], 1)

    def test_escalation_wakes_before_finish(self):
        self.pair()
        self.send(kind="escalation")
        self.assertEqual(len(self.events), 1)

    def test_wave_boundary_and_final_exit(self):
        self.pair(activation_mode="persistent")
        self.assertFalse(self.call(action="end_wave")["ok"])
        self.finish("First")
        self.finish("Second")
        self.assertTrue(self.call(action="end_wave")["ok"])
        self.assertEqual(self.call("status")["mode_state"], "dormant")
        self.assertFalse(self.call(action="reserve", alias="New", purpose="Follow up")["ok"])
        self.assertTrue(self.guard("delegate_task", {"action": "continue", "subagent_id": "sub-First"}))
        self.assertFalse(self.call(action="resume_wave", objective="Unrelated")["ok"])
        self.assertTrue(self.call(action="resume_wave", objective="Review examples")["ok"])
        self.assertTrue(self.guard("delegate_task", {"tasks": [{"goal": "forgot reservation"}]}))
        self.assertIsNone(self.guard("delegate_task", {"action": "continue", "subagent_id": "sub-First"}))
        self.assertTrue(self.call(action="close")["ok"])
        self.assertIsNone(self.guard("delegate_task", {"tasks": [{"goal": "ordinary"}]}))

    def test_persistent_guard_requires_live_reservation(self):
        self.call(action="open", objective="Review", activation_mode="persistent")
        label = self.call(action="reserve", alias="Reader", purpose="Review")["reservation_label"]
        job = {"goal": f"[octopus:{label}] Read"}
        self.assertTrue(self.guard("delegate_task", {"tasks": [job]}))
        job["option"] = "example-route"
        self.assertIsNone(self.guard("delegate_task", {"tasks": [job]}))
        self.assertTrue(self.guard("delegate_task", {"tasks": [job, job]}))
        self.assertFalse(self.call(action="open", objective="Another goal")["ok"])

    def test_native_recovery_requires_confirmed_parent_binding(self):
        self.pair(campaign_id="example")
        self.assertTrue(self.call(action="recover_writer", reason="Recording unavailable")["ok"])
        self.assertTrue(self.guard("campaign_receipt"))
        self.hook("post_tool_call", tool_name="campaign_bind", session_id="parent", args={},
                  result={"mode": "BOUND_ACTIVE", "campaign_id": "example"}, status="ok")
        self.assertIsNone(self.guard("campaign_receipt"))
        self.hook("post_tool_call", tool_name="campaign_unbind", session_id="parent", args={}, result={}, status="ok")
        self.assertTrue(self.guard("campaign_receipt"))

    def test_recorder_failure_notifies_parent(self):
        self.pair(campaign_id="example")
        self.start("Recorder", "secretary")
        self.ctx.set_in_delegated_child(True)
        self.hook("post_tool_call", tool_name="campaign_bind", args={}, result={"error": "denied"},
                  session_id="Recorder", status="error")
        self.assertEqual(len(self.events), 1)

    def test_status_reports_exhaustion_and_no_replay_after_close(self):
        self.pair()
        mid = self.send()
        from test_delivery import _chat_req
        request = self.ctx.middleware["llm_request"][0]
        for n in range(5):
            request(_chat_req(), session_id="Second", api_mode="chat_completions", api_request_id=str(n))
        self.assertEqual(self.call("status")["dependencies"][0]["delivery_state"], "exhausted")
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.call("status")["dependencies"][0]["msg_id"], mid)
        self.assertTrue(self.call(action="close", force=True, reason="End example")["ok"])
        request(_chat_req(), session_id="Second", api_mode="chat_completions", api_request_id="late")
        self.assertEqual(len(self.events), 1)

    def test_disconnect_requires_same_key_and_objective(self):
        self.pair(activation_mode="persistent")
        self.hook("on_session_finalize", session_id="parent", reason="disconnect")
        self.assertEqual(self.call("status")["mode_state"], "suspended")
        self.ctx.sessions._key = "ses_other"
        self.assertFalse(self.call(action="resume_wave", objective="Review examples")["ok"])
        self.ctx.sessions._key = "ses_test"
        self.assertTrue(self.call(action="resume_wave", objective="Review examples")["ok"])
        self.assertTrue(self.guard("delegate_task", {"action": "continue", "subagent_id": "sub-First"}))
        self.start("NewReader")

    def test_concurrent_late_questions_share_one_wake(self):
        import concurrent.futures
        import threading
        self.pair()
        self.finish("Second")
        barrier = threading.Barrier(2)

        def submit(key):
            barrier.wait(timeout=5)
            return self.send(key)

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(len(set(pool.map(submit, ["left", "right"]))), 2)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.call("status")["unresolved_count"], 2)

    def test_no_recovery_while_dormant(self):
        self.pair(activation_mode="persistent", campaign_id="example")
        self.finish("First")
        self.finish("Second")
        self.assertTrue(self.call(action="end_wave")["ok"])
        self.assertFalse(self.call(action="recover_writer", reason="blocked")["ok"])

    def test_follow_up_status_is_not_an_answer(self):
        self.pair()
        mid = self.send()
        self.assertTrue(self.call("send", "Second", to="First", request_id="progress", reply_to=mid,
                                  kind="status", body="Still checking")["ok"])
        self.finish("Second")
        self.assertEqual(self.call("status")["dependencies"][0]["state"], "open")
        self.assertEqual(len(self.events), 1)

    def test_parent_transfer_and_dormant_send(self):
        self.pair(activation_mode="persistent")
        mid = self.send()
        self.start("Third")
        self.finish("Third")
        self.assertTrue(self.call(action="resolve", msg_id=mid, decision="transfer", member="Third",
                                  reason="Check listing")["ok"])
        self.assertEqual(len(self.events), 1)
        self.assertTrue(self.call(action="resolve", msg_id=mid, decision="waived", reason="Out of scope")["ok"])
        self.finish("First")
        self.finish("Second")
        self.assertTrue(self.call(action="end_wave")["ok"])
        self.assertFalse(self.call("send", to="Second", request_id="late", kind="question", body="Late")["ok"])

    def test_no_persistence_without_key(self):
        self.ctx.sessions._key = ""
        self.assertFalse(self.call(action="open", objective="Review", activation_mode="persistent")["ok"])
        self.assertTrue(self.call(action="open", objective="Review")["ok"])

    def test_restart_invalidates_unused_reservations(self):
        from unittest.mock import patch
        self.pair(activation_mode="persistent")
        label = self.call(action="reserve", alias="Extra", purpose="Check")["reservation_label"]
        with patch.dict(self.plugin.TeamRegistry.reconcile_dead_process_members.__globals__, is_pid_alive=lambda pid: False):
            self.plugin.register(self.ctx)
            self.addCleanup(self.ctx.unload_callbacks[-1])
        self.assertEqual(self.call("status")["mode_state"], "suspended")
        self.assertTrue(self.call(action="resume_wave", objective="Review examples")["ok"])
        self.assertTrue(self.guard("delegate_task", {"tasks": [{"goal": f"[octopus:{label}] Check", "option": "demo"}]}))

    def test_missing_identity_does_not_authorize_recording(self):
        self.pair(campaign_id="example")
        self.assertTrue(self.guard("campaign_receipt", session=None))

    def test_only_one_session_may_claim_the_same_parent_key(self):
        self.pair(activation_mode="persistent")
        self.ctx.set_in_delegated_child(False)
        handler = self.ctx.tools["octopus_team"]["handler"]
        result = json.loads(handler({"action": "open", "objective": "Other"}, session_id="second-parent"))
        self.assertFalse(result["ok"])

    def test_sender_counts_match_parent_decisions_without_exposing_other_mail(self):
        self.pair()
        mid = self.send(kind="verification")
        self.assertEqual(self.call("status", "First")["unresolved_count"], 1)
        self.assertEqual(self.call("status", "Second")["unresolved_count"], 0)
        self.assertEqual(self.call("status", "First")["dependencies"], [])
        self.assertEqual(self.call(action="inspect", msg_id=mid)["untrusted_peer_data"]["body"], "private example")
        self.assertFalse(self.call(who="Second", action="inspect", msg_id=mid)["ok"])
        self.assertTrue(self.call(action="resolve", msg_id=mid, decision="accepted", reason="Checked")["ok"])
        self.assertEqual(self.call("status", "First")["unresolved_count"], 0)

    def test_unidentified_spawn_cannot_bypass_persistent_selection(self):
        self.assertIsNone(self.guard("delegate_task", session=None))
        self.pair(activation_mode="persistent")
        self.assertTrue(self.guard("delegate_task", session=None))
        self.assertIsNone(self.guard("delegate_task", {"action": "stop"}, session=None))
        self.assertIsNone(self.guard("delegate_task", session="other"))

    def test_retirement_uses_only_transactional_count(self):
        from unittest.mock import patch
        self.pair()
        self.send()
        with patch.object(self.plugin.DeliveryEngine, "count_unresolved",
                          side_effect=self.plugin.StoreUnavailableError("reader unavailable")):
            self.assertEqual(self.call(action="retire", member="Second")["code"], "unresolved_questions")

    def test_secretary_cannot_claim_reserved_actor(self):
        self.pair(campaign_id="example")
        self.start("Recorder", "secretary")
        result = self.call(who="Recorder", action="verify_secretary", campaign_id="example",
                           actor_id="hermes-parent", run_id="run", preflight_verified=True, verified_version=1)
        self.assertEqual(result["code"], "invalid_actor")

    def test_receipt_observer_rejects_malformed_version(self):
        self.pair(campaign_id="example")
        self.start("Recorder", "secretary")
        self.ctx.set_in_delegated_child(True)
        self.hook("post_tool_call", tool_name="campaign_receipt", session_id="Recorder", status="ok",
                  args={"expected_version": "invalid"}, result={"ok": True, "receipt_id": "example"})

    def test_explicit_restart_needs_matching_owner_before_new_wakes(self):
        from unittest.mock import patch
        self.pair()
        with patch.dict(self.plugin.TeamRegistry.reconcile_dead_process_members.__globals__, is_pid_alive=lambda pid: False):
            self.plugin.register(self.ctx)
            self.addCleanup(self.ctx.unload_callbacks[-1])
        self.assertEqual(self.call("status")["mode_state"], "suspended")
        self.ctx.sessions._key = "ses_other"
        self.assertFalse(self.call(action="open", objective="Review examples")["ok"])
        self.ctx.sessions._key = "ses_test"
        self.assertFalse(self.call(action="open", objective="Different")["ok"])
        self.assertTrue(self.call(action="open", objective="Review examples")["ok"])
        self.assertEqual(self.call("status")["mode_state"], "active")
        self.start("NewReader")
        self.start("NewEditor")
        self.finish("NewEditor")
        self.assertTrue(self.call("send", "NewReader", to="NewEditor", request_id="new", kind="question", body="Check")["ok"])
        self.assertEqual(len(self.events), 1)

    def test_overlapping_calls_do_not_revoke_each_other(self):
        self.call(action="open", objective="Review")
        jobs = {}
        for name in ("Left", "Right"):
            reservation = self.call(action="reserve", alias=name, purpose="Review")
            goal = reservation["goal_tag"] + " Read"
            jobs[name] = {"tasks": [{"goal": goal}]}
            self.hook("subagent_start", parent_session_id="parent", parent_turn_id="shared",
                      child_session_id=name, child_subagent_id="sub-" + name, child_role="leaf", child_goal=goal)
        unrelated = self.hook("post_tool_call", tool_name="delegate_task", session_id="parent", args={},
                              result={"status": "error"}, status="error")
        self.assertEqual(unrelated["revoked"], [])
        for name in ("Right", "Left"):
            result = self.hook("post_tool_call", tool_name="delegate_task", session_id="parent", args=jobs[name],
                               result={"subagent_ids": ["sub-" + name]}, status="ok")
            self.assertEqual(result["revoked"], [])
            self.assertEqual(result["admitted"], ["sub-" + name])

    def test_dormant_team_cannot_revise(self):
        self.pair(activation_mode="persistent")
        self.finish("First")
        self.finish("Second")
        self.assertTrue(self.call(action="end_wave")["ok"])
        self.assertFalse(self.call(action="revise", member="First", purpose="Other")["ok"])

    def test_overlap_continuations_are_independent(self):
        self.call(action="open", objective="Review")
        args = {}
        for name in ("Left", "Right"):
            reservation = self.call(action="reserve", alias=name, purpose="Review")
            goal = reservation["goal_tag"] + " Read"
            sub = "sub-" + name
            args[name] = {"action": "continue", "subagent_id": sub}
            start = dict(parent_session_id="parent", parent_turn_id="shared", child_session_id=name,
                         child_subagent_id=sub, child_role="leaf", child_goal=goal)
            self.hook("subagent_start", **start)
            self.hook("post_tool_call", tool_name="delegate_task", session_id="parent", args={"tasks": [{"goal": goal}]},
                      result={"subagent_ids": [sub]}, status="ok")
            self.finish(name)
            self.hook("on_tool_start", tool_name="delegate_task", args=args[name], session_id="parent", turn_id="shared")
            self.assertEqual(self.hook("subagent_start", **start)["decision"], "provisional_continue")
        for name in ("Right", "Left"):
            result = self.hook("post_tool_call", tool_name="delegate_task", args=args[name], session_id="parent",
                               result={"subagent_ids": ["sub-" + name]}, status="ok")
            self.assertEqual(result["admitted"], ["sub-" + name])
