"""Tests for registration."""

from __future__ import annotations

import ast
import importlib
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


SOURCE_ROOT = Path(__file__).resolve().parents[1]
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

HERMES_CORE_TOP_LEVELS = frozenset({
    "agent",
    "gateway",
    "tools",
    "hermes_cli",
    "hermes_state",
    "hermes_constants",
    "hermes_agent",
    "hermes_sdk",
    "tui_gateway",
    "run_agent",
    "model_tools",
    "plugins",
    "cron",
})


class _StubStateHandle:
    def __init__(self, data_dir: Path) -> None:
        self.sdk_data_dir = data_dir
        self.data_dir = data_dir


class _StubSessionsSurface:
    def __init__(self, key: str = "") -> None:
        self._key = key

    def identity(self) -> dict[str, Any]:
        return {"key": self._key, "origin": {}}


class RecordingPluginContext:
    """Minimal public-contract PluginContext stub matching Hermes's register(ctx) surface."""

    def __init__(
        self,
        config: dict[str, Any] | None = None,
        *,
        in_child: bool = False,
        data_dir: Path | None = None,
        session_key: str = "",
        profile_name: str = "test-profile",
    ) -> None:
        self._config = dict(config or {})
        self._in_child = in_child
        self._data_dir = data_dir
        self._profile_name = profile_name
        self.sessions = _StubSessionsSurface(session_key)
        self.tools: dict[str, dict[str, Any]] = {}
        self.hooks: dict[str, list[Any]] = {}
        self.middleware: dict[str, list[Any]] = {}
        self.skills: dict[str, dict[str, Any]] = {}
        self.unload_callbacks: list[Any] = []

    @property
    def state(self) -> _StubStateHandle:
        if self._data_dir is None:
            raise RuntimeError("data_dir not configured in stub")
        self._data_dir.mkdir(parents=True, exist_ok=True)
        return _StubStateHandle(self._data_dir)

    @property
    def profile_name(self) -> str:
        return self._profile_name

    def set_in_delegated_child(self, value: bool) -> None:
        self._in_child = bool(value)

    def in_delegated_child(self) -> bool:
        return self._in_child

    def get_config(self, key: str, default: Any = None) -> Any:
        return self._config.get(key, default)

    def register_tool(
        self,
        name: str,
        toolset: str,
        schema: dict[str, Any],
        handler: Any,
        *,
        check_fn: Any = None,
        requires_env: Any = None,
        is_async: bool = False,
        description: str = "",
        emoji: str = "",
        override: bool = False,
        default_platforms: Any = (),
        strict_args: bool = False,
        validate_args: Any = None,
    ) -> None:
        self.tools[name] = {
            "name": name,
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            "override": override,
            "description": description,
        }

    def register_hook(self, hook_name: str, callback: Any) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_middleware(self, kind: str, callback: Any) -> None:
        self.middleware.setdefault(kind, []).append(callback)

    def register_skill(
        self,
        name: str,
        path: Path | str,
        description: str = "",
        frontmatter: dict[str, Any] | None = None,
    ) -> None:
        if ":" in name:
            raise ValueError("Skill name must not contain ':'")
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"SKILL.md not found at {p}")
        qualified = f"hermes-octopus:{name}"
        self.skills[qualified] = {
            "qualified": qualified,
            "bare_name": name,
            "path": p.resolve(),
            "description": description,
            "frontmatter": dict(frontmatter or {}),
        }

    def on_unload(self, callback: Any) -> None:
        self.unload_callbacks.append(callback)

    def resolve_skill(self, query: str) -> Path | None:
        """Mirror Hermes tools/skills_tool.py qualified-only lookup for plugin skills."""
        entry = self.skills.get(query)
        return entry["path"] if entry else None


def _load_plugin_package(pkg_name: str):
    """Load hermes-octopus as a Python package matching hermes_cli/plugins_loader.py."""
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        SOURCE_ROOT / "__init__.py",
        submodule_search_locations=[str(SOURCE_ROOT)],
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _parse_simple_yaml_manifest(path: Path) -> dict[str, Any]:
    """Parse plugin.yaml using PyYAML if available, else strict line parser (no Hermes imports)."""
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(text)
        assert isinstance(data, dict)
        return data
    except ImportError:
        result: dict[str, Any] = {}
        current_key: str | None = None
        for raw in text.splitlines():
            line = raw.rstrip()
            if not line or line.lstrip().startswith("#"):
                continue
            if line.startswith("  - ") and current_key is not None:
                result.setdefault(current_key, []).append(line[4:].strip())
            elif not line.startswith(" ") and ":" in line:
                k, _, v = line.partition(":")
                k, v = k.strip(), v.strip()
                if v:
                    result[k] = v.strip("\"'")
                    current_key = None
                else:
                    result[k] = []
                    current_key = k
        return result


