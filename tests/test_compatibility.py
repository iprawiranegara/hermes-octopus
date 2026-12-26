"""Tests for compatibility."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
HERMES_PYTHON = os.environ.get("HERMES_PYTHON", "")
HERMES_SOURCE = os.environ.get("HERMES_SOURCE", "")


def _load_plugin_pkg(alias: str = "hermes_octopus_compat_test"):
    spec = importlib.util.spec_from_file_location(
        alias,
        PLUGIN_ROOT / "__init__.py",
        submodule_search_locations=[str(PLUGIN_ROOT)],
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeState:
    def __init__(self, d: Path) -> None:
        self.sdk_data_dir = d
        self.data_dir = d


class _FakeSessions:
    def __init__(self, key: str = "") -> None:
        self._key = key

    def identity(self) -> dict[str, Any]:
        return {"key": self._key, "origin": {"platform": "local"}}


class _CompatContext:
    def __init__(self, data_dir: Path, *, cfg: dict[str, Any] | None = None, omit: set[str] | None = None) -> None:
        self.tools: dict[str, Any] = {}
        self.hooks: dict[str, list[Any]] = {}
        self.middlewares: dict[str, list[Any]] = {}
        self.skills: dict[str, Any] = {}
        self.unload_callbacks: list[Any] = []
        self._cfg = dict(cfg or {})
        self._in_child = False
        self.state = _FakeState(data_dir)
        self.sessions = _FakeSessions("agent:main:tui:dm:parent-1")
        self.profile_name = "default"
        for attr in (omit or set()):
            setattr(self, attr, None)

    def get_config(self, key: str, default: Any = None) -> Any:
        return self._cfg.get(key, default)

    def in_delegated_child(self) -> bool:
        return self._in_child

    def register_skill(self, name: str, path: str, description: str = "", frontmatter: Any = None) -> None:
        self.skills[name] = {"path": path, "description": description, "frontmatter": frontmatter}

    def register_tool(self, *, name: str, toolset: str, schema: Any, handler: Any, description: str = "", override: bool = False) -> None:
        assert override is False
        self.tools[name] = handler

    def register_hook(self, event: str, callback: Any) -> None:
        self.hooks.setdefault(event, []).append(callback)

    def register_middleware(self, name: str, callback: Any) -> None:
        self.middlewares.setdefault(name, []).append(callback)

    def on_unload(self, callback: Any) -> None:
        self.unload_callbacks.append(callback)


class TestPluginCompatibility(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="oct_compat_"))
        self.pkg = _load_plugin_pkg(f"hermes_octopus_compat_{id(self)}")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)
        for k in list(sys.modules):
            if k.startswith(f"hermes_octopus_compat_{id(self)}"):
                sys.modules.pop(k, None)

    def _admit_worker(self, ctx: _CompatContext, parent_sid: str, label: str, child_sid: str, sub_id: str, turn_id: str) -> None:
        for fn in ctx.hooks["subagent_start"]:
            fn(
                parent_session_id=parent_sid,
                parent_turn_id=turn_id,
                child_session_id=child_sid,
                child_subagent_id=sub_id,
                child_role="leaf",
                child_goal=f"[octopus:{label}] Worker task",
            )
        for fn in ctx.hooks["post_tool_call"]:
            fn(
                tool_name="delegate_task",
                args={},
                result=json.dumps({"subagent_ids": [sub_id]}),
                session_id=parent_sid,
                turn_id=turn_id,
                status="ok",
            )

    def test_delivery_engine_reloads_cross_process_messages_via_write_epoch(self) -> None:
        db_path = self.tmp / "shared.sqlite3"
        ctx_a = _CompatContext(self.tmp / "a", cfg={"db_path": str(db_path)})
        ctx_b = _CompatContext(self.tmp / "b", cfg={"db_path": str(db_path)})
        self.pkg.register(ctx_a)
        self.pkg.register(ctx_b)
        try:
            # Process A opens team & admits WorkerA and WorkerB
            opened = json.loads(ctx_a.tools["octopus_team"]({"action": "open"}, session_id="p1"))
            self.assertTrue(opened["ok"])
            r_a = json.loads(ctx_a.tools["octopus_team"]({"action": "reserve", "alias": "WA", "purpose": "A"}, session_id="p1"))
            r_b = json.loads(ctx_a.tools["octopus_team"]({"action": "reserve", "alias": "WB", "purpose": "B"}, session_id="p1"))
            self._admit_worker(ctx_a, "p1", r_a["reservation_label"], "c-a", "sa-a", "t1")
            self._admit_worker(ctx_a, "p1", r_b["reservation_label"], "c-b", "sa-b", "t2")

            # Process B (separate DeliveryEngine + TeamRegistry on same SQLite!) sends peer message WA -> WB
            ctx_b._in_child = True
            sent = json.loads(
                ctx_b.tools["octopus_send"](
                    {"to": "WB", "request_id": "cross-proc-1", "kind": "question", "body": "Cross-process hello"},
                    session_id="c-a",
                )
            )
            self.assertTrue(sent["ok"], sent)

            # Process A's DeliveryEngine MUST observe the new message cleanly via write_epoch reload!
            ctx_a._in_child = True
            inbox = json.loads(ctx_a.tools["octopus_inbox"]({}, session_id="c-b"))
            self.assertTrue(inbox["ok"], inbox)
            self.assertEqual(len(inbox["messages"]), 1)
            self.assertEqual(inbox["messages"][0]["msg_id"], sent["msg_id"])

            req = {"messages": [{"role": "tool", "tool_call_id": "tc1", "content": "{\"ok\": true}"}]}
            transformed = ctx_a.middlewares["llm_request"][0](
                request=req,
                session_id="c-b",
                api_mode="chat_completions",
                api_request_id="req-cross-1",
            )
            self.assertIsNotNone(transformed)
            self.assertIn(sent["msg_id"], json.dumps(transformed))
        finally:
            for cb in ctx_a.unload_callbacks + ctx_b.unload_callbacks:
                cb()

    def test_ordinary_chat_soak_zero_writes_zero_reloads_with_60_closed_teams(self) -> None:
        db_path = self.tmp / "soak.sqlite3"
        ctx = _CompatContext(self.tmp / "soak", cfg={"db_path": str(db_path)})
        self.pkg.register(ctx)
        try:
            # Seed 60 closed teams with members and messages
            for i in range(60):
                psid = f"closed-parent-{i}"
                opened = json.loads(ctx.tools["octopus_team"]({"action": "open", "objective": f"Team {i}"}, session_id=psid))
                self.assertTrue(opened["ok"])
                r1 = json.loads(ctx.tools["octopus_team"]({"action": "reserve", "alias": "W1", "purpose": "A"}, session_id=psid))
                r2 = json.loads(ctx.tools["octopus_team"]({"action": "reserve", "alias": "W2", "purpose": "B"}, session_id=psid))
                self._admit_worker(ctx, psid, r1["reservation_label"], f"c1-{i}", f"sa1-{i}", f"t1-{i}")
                self._admit_worker(ctx, psid, r2["reservation_label"], f"c2-{i}", f"sa2-{i}", f"t2-{i}")
                ctx._in_child = True
                ctx.tools["octopus_send"]({"to": "W2", "request_id": f"m-{i}", "kind": "evidence", "body": f"Note {i}"}, session_id=f"c1-{i}")
                ctx._in_child = False
                closed = json.loads(ctx.tools["octopus_team"]({"action": "close", "force": True, "reason": "End fixture"}, session_id=psid))
                self.assertTrue(closed["ok"])

            with sqlite3.connect(str(db_path)) as c:
                epoch_before = int(c.execute("SELECT value FROM meta WHERE key='write_epoch'").fetchone()[0])
                audit_before = int(c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])

            # Instrument SQLite total_changes via direct connection check & measure 500 ordinary-chat cycles!
            latencies_ms: list[float] = []
            req_template = {"messages": [{"role": "user", "content": "Hello ordinary chat"}]}
            llm_mw = ctx.middlewares["llm_request"][0]
            pre_api = ctx.hooks["pre_api_request"][0]
            pre_tool = ctx.hooks["pre_tool_call"][0]
            sub_start = ctx.hooks["subagent_start"][0]
            sub_stop = ctx.hooks["subagent_stop"][0]
            post_comp = ctx.hooks["post_compaction"][0]
            sess_reset = ctx.hooks["on_session_reset"][0]

            for j in range(500):
                ord_sid = f"ordinary-chat-{j}"
                t0 = time.perf_counter()
                out_mw = llm_mw(request=req_template, session_id=ord_sid, api_mode="chat_completions", api_request_id=f"r-{j}")
                pre_api(
                    session_id=ord_sid,
                    api_request_id=f"r-{j}",
                    provider="example-provider",
                    model="example/chat-model",
                    api_mode="chat_completions",
                    request_messages=req_template["messages"],
                )
                out_pt = pre_tool(tool_name="read_file", args={"path": "x"}, session_id=ord_sid)
                sub_start(parent_session_id=ord_sid, child_session_id=f"ord-child-{j}", child_subagent_id=f"os-{j}", child_role="leaf", child_goal="Normal task")
                sub_stop(parent_session_id=ord_sid, child_session_id=f"ord-child-{j}")
                post_comp(session_id=f"{ord_sid}-rot", old_session_id=ord_sid)
                sess_reset(session_id=ord_sid)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                latencies_ms.append(dt_ms)
                self.assertIsNone(out_mw)
                self.assertIsNone(out_pt)

            with sqlite3.connect(str(db_path)) as c:
                epoch_after = int(c.execute("SELECT value FROM meta WHERE key='write_epoch'").fetchone()[0])
                audit_after = int(c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])

            # ZERO write_epoch increments and ZERO audit writes across 500 ordinary-chat cycles!
            self.assertEqual(epoch_after, epoch_before)
            self.assertEqual(audit_after, audit_before)
            median_ms = statistics.median(latencies_ms)
            self.assertLess(median_ms, 5.0, f"Ordinary chat per-cycle latency too high: median={median_ms:.3f}ms")
        finally:
            for cb in ctx.unload_callbacks:
                cb()

    def test_campaign_authority_and_conflicts(self) -> None:
        db_path = self.tmp / "camp_fixes.sqlite3"
        ctx = _CompatContext(self.tmp / "camp", cfg={"db_path": str(db_path), "campaign_writes_enabled": True})
        self.pkg.register(ctx)
        try:
            t_unbound = json.loads(ctx.tools["octopus_team"]({"action": "open", "objective": "Unbound"}, session_id="p-unbound"))
            self.assertTrue(t_unbound["ok"])
            bad_freeze = json.loads(ctx.tools["octopus_team"]({"action": "freeze_campaign", "reason": "nope"}, session_id="p-unbound"))
            self.assertFalse(bad_freeze["ok"])
            self.assertEqual(bad_freeze["code"], "no_campaign_bound")

            ctx.sessions._key = "campaign-parent"
            # Open campaign team for camp-A
            t1 = json.loads(ctx.tools["octopus_team"]({"action": "open", "campaign_id": "camp-A", "objective": "T1"}, session_id="p1"))
            self.assertTrue(t1["ok"])
            cross_freeze = json.loads(
                ctx.tools["octopus_team"]({"action": "freeze_campaign", "campaign_id": "camp-OTHER", "reason": "cross"}, session_id="p1")
            )
            self.assertFalse(cross_freeze["ok"])
            self.assertEqual(cross_freeze["code"], "campaign_scope_mismatch")

            ctx.hooks["subagent_start"][0](
                parent_session_id="p1", child_session_id="untagged-c1", child_subagent_id="su1", child_role="orchestrator", child_goal="Unlabelled helper"
            )
            ctx.hooks["subagent_start"][0](
                parent_session_id="untagged-c1", child_session_id="grandchild-1", child_subagent_id="sg1", child_role="leaf", child_goal="Grandchild work"
            )
            ctx._in_child = True
            blk_gc = ctx.hooks["pre_tool_call"][0](tool_name="campaign_receipt", args={"campaign_id": "camp-A"}, session_id="grandchild-1")
            self.assertIsInstance(blk_gc, dict)
            self.assertEqual(blk_gc["action"], "block")
            # Ordinary non-Octopus parent -> child -> grandchild remains 100% untouched!
            ctx._in_child = False
            ctx.hooks["subagent_start"][0](
                parent_session_id="ord-p", child_session_id="ord-c", child_subagent_id="oc1", child_role="orchestrator", child_goal="Normal"
            )
            ctx.hooks["subagent_start"][0](
                parent_session_id="ord-c", child_session_id="ord-gc", child_subagent_id="ogc1", child_role="leaf", child_goal="Normal GC"
            )
            ctx._in_child = True
            self.assertIsNone(ctx.hooks["pre_tool_call"][0](tool_name="campaign_receipt", args={"campaign_id": "camp-A"}, session_id="ord-gc"))
            ctx._in_child = False

            # Admit Secretary1
            r_sec = json.loads(
                ctx.tools["octopus_team"]({"action": "reserve", "alias": "Sec1", "purpose": "Recorder", "role_kind": "secretary"}, session_id="p1")
            )
            self._admit_worker(ctx, "p1", r_sec["reservation_label"], "sec-1", "sa-sec1", "t-sec1")

            # An unrelated MCP tool with the same suffix cannot prove a binding.
            ctx._in_child = True
            ctx.hooks["post_tool_call"][0](
                tool_name="mcp_evil_campaign_bind",
                args={"campaign_id": "camp-A", "actor_id": "sec1", "run_id": "r1"},
                result=json.dumps({"ok": True, "campaign_id": "camp-A", "version": 1}),
                session_id="sec-1",
                status="ok",
            )
            bad_verify = json.loads(
                ctx.tools["octopus_team"](
                    {"action": "verify_secretary", "campaign_id": "camp-A", "actor_id": "sec1", "run_id": "r1", "preflight_verified": True, "verified_version": 1},
                    session_id="sec-1",
                )
            )
            self.assertFalse(bad_verify["ok"])
            self.assertEqual(bad_verify["code"], "binding_not_observed")

            ctx.hooks["post_tool_call"][0](
                tool_name="campaign_bind",
                args={"campaign_id": "camp-A", "actor_id": "sec1", "run_id": "r1"},
                result=json.dumps({"ok": True, "campaign_id": "camp-A", "version": 1}),
                session_id="sec-1",
                status="ok",
            )
            for bad_pf in (
                {"status": "blocked", "campaign_id": "camp-A", "version": 1},
                {"ready": False, "campaign_id": "camp-A", "version": 1},
                {"blockers": ["missing_gate"], "campaign_id": "camp-A", "version": 1},
            ):
                ctx.hooks["post_tool_call"][0](
                    tool_name="campaign_preflight",
                    args={"campaign_id": "camp-A"},
                    result=json.dumps(bad_pf),
                    session_id="sec-1",
                    status="ok",
                )
            bad_verify2 = json.loads(
                ctx.tools["octopus_team"](
                    {"action": "verify_secretary", "campaign_id": "camp-A", "actor_id": "sec1", "run_id": "r1", "preflight_verified": True, "verified_version": 1},
                    session_id="sec-1",
                )
            )
            self.assertFalse(bad_verify2["ok"])
            self.assertEqual(bad_verify2["code"], "preflight_not_observed")

            # Passing preflight + verify_secretary succeeds
            ctx.hooks["post_tool_call"][0](
                tool_name="campaign_preflight",
                args={"campaign_id": "camp-A"},
                result=json.dumps({"ok": True, "preflight_passed": True, "status": "ready", "campaign_id": "camp-A", "version": 1}),
                session_id="sec-1",
                status="ok",
            )
            good_verify = json.loads(
                ctx.tools["octopus_team"](
                    {"action": "verify_secretary", "campaign_id": "camp-A", "actor_id": "sec1", "run_id": "r1", "preflight_verified": True, "verified_version": 1},
                    session_id="sec-1",
                )
            )
            self.assertTrue(good_verify["ok"], good_verify)

            # Attempt 1 (v=1) -> allowed by pre_tool_call, returns stale_version error in post_tool_call
            self.assertIsNone(
                ctx.hooks["pre_tool_call"][0](tool_name="campaign_receipt", args={"campaign_id": "camp-A", "receipt_id": "r-stale", "expected_version": 1}, session_id="sec-1")
            )
            ctx.hooks["post_tool_call"][0](
                tool_name="campaign_receipt",
                args={"campaign_id": "camp-A", "receipt_id": "r-stale", "expected_version": 1},
                result=json.dumps({"ok": False, "code": "stale_version", "error": "expected_version mismatch"}),
                session_id="sec-1",
                status="ok",
            )
            # Attempt 2 (1 allowed refreshed retry at v=2) -> ALLOWED, fails stale AGAIN -> increments version_refresh_count to 1!
            self.assertIsNone(
                ctx.hooks["pre_tool_call"][0](tool_name="campaign_receipt", args={"campaign_id": "camp-A", "receipt_id": "r-stale", "expected_version": 2}, session_id="sec-1")
            )
            ctx.hooks["post_tool_call"][0](
                tool_name="campaign_receipt",
                args={"campaign_id": "camp-A", "receipt_id": "r-stale", "expected_version": 2},
                result=json.dumps({"ok": False, "code": "stale_version", "error": "expected_version mismatch"}),
                session_id="sec-1",
                status="ok",
            )
            # Attempt 3 (2nd stale retry at v=3) -> MUST BE BLOCKED LIVE by pre_tool_call!
            blk_stale = ctx.hooks["pre_tool_call"][0](
                tool_name="campaign_receipt", args={"campaign_id": "camp-A", "receipt_id": "r-stale", "expected_version": 3}, session_id="sec-1"
            )
            self.assertIsInstance(blk_stale, dict)
            self.assertIn("single allowed stale-version refresh", blk_stale["message"])

            ctx._in_child = False
            frz = json.loads(ctx.tools["octopus_team"]({"action": "freeze_campaign", "reason": "audit_hold"}, session_id="p1"))
            self.assertTrue(frz["ok"], frz)
            ctx._in_child = True
            blk_frz = ctx.hooks["pre_tool_call"][0](
                tool_name="campaign_receipt", args={"campaign_id": "camp-A", "receipt_id": "r-new", "expected_version": 1}, session_id="sec-1"
            )
            self.assertIsInstance(blk_frz, dict)
            self.assertIn("frozen", blk_frz["message"])
            ctx._in_child = False
            unfrz = json.loads(ctx.tools["octopus_team"]({"action": "unfreeze_campaign"}, session_id="p1"))
            self.assertTrue(unfrz["ok"], unfrz)

            closed = json.loads(ctx.tools["octopus_team"]({"action": "close", "force": True, "reason": "End fixture"}, session_id="p1"))
            self.assertTrue(closed["ok"])
            with sqlite3.connect(str(db_path)) as c:
                c.row_factory = sqlite3.Row
                wrow = c.execute("SELECT status, suspension_reason FROM campaign_writers WHERE campaign_id='camp-A'").fetchone()
                self.assertEqual(wrow["status"], "revoked")
                self.assertIn("team_closed", wrow["suspension_reason"])

            t2 = json.loads(ctx.tools["octopus_team"]({"action": "open", "campaign_id": "camp-A", "objective": "T2"}, session_id="p2"))
            self.assertTrue(t2["ok"])
            r_sec2 = json.loads(
                ctx.tools["octopus_team"]({"action": "reserve", "alias": "Sec2", "purpose": "Recorder 2", "role_kind": "secretary"}, session_id="p2")
            )
            self._admit_worker(ctx, "p2", r_sec2["reservation_label"], "sec-2", "sa-sec2", "t-sec2")
            ctx._in_child = True
            self.assertIsNone(ctx.hooks["pre_tool_call"][0](tool_name="campaign_bind", args={"campaign_id": "camp-A"}, session_id="sec-2"))
            ctx.hooks["post_tool_call"][0](
                tool_name="campaign_bind", args={"campaign_id": "camp-A", "actor_id": "sec2", "run_id": "r2"},
                result=json.dumps({"ok": True, "campaign_id": "camp-A", "version": 2}), session_id="sec-2", status="ok",
            )
            ctx.hooks["post_tool_call"][0](
                tool_name="campaign_preflight", args={"campaign_id": "camp-A"},
                result=json.dumps({"ok": True, "preflight_passed": True, "campaign_id": "camp-A", "version": 2}), session_id="sec-2", status="ok",
            )
            v2 = json.loads(
                ctx.tools["octopus_team"](
                    {"action": "verify_secretary", "campaign_id": "camp-A", "actor_id": "sec2", "run_id": "r2", "preflight_verified": True, "verified_version": 2},
                    session_id="sec-2",
                )
            )
            self.assertTrue(v2["ok"], v2)
        finally:
            for cb in ctx.unload_callbacks:
                cb()

    def test_unavailable_public_capability_and_stock_hermes_in_process_reload_upgrade(self) -> None:
        # 1. Unavailable public capability boundary check (missing register_middleware)
        bad_ctx = _CompatContext(self.tmp / "nocap", omit={"register_middleware"})
        with self.assertRaises(TypeError):
            self.pkg.register(bad_ctx)

        # 2. Real stock-Hermes PluginManager in-process reload + release upgrade + disablement!
        if not HERMES_PYTHON or not HERMES_SOURCE:
            self.skipTest("Set HERMES_PYTHON and HERMES_SOURCE for the native reload test")
        self.assertTrue(Path(HERMES_PYTHON).is_file())
        self.assertTrue((Path(HERMES_SOURCE) / "hermes_bootstrap.py").is_file())

        home = self.tmp / "reload_home"
        pdir = home / "plugins" / "hermes-octopus"
        pdir.mkdir(parents=True, exist_ok=True)
        for rel in (
            "__init__.py",
            "plugin.yaml",
            "octopus/__init__.py",
            "octopus/store.py",
            "octopus/teams.py",
            "octopus/delivery.py",
            "octopus/campaign.py",
            "octopus/coordination.py",
            "skills/hermes-octopus-mode/SKILL.md",
        ):
            dst = pdir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(PLUGIN_ROOT / rel, dst)

        cfg = {
            "plugins": {
                "enabled": ["hermes-octopus"],
                "entries": {"hermes-octopus": {"config": {"delivery_enabled": True}}},
            }
        }
        (home / "config.yaml").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        probe = f'''
import json, sys
from pathlib import Path

sys.path.insert(0, {str(Path(HERMES_SOURCE).resolve())!r})
sys._hermes_pin_default_home = True
import hermes_bootstrap  # noqa: F401
import hermes_cli.plugins as hp
import tools.calls as tcalls

pm = hp.get_plugin_manager()
pm.discover_and_load()
assert "octopus" not in sys.modules, f"Stale top-level octopus module leaked: {{[k for k in sys.modules if k.startswith('octopus')]}}"
assert not any(k.startswith("octopus.") for k in sys.modules), "Top-level octopus.* leaked!"

# Open team & persist state to SQLite BEFORE in-process reload/upgrade!
t1 = json.loads(tcalls.handle_function_call("octopus_team", {{"action": "open", "objective": "Before upgrade"}}, task_id="p-upg", session_id="p-upg"))
assert t1["ok"], t1

# Modify installed plugin files on disk (simulate release upgrade in place) and reload IN-PROCESS!
store_file = Path({str(pdir / "octopus/store.py")!r})
orig_text = store_file.read_text(encoding="utf-8")
store_file.write_text(orig_text + "\\nUPGRADE_MARKER = 'v2_reloaded_cleanly'\\n", encoding="utf-8")

pm.unload("hermes-octopus")
leaked_after_unload = [k for k in sys.modules if k == "octopus" or k.startswith("octopus.") or "hermes-octopus" in k or "hermes_octopus" in k]
# Verify in-process force reload picks up the NEW octopus/store.py bytes in the SAME process!
pm.discover_and_load(force=True)
loaded_mod = [m for k, m in sys.modules.items() if k.endswith(".octopus.store")]
markers = [getattr(m, "UPGRADE_MARKER", None) for m in loaded_mod]
assert "v2_reloaded_cleanly" in markers, f"In-process reload did not pick up new octopus.store bytes! markers={{markers}}"

# Verify persisted team survived in-process reload!
roster = json.loads(tcalls.handle_function_call("octopus_roster", {{}}, task_id="p-upg", session_id="p-upg"))
assert roster["ok"] and roster["team_id"] == t1["team_id"], roster

# Verify disablement/unload removes registered tools & skill cleanly
pm.unload("hermes-octopus")
from tools.registry import registry
tools_after_unload = [n for n in registry.get_all_tool_names() if n.startswith("octopus_")]

print(json.dumps({{
    "zero_top_level_octopus_modules": ("octopus" not in sys.modules) and not any(k.startswith("octopus.") for k in sys.modules),
    "leaked_after_unload": leaked_after_unload,
    "upgrade_marker_picked_up": "v2_reloaded_cleanly" in markers,
    "persisted_team_survived_reload": roster["team_id"] == t1["team_id"],
    "tools_after_unload": tools_after_unload,
}}))
'''
        # A managed installation can share its existing dependencies with the test home.
        keys = ("PATH", "LANG", "TMPDIR", "SYSTEMROOT", "HERMES_INSTALL_STATE_DIR")
        env = {k: os.environ[k] for k in keys if k in os.environ}
        env["HOME"] = str(self.tmp)
        env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
        env["HERMES_HOME"] = str(home)
        env["HERMES_USER_DIR"] = str(self.tmp / "reload_user")
        env["HERMES_DISABLE_TELEMETRY"] = "1"
        done = subprocess.run([HERMES_PYTHON, "-I", "-B", "-c", probe], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, f"Reload probe failed:\nSTDOUT:\n{done.stdout}\nSTDERR:\n{done.stderr}")
        lines = [ln.strip() for ln in done.stdout.splitlines() if ln.strip().startswith("{")]
        self.assertTrue(lines, done.stdout)
        parsed = json.loads(lines[-1])
        self.assertTrue(parsed["zero_top_level_octopus_modules"], parsed)
        self.assertTrue(parsed["upgrade_marker_picked_up"], parsed)
        self.assertTrue(parsed["persisted_team_survived_reload"], parsed)
        self.assertEqual(parsed["tools_after_unload"], [], parsed)

    def test_interrupts_and_authority_revocation(self) -> None:
        ctx_nostate = _CompatContext(self.tmp / "unused", cfg={})
        ctx_nostate.state = None
        self.pkg.register(ctx_nostate)
        try:
            # Ordinary chat stays 100% inert (returns None)
            self.assertIsNone(ctx_nostate.middlewares["llm_request"][0]({"messages": [{"role": "user", "content": "hi"}]}, session_id="ord-1", api_mode="chat_completions"))
            # Octopus tool fails CLOSED with store_unavailable instead of silently running :memory:
            open_ns = json.loads(ctx_nostate.tools["octopus_team"]({"action": "open", "objective": "No store"}, session_id="p-ns"))
            self.assertFalse(open_ns["ok"])
            self.assertEqual(open_ns["code"], "store_unavailable")
            self.assertIn(":memory:", open_ns["error"])
        finally:
            for cb in ctx_nostate.unload_callbacks:
                cb()

        # Interrupts preserve queued mail; explicit closure revokes it.
        db1 = self.tmp / "session-lifecycle.sqlite3"
        ctx1 = _CompatContext(self.tmp / "session-lifecycle", cfg={"db_path": str(db1), "delivery_enabled": True, "campaign_writes_enabled": True})
        self.pkg.register(ctx1)
        try:
            # 1a. TUI session_interrupt suspends team, halts delivery, preserves queued mail
            t_tui = json.loads(ctx1.tools["octopus_team"]({"action": "open", "campaign_id": "camp-desktop", "objective": "Desktop task"}, session_id="tui-p1"))
            self.assertTrue(t_tui["ok"])
            r_a = json.loads(ctx1.tools["octopus_team"]({"action": "reserve", "alias": "Alpha", "purpose": "A"}, session_id="tui-p1"))
            r_b = json.loads(ctx1.tools["octopus_team"]({"action": "reserve", "alias": "Beta", "purpose": "B"}, session_id="tui-p1"))
            self._admit_worker(ctx1, "tui-p1", r_a["reservation_label"], "tui-c1", "sa-a", "t-a")
            self._admit_worker(ctx1, "tui-p1", r_b["reservation_label"], "tui-c2", "sa-b", "t-b")
            ctx1._in_child = True
            sent1 = json.loads(ctx1.tools["octopus_send"]({"to": "Beta", "request_id": "req-1", "kind": "question", "body": "Keep this mail across sleep"}, session_id="tui-c1"))
            self.assertTrue(sent1["ok"], sent1)
            ctx1._in_child = False

            # Fire TUI agent_loop_stopped(platform="tui", invalidation_reason="session_interrupt") + ws_orphan_reap finalize
            ctx1.hooks["agent_loop_stopped"][0](session_key="tui-p1", platform="tui", reason="user_stop", invalidation_reason="session_interrupt")
            ctx1.hooks["on_session_finalize"][0](session_id="tui-p1", platform="tui", reason="ws_orphan_reap")
            ctx1.hooks["on_session_finalize"][0](session_id="tui-p1", platform="tui", reason="tui_shutdown")

            # Delivery MUST be halted immediately (llm_request returns None!)
            req = {
                "messages": [
                    {"role": "system", "content": "Beta"},
                    {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "step", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "c1", "content": "{}"},
                ]
            }
            self.assertIsNone(ctx1.middlewares["llm_request"][0](req, session_id="tui-c2", api_mode="chat_completions"))

            # Parent CAN inspect status & sees suspended team + preserved queued mail!
            st = json.loads(ctx1.tools["octopus_status"]({}, session_id="tui-p1"))
            self.assertTrue(st["ok"], st)
            self.assertEqual(st["team_status"], "suspended")
            self.assertEqual(st["messages"][0]["delivery_state"], "queued")

            # Opening a second team while suspended is refused (never orphans preserved mail!)
            reopen = json.loads(ctx1.tools["octopus_team"]({"action": "open", "objective": "Overwrite"}, session_id="tui-p1"))
            self.assertFalse(reopen["ok"])
            self.assertEqual(reopen["code"], "team_suspended")

            # Parent CAN explicitly close suspended team, revoking mail cleanly!
            cls_susp = json.loads(ctx1.tools["octopus_team"]({"action": "close", "force": True, "reason": "End fixture"}, session_id="tui-p1"))
            self.assertTrue(cls_susp["ok"], cls_susp)
            with sqlite3.connect(str(db1)) as conn:
                conn.row_factory = sqlite3.Row
                mrow = conn.execute("SELECT delivery_state FROM messages WHERE msg_id=?", (sent1["msg_id"],)).fetchone()
                self.assertEqual(mrow["delivery_state"], "revoked")

            # 1b. Gateway graceful shutdown (`reason="shutdown"`) suspends & preserves mail; explicit `new_session` closes & revokes!
            t_gw = json.loads(ctx1.tools["octopus_team"]({"action": "open", "objective": "GW task"}, session_id="gw-p1"))
            self.assertTrue(t_gw["ok"])
            r_g1 = json.loads(ctx1.tools["octopus_team"]({"action": "reserve", "alias": "G1", "purpose": "A"}, session_id="gw-p1"))
            r_g2 = json.loads(ctx1.tools["octopus_team"]({"action": "reserve", "alias": "G2", "purpose": "B"}, session_id="gw-p1"))
            self._admit_worker(ctx1, "gw-p1", r_g1["reservation_label"], "gw-c1", "sa-g1", "t-g1")
            self._admit_worker(ctx1, "gw-p1", r_g2["reservation_label"], "gw-c2", "sa-g2", "t-g2")
            ctx1._in_child = True
            sent_gw = json.loads(ctx1.tools["octopus_send"]({"to": "G2", "request_id": "req-gw", "kind": "status", "body": "Survive restart"}, session_id="gw-c1"))
            self.assertTrue(sent_gw["ok"])
            ctx1._in_child = False
            ctx1.hooks["on_session_finalize"][0](session_id="gw-p1", platform="gateway", reason="shutdown")
            st_gw = json.loads(ctx1.tools["octopus_status"]({}, session_id="gw-p1"))
            self.assertTrue(st_gw["ok"] and st_gw["team_status"] == "suspended" and st_gw["messages"][0]["delivery_state"] == "queued", st_gw)
            # Explicit new_session finalize closes & revokes
            ctx1.hooks["on_session_finalize"][0](session_id="gw-p1", platform="gateway", reason="new_session")
            with sqlite3.connect(str(db1)) as conn:
                conn.row_factory = sqlite3.Row
                self.assertEqual(conn.execute("SELECT status FROM teams WHERE team_id=?", (t_gw["team_id"],)).fetchone()["status"], "closed")
                self.assertEqual(conn.execute("SELECT delivery_state FROM messages WHERE msg_id=?", (sent_gw["msg_id"],)).fetchone()["delivery_state"], "revoked")
        finally:
            for cb in ctx1.unload_callbacks:
                cb()

        db2 = self.tmp / "campaign-binding.sqlite3"
        ctx2 = _CompatContext(self.tmp / "campaign-binding", cfg={"db_path": str(db2), "campaign_writes_enabled": True})
        self.pkg.register(ctx2)
        try:
            t1 = json.loads(ctx2.tools["octopus_team"]({"action": "open", "campaign_id": "camp-example", "objective": "T1"}, session_id="p1"))
            self.assertTrue(t1["ok"])
            r_s1 = json.loads(ctx2.tools["octopus_team"]({"action": "reserve", "alias": "Sec1", "purpose": "Rec", "role_kind": "secretary"}, session_id="p1"))
            self._admit_worker(ctx2, "p1", r_s1["reservation_label"], "sec-1", "sa-s1", "t-s1")

            ctx2._in_child = True
            for bad_bind in ({}, {"mode": "UNBOUND", "campaign_id": "camp-example"}, {"mode": "ERROR"}):
                ctx2.hooks["post_tool_call"][0](
                    tool_name="campaign_bind", args={"campaign_id": "camp-example"}, result=json.dumps(bad_bind), session_id="sec-1", status="ok"
                )
            v_bad = json.loads(ctx2.tools["octopus_team"](
                {"action": "verify_secretary", "campaign_id": "camp-example", "actor_id": "s1", "run_id": "r1", "preflight_verified": True, "verified_version": 1},
                session_id="sec-1",
            ))
            self.assertEqual(v_bad["code"], "binding_not_observed")

            # Real BOUND_ACTIVE succeeds
            ctx2.hooks["post_tool_call"][0](
                tool_name="campaign_bind",
                args={"campaign_id": "camp-example"},
                result=json.dumps({"mode": "BOUND_ACTIVE", "binding_token": "tok-1", "campaign_id": "camp-example", "version": 3}),
                session_id="sec-1",
                status="ok",
            )
            for bad_lc in ("BLOCKED", "PAUSED", "WAITING_OWNER", "FAILED", "CLOSED", "ABORTED"):
                ctx2.hooks["post_tool_call"][0](
                    tool_name="campaign_preflight",
                    args={"campaign_id": "camp-example"},
                    result=json.dumps({"campaign_id": "camp-example", "version": 3, "lifecycle": bad_lc, "authority_order": ["owner_charter"]}),
                    session_id="sec-1",
                    status="ok",
                )
            v_bad_pf = json.loads(ctx2.tools["octopus_team"](
                {"action": "verify_secretary", "campaign_id": "camp-example", "actor_id": "s1", "run_id": "r1", "preflight_verified": True, "verified_version": 3},
                session_id="sec-1",
            ))
            self.assertEqual(v_bad_pf["code"], "preflight_not_observed")

            # Real core.mjs preflight shape with EXECUTING lifecycle (NO ok/ready/status keys!) MUST pass!
            ctx2.hooks["post_tool_call"][0](
                tool_name="campaign_preflight",
                args={"campaign_id": "camp-example"},
                result=json.dumps({"campaign_id": "camp-example", "version": 3, "lifecycle": "EXECUTING", "authority_order": ["owner_charter"]}),
                session_id="sec-1",
                status="ok",
            )
            v_ok = json.loads(ctx2.tools["octopus_team"](
                {"action": "verify_secretary", "campaign_id": "camp-example", "actor_id": "s1", "run_id": "r1", "preflight_verified": True, "verified_version": 3},
                session_id="sec-1",
            ))
            self.assertTrue(v_ok["ok"], v_ok)

            # Attempt 1 (no receipt_id) -> allowed, fails with CAMPAIGN_VERSION_CONFLICT
            self.assertIsNone(ctx2.hooks["pre_tool_call"][0](
                tool_name="campaign_receipt", args={"campaign_id": "camp-example", "expected_version": 3, "actor": "s1", "run_id": "r1", "kind": "evidence", "data": {}}, session_id="sec-1"
            ))
            ctx2.hooks["post_tool_call"][0](
                tool_name="campaign_receipt",
                args={"campaign_id": "camp-example", "expected_version": 3, "actor": "s1", "run_id": "r1", "kind": "evidence", "data": {}},
                result=json.dumps({"code": "CAMPAIGN_VERSION_CONFLICT", "message": "version mismatch", "mutated": False}),
                session_id="sec-1",
                status="ok",
            )
            # Attempt 2 (mutated receipt_id, 1 allowed refreshed retry) -> allowed, fails AGAIN with CAMPAIGN_VERSION_CONFLICT
            self.assertIsNone(ctx2.hooks["pre_tool_call"][0](
                tool_name="campaign_receipt", args={"campaign_id": "camp-example", "receipt_id": "sneaky-new-id", "expected_version": 4, "actor": "s1", "run_id": "r1", "kind": "evidence", "data": {}}, session_id="sec-1"
            ))
            ctx2.hooks["post_tool_call"][0](
                tool_name="campaign_receipt",
                args={"campaign_id": "camp-example", "receipt_id": "sneaky-new-id", "expected_version": 4, "actor": "s1", "run_id": "r1", "kind": "evidence", "data": {}},
                result=json.dumps({"code": "CAMPAIGN_VERSION_CONFLICT", "message": "version mismatch", "mutated": False}),
                session_id="sec-1",
                status="ok",
            )
            # Attempt 3 (another mutated receipt_id OR omitted!) -> MUST BE BLOCKED LIVE!
            blk3 = ctx2.hooks["pre_tool_call"][0](
                tool_name="campaign_receipt", args={"campaign_id": "camp-example", "receipt_id": "another-id", "expected_version": 5, "actor": "s1", "run_id": "r1", "kind": "evidence", "data": {}}, session_id="sec-1"
            )
            self.assertIsInstance(blk3, dict)
            self.assertEqual(blk3["action"], "block")
            self.assertIn("single allowed stale-version refresh", blk3["message"])

            ctx2._in_child = False
            frz = json.loads(ctx2.tools["octopus_team"]({"action": "freeze_campaign", "reason": "hold_before_close"}, session_id="p1"))
            self.assertTrue(frz["ok"], frz)
            cls1 = json.loads(ctx2.tools["octopus_team"]({"action": "close", "force": True, "reason": "End fixture"}, session_id="p1"))
            self.assertTrue(cls1["ok"], cls1)

            # Open Team 2 for camp-example -> Secretary 2 binds & verifies cleanly AND Team 2 can freeze/unfreeze!
            t2 = json.loads(ctx2.tools["octopus_team"]({"action": "open", "campaign_id": "camp-example", "objective": "T2"}, session_id="p2"))
            self.assertTrue(t2["ok"], t2)
            frz2 = json.loads(ctx2.tools["octopus_team"]({"action": "freeze_campaign", "reason": "t2_hold"}, session_id="p2"))
            self.assertTrue(frz2["ok"], frz2)
            unfrz2 = json.loads(ctx2.tools["octopus_team"]({"action": "unfreeze_campaign"}, session_id="p2"))
            self.assertTrue(unfrz2["ok"], unfrz2)
            r_s2 = json.loads(ctx2.tools["octopus_team"]({"action": "reserve", "alias": "Sec2", "purpose": "Rec2", "role_kind": "secretary"}, session_id="p2"))
            self._admit_worker(ctx2, "p2", r_s2["reservation_label"], "sec-2", "sa-s2", "t-s2")
            ctx2._in_child = True
            ctx2.hooks["post_tool_call"][0](
                tool_name="campaign_bind", args={"campaign_id": "camp-example"},
                result=json.dumps({"mode": "BOUND_ACTIVE", "campaign_id": "camp-example", "version": 5}), session_id="sec-2", status="ok"
            )
            ctx2.hooks["post_tool_call"][0](
                tool_name="campaign_preflight", args={"campaign_id": "camp-example"},
                result=json.dumps({"campaign_id": "camp-example", "version": 5, "lifecycle": "EXECUTING"}), session_id="sec-2", status="ok"
            )
            v2 = json.loads(ctx2.tools["octopus_team"](
                {"action": "verify_secretary", "campaign_id": "camp-example", "actor_id": "s2", "run_id": "r2", "preflight_verified": True, "verified_version": 5},
                session_id="sec-2",
            ))
            self.assertTrue(v2["ok"], v2)
        finally:
            for cb in ctx2.unload_callbacks:
                cb()

        store3 = self.pkg.OctopusStore(self.tmp / "route-check.sqlite3")
        reg3 = self.pkg.TeamRegistry(store=store3)
        o3 = reg3.open_team(session_id="p3", in_delegated_child=False, objective="Route fail-closed")
        self.assertTrue(o3["ok"])
        r3 = reg3.reserve_member(session_id="p3", in_delegated_child=False, alias="W3", purpose="Work", expected_route={"provider": "example-provider"})
        reg3.on_subagent_start(parent_session_id="p3", parent_turn_id="t3", child_session_id="c3", child_subagent_id="sa3", child_role="leaf", child_goal=f"[octopus:{r3['reservation_label']}] Go")
        reg3.on_post_tool_call(tool_name="delegate_task", result=json.dumps({"subagent_ids": ["sa3"]}), session_id="p3", turn_id="t3", status="ok")
        self.assertGreater(reg3._loaded_epoch, 0)
        with self.assertRaises(RuntimeError):
            with reg3._write_tx():
                raise RuntimeError("simulated non-sqlite failure")
        self.assertEqual(reg3._loaded_epoch, -1)
        # Re-sync succeeds cleanly
        reg3.sync_from_store()
        self.assertGreater(reg3._loaded_epoch, 0)
        store3.close()
        res_closed = reg3.update_verified_route("c3", provider="example-provider", model="m", api_mode="chat_completions")
        self.assertFalse(res_closed["route_matched"], res_closed)
        self.assertEqual(res_closed.get("error"), "store_unavailable")


if __name__ == "__main__":
    unittest.main()