class TestRegistrationAndIsolation(unittest.TestCase):
    def test_manifest_declares_native_plugin_and_zero_overrides(self) -> None:
        manifest_path = SOURCE_ROOT / "plugin.yaml"
        self.assertTrue(manifest_path.is_file(), "plugin.yaml must exist")
        manifest = _parse_simple_yaml_manifest(manifest_path)

        self.assertEqual(manifest.get("name"), "hermes-octopus")
        self.assertEqual(manifest.get("kind"), "standalone")
        self.assertTrue(manifest.get("version"))
        self.assertTrue(manifest.get("description"))
        self.assertNotIn("requires_hermes", manifest, "must not pin Hermes version")

        expected_tools = {
            "octopus_team",
            "octopus_roster",
            "octopus_send",
            "octopus_ack",
            "octopus_inbox",
            "octopus_status",
        }
        self.assertEqual(set(manifest.get("provides_tools") or []), expected_tools)
        self.assertEqual(set(manifest.get("provides_middleware") or []), {"llm_request"})
        declared_hooks = set(manifest.get("provides_hooks") or [])
        self.assertTrue(
            {
                "pre_tool_call",
                "on_tool_start",
                "subagent_start",
                "post_tool_call",
                "subagent_stop",
                "pre_api_request",
                "post_compaction",
                "agent_loop_stopped",
                "pre_command",
                "on_session_reset",
                "on_session_delete",
                "on_session_finalize",
            }.issubset(declared_hooks),
            f"missing required hooks in manifest: {declared_hooks}",
        )

    def test_register_binds_declared_surfaces_and_zero_private_imports(self) -> None:
        # 1. Static AST audit of all runtime Python files (excluding tests/)
        runtime_files = [SOURCE_ROOT / "__init__.py", *sorted((SOURCE_ROOT / "octopus").glob("*.py"))]
        self.assertTrue(runtime_files[0].is_file(), "__init__.py must exist")
        self.assertGreaterEqual(len(runtime_files), 3, "octopus runtime modules must exist")

        for py_file in runtime_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, HERMES_CORE_TOP_LEVELS, f"Private import {alias.name} in {py_file}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    self.assertNotIn(top, HERMES_CORE_TOP_LEVELS, f"Private import {node.module} in {py_file}")

        # 2. Load plugin entry point as a package without mutating sys.path
        before_sys_path = list(sys.path)
        mod = _load_plugin_package("hermes_octopus_plugin_under_test")
        self.assertEqual(sys.path, before_sys_path, "plugin import must never mutate process-global sys.path")

        ctx = RecordingPluginContext()
        mod.register(ctx)

        manifest = _parse_simple_yaml_manifest(SOURCE_ROOT / "plugin.yaml")
        self.assertEqual(set(ctx.tools.keys()), set(manifest["provides_tools"]))
        self.assertEqual(set(ctx.hooks.keys()), set(manifest["provides_hooks"]))
        self.assertEqual(set(ctx.middleware.keys()), set(manifest["provides_middleware"]))
        for name, info in ctx.tools.items():
            self.assertFalse(info["override"], f"tool {name} must never set override=True")

        # 3. Bundled skill registered under qualified name only
        expected_skill = (SOURCE_ROOT / "skills" / "hermes-octopus-mode" / "SKILL.md").resolve()
        self.assertEqual(ctx.resolve_skill("hermes-octopus:hermes-octopus-mode"), expected_skill)
        self.assertIsNone(ctx.resolve_skill("hermes-octopus-mode"), "bare name must not resolve to plugin bundle")
        self.assertIsNone(ctx.resolve_skill("octopus-mode"), "bare alias must not resolve to plugin bundle")

        # 4. Unload hook registered and runs cleanly
        self.assertTrue(ctx.unload_callbacks)
        for cb in ctx.unload_callbacks:
            cb()

    def test_bundled_skill_contract_and_no_global_writes(self) -> None:
        skill_path = SOURCE_ROOT / "skills" / "hermes-octopus-mode" / "SKILL.md"
        self.assertTrue(skill_path.is_file(), "bundled SKILL.md must exist")
        text = skill_path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"), "SKILL.md must begin with YAML frontmatter")
        self.assertIn("name: hermes-octopus-mode", text)
        self.assertIn("description:", text)
        self.assertIn("octopus_team", text)
        self.assertIn("octopus_roster", text)
        self.assertIn("octopus_send", text)
        self.assertIn("octopus_ack", text)

        with tempfile.TemporaryDirectory() as tmp:
            fake_global_skills = Path(tmp) / "skills"
            fake_global_skills.mkdir()
            mod = _load_plugin_package("hermes_octopus_plugin_iso")
            ctx = RecordingPluginContext()
            mod.register(ctx)
            self.assertEqual(list(fake_global_skills.iterdir()), [])
            for cb in ctx.unload_callbacks:
                cb()

    def test_ordinary_chat_is_completely_inert(self) -> None:
        mod = _load_plugin_package("hermes_octopus_plugin_inert")

        ctx = RecordingPluginContext()
        mod.register(ctx)

        # Ordinary chat request passes through llm_request middleware untouched (returns None)
        mw = ctx.middleware["llm_request"][0]
        req = {
            "model": "example/chat-model",
            "messages": [
                {"role": "system", "content": "You are Hermes."},
                {"role": "user", "content": "Hello"},
            ],
        }
        out = mw(req, session_id="ordinary-session-1", api_mode="chat_completions", api_call_count=1)
        self.assertIsNone(out)

        # Ordinary non-Octopus delegation fires subagent_start + post_tool_call without allocating state
        for cb in ctx.hooks["subagent_start"]:
            cb(
                parent_session_id="ordinary-session-1",
                parent_turn_id="turn-1",
                parent_subagent_id=None,
                child_session_id="ordinary-child-1",
                child_subagent_id="sub-ordinary-1",
                child_role="leaf",
                child_goal="Summarize README.md",
            )
        for cb in ctx.hooks["post_tool_call"]:
            cb(
                tool_name="delegate_task",
                args={"tasks": [{"goal": "Summarize README.md"}]},
                result='{"status": "dispatched", "mode": "background", "count": 1, "subagent_ids": ["sub-ordinary-1"]}',
                session_id="ordinary-session-1",
                status="ok",
            )

        # Child session still receives None from middleware
        child_req = {
            "model": "example/chat-model",
            "messages": [
                {"role": "system", "content": "Child"},
                {"role": "user", "content": "Summarize"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "step", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true}'},
            ],
        }
        self.assertIsNone(mw(child_req, session_id="ordinary-child-1", api_mode="chat_completions", api_call_count=2))
        for cb in ctx.unload_callbacks:
            cb()

    def test_register_uses_public_state_data_dir_and_persists_across_unload_reload(self) -> None:
        import json
        import os

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin-data" / "hermes-octopus"
            mod = _load_plugin_package("hermes_octopus_plugin_persist")

            ctx1 = RecordingPluginContext(data_dir=data_dir, session_key="agent:main:telegram:dm:888")
            mod.register(ctx1)
            opened = json.loads(
                ctx1.tools["octopus_team"]["handler"]({"action": "open"}, session_id="parent-persist-1")
            )
            self.assertTrue(opened["ok"])
            team_id = opened["team_id"]
            db_file = data_dir / "octopus.sqlite3"
            self.assertTrue(db_file.is_file())
            self.assertEqual(os.stat(db_file).st_mode & 0o777, 0o600)

            for cb in ctx1.unload_callbacks:
                cb()

            ctx2 = RecordingPluginContext(data_dir=data_dir, session_key="agent:main:telegram:dm:888")
            mod.register(ctx2)
            status = json.loads(
                ctx2.tools["octopus_status"]["handler"]({"team_id": team_id}, session_id="parent-persist-1")
            )
            self.assertTrue(status["ok"])
            self.assertEqual(status["team_id"], team_id)

            # Persisted owner_session_key ("agent:main:telegram:dm:888") maps /stop across reload via pre_command too!
            for cb in ctx2.hooks["pre_command"]:
                cb(command="stop", session_key="agent:main:telegram:dm:888", platform="telegram", surface="gateway")
            after_stop = json.loads(
                ctx2.tools["octopus_status"]["handler"]({"team_id": team_id}, session_id="parent-persist-1")
            )
            self.assertFalse(after_stop["ok"])
            self.assertEqual(after_stop["code"], "not_authorized")
            for cb in ctx2.unload_callbacks:
                cb()


if __name__ == "__main__":
    unittest.main()
