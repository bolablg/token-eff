"""Tests for global and project scaffolding, non-destructive prepending, and multi-tool install."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from tokeneff.config import load_config
from tokeneff.coord import Coordinator
from tokeneff.scaffold import ALL_CLIENTS, _hook_cmd, _merge_hooks_json, init_project, setup_global, sync_docs


class ScaffoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_home = os.environ.get("TOKENEFF_HOME")
        os.environ["TOKENEFF_HOME"] = str(self.root / "global_home")

    def tearDown(self) -> None:
        if self.old_home is None:
            os.environ.pop("TOKENEFF_HOME", None)
        else:
            os.environ["TOKENEFF_HOME"] = self.old_home
        self.tmp.cleanup()

    def test_setup_global_installs_all_clients_and_is_idempotent(self) -> None:
        fake_home = self.root / "fake_user_home"
        # Pre-populate existing user instructions and hooks to verify preservation
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".claude" / "CLAUDE.md").write_text("# My Existing Global Claude Rules\n", encoding="utf-8")
        (fake_home / ".claude" / "settings.json").write_text(
            json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user"}]}]}}),
            encoding="utf-8",
        )
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "config.toml").write_text('model = "gpt-5.5"\n', encoding="utf-8")

        setup_global(
            providers=["gemini", "codex", "claude"],
            install_clients=list(ALL_CLIENTS),
            home_dir=fake_home,
        )
        # Run a second time to verify idempotency
        setup_global(
            providers=["gemini", "codex", "claude"],
            install_clients=list(ALL_CLIENTS),
            home_dir=fake_home,
        )

        self.assertTrue((self.root / "global_home" / "tokeneff.md").is_file())
        # Antigravity
        self.assertTrue((fake_home / ".gemini" / "config" / "plugins" / "tokeneff" / "hooks.json").is_file())
        # Claude global
        claude_md = (fake_home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertTrue(claude_md.startswith("<!-- tokeneff:start -->"))
        self.assertIn("# My Existing Global Claude Rules", claude_md)
        self.assertEqual(claude_md.count("<!-- tokeneff:start -->"), 1)

        claude_settings = json.loads((fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
        # User's Bash hook preserved + exactly 1 tokeneff PreToolUse hook
        self.assertEqual(len(claude_settings["hooks"]["PreToolUse"]), 2)
        claude_json = json.loads((fake_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(claude_json["mcpServers"]["tokeneff"]["env"]["TOKENEFF_PROVIDER"], "claude")

        # Codex global
        self.assertTrue((fake_home / ".codex" / "AGENTS.md").is_file())
        codex_toml = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn('model = "gpt-5.5"', codex_toml)
        self.assertEqual(codex_toml.count("[mcp_servers.tokeneff]"), 1)

        # Gemini CLI global
        self.assertTrue((fake_home / ".gemini" / "GEMINI.md").is_file())
        gemini_settings = json.loads((fake_home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
        self.assertTrue(gemini_settings["hooksConfig"]["enabled"])
        self.assertIn("BeforeTool", gemini_settings["hooks"])
        self.assertEqual(gemini_settings["mcpServers"]["tokeneff"]["env"]["TOKENEFF_PROVIDER"], "gemini")

        # Cursor global
        cursor_mcp = json.loads((fake_home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(cursor_mcp["mcpServers"]["tokeneff"]["env"]["TOKENEFF_PROVIDER"], "codex")
        for client, event in (("codex", "PreToolUse"), ("cursor", "preToolUse")):
            hooks = json.loads((fake_home / f".{client}" / "hooks.json").read_text())
            self.assertEqual(len(hooks["hooks"][event]), 1)
            if client == "cursor":
                self.assertEqual(hooks["version"], 1)
                self.assertIn("command", hooks["hooks"][event][0])
            else:
                self.assertIn("hooks", hooks["hooks"][event][0])

    def test_init_prepends_into_existing_agents_and_claude_md(self) -> None:
        proj = self.root / "existing_repo"
        proj.mkdir()
        (proj / "AGENTS.md").write_text("# Existing Repo Guidelines\nDo not break prod.\n", encoding="utf-8")
        (proj / "CLAUDE.md").write_text("# Existing Claude Project Rules\nUse pytest.\n", encoding="utf-8")

        init_project(proj, providers=["gemini", "codex", "claude"])

        agents_text = (proj / "AGENTS.md").read_text(encoding="utf-8")
        self.assertTrue(agents_text.startswith("<!-- tokeneff:start -->"))
        self.assertIn("# Existing Repo Guidelines\nDo not break prod.", agents_text)
        self.assertLess(agents_text.index("<!-- tokeneff:end -->"), agents_text.index("# Existing Repo Guidelines"))

        claude_text = (proj / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertTrue(claude_text.startswith("<!-- tokeneff:start -->"))
        self.assertIn("# Existing Claude Project Rules\nUse pytest.", claude_text)

        # Project .codex/config.toml and .gemini/settings.json hooks
        self.assertIn("[mcp_servers.tokeneff]", (proj / ".codex" / "config.toml").read_text(encoding="utf-8"))
        gem_cfg = json.loads((proj / ".gemini" / "settings.json").read_text(encoding="utf-8"))
        self.assertIn("BeforeTool", gem_cfg["hooks"])

        # Running sync_docs updates only inside markers and keeps existing content
        sync_docs(proj)
        agents_after = (proj / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(agents_after.count("<!-- tokeneff:start -->"), 1)
        self.assertIn("# Existing Repo Guidelines\nDo not break prod.", agents_after)

    def test_sync_docs_updates_agents_and_skill_after_md_edit(self) -> None:
        proj = self.root / "sync_app"
        init_project(proj, providers=["gemini"])
        self.assertNotIn("customllm", (proj / "AGENTS.md").read_text(encoding="utf-8"))

        md_path = proj / "tokeneff.md"
        md_path.write_text(
            md_path.read_text(encoding="utf-8")
            + "\n### customllm\n- enabled: true\n- small: mini-1\n",
            encoding="utf-8",
        )
        sync_docs(proj)

        self.assertIn("`customllm`", (proj / "AGENTS.md").read_text(encoding="utf-8"))
        skill_text = (
            proj / ".agents" / "plugins" / "tokeneff" / "skills" / "tokeneff" / "SKILL.md"
        ).read_text(encoding="utf-8")
        self.assertIn("`customllm`", skill_text)

    def test_init_use_global_inherits_global_tokeneff_md(self) -> None:
        setup_global(providers=["claude"])
        proj = self.root / "global_inherited_app"
        init_project(proj, use_global=True)
        self.assertFalse((proj / "tokeneff.md").exists())
        self.assertTrue((proj / "tokeneff.example.md").is_file())
        eff = load_config(proj)
        self.assertEqual(eff.source_scope, "global")
        self.assertEqual(list(eff.data["providers"].keys()), ["claude"])

    def test_init_merges_existing_mcp_json(self) -> None:
        proj = self.root / "existing"
        proj.mkdir()
        (proj / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"other": {"command": "echo"}}}),
            encoding="utf-8",
        )
        init_project(proj, clients=["claude"])
        merged = json.loads((proj / ".mcp.json").read_text(encoding="utf-8"))
        self.assertIn("other", merged["mcpServers"])
        self.assertIn("tokeneff", merged["mcpServers"])

    def test_selected_client_installs_only_native_adapter(self) -> None:
        for client, event in (("claude", "PreToolUse"), ("codex", "PreToolUse"),
                              ("gemini", "BeforeTool"), ("cursor", "preToolUse")):
            with self.subTest(client=client):
                proj = self.root / client
                init_project(proj, clients=[client])
                filename = "settings.json" if client in ("claude", "gemini") else "hooks.json"
                data = json.loads((proj / f".{client}" / filename).read_text())
                self.assertIn(event, data["hooks"])
                for other in set(ALL_CLIENTS) - {client, "antigravity"}:
                    self.assertFalse((proj / f".{other}").exists())
                if client == "gemini":
                    self.assertTrue((proj / "GEMINI.md").exists())
                    self.assertNotIn("tools", data)

    def test_hook_upgrade_preserves_other_handlers_in_shared_group(self) -> None:
        proj = self.root / "mixed"
        settings = proj / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        user_hook = {"type": "command", "command": "echo user", "timeout": 9}
        mention_hook = {"type": "command", "command": "echo 'tokeneff hook PreToolUse --client claude'"}
        settings.write_text(json.dumps({"unrelated": True, "hooks": {"PreToolUse": [
            {"matcher": "Edit", "hooks": [user_hook, {"type": "command", "command":
             "TOKENEFF_PROVIDER=claude tokeneff hook PreToolUse --client claude"}]},
            {"matcher": "Write", "hooks": [mention_hook]},
        ]}}))
        init_project(proj, clients=["claude"])
        first = settings.read_text()
        init_project(proj, clients=["claude"])
        self.assertEqual(settings.read_text(), first)
        data = json.loads(first)
        self.assertTrue(data["unrelated"])
        groups = data["hooks"]["PreToolUse"]
        self.assertEqual(groups[0], {"matcher": "Edit", "hooks": [user_hook]})
        self.assertEqual(groups[1]["hooks"], [mention_hook])
        self.assertEqual(len(groups), 3)

    def test_cursor_hooks_merge_flat_handlers_without_duplicates(self) -> None:
        proj = self.root / "cursor-merge"
        settings = proj / ".cursor" / "hooks.json"
        settings.parent.mkdir(parents=True)
        user = {"command": "./user-check.sh", "matcher": "Write"}
        settings.write_text(json.dumps({"version": 1, "hooks": {"preToolUse": [user],
                                                                 "beforeReadFile": [{"command": "./audit.sh"}]}}))
        init_project(proj, clients=["cursor"])
        init_project(proj, clients=["cursor"])
        data = json.loads(settings.read_text())
        self.assertEqual(data["hooks"]["preToolUse"][0], user)
        self.assertEqual(len(data["hooks"]["preToolUse"]), 2)
        self.assertEqual(data["hooks"]["beforeReadFile"], [{"command": "./audit.sh"}])

    def test_invalid_hook_settings_are_preserved(self) -> None:
        settings = self.root / "bad.json"
        for content in ("{broken", "[]", '{"hooks": []}', '{"hooks": {"PreToolUse": "bad"}}'):
            with self.subTest(content=content):
                settings.write_text(content)
                with self.assertRaises(ValueError):
                    _merge_hooks_json(settings, {"PreToolUse": []})
                self.assertEqual(settings.read_text(), content)

    def test_antigravity_hook_upgrade_is_idempotent_and_preserves_user_hooks(self) -> None:
        proj = self.root / "antigravity-upgrade"
        settings = proj / ".agents" / "plugins" / "tokeneff" / "hooks.json"
        settings.parent.mkdir(parents=True)
        user = {"type": "command", "command": "./user-start.sh"}
        settings.write_text(json.dumps({"other-plugin": {"enabled": True}, "tokeneff-coordination": {
            "SessionStart": [user, {"type": "command", "command": "tokeneff hook SessionStart --client antigravity"}]
        }}))
        init_project(proj, clients=["antigravity"])
        first = settings.read_text()
        init_project(proj, clients=["antigravity"])
        self.assertEqual(settings.read_text(), first)
        data = json.loads(first)
        self.assertEqual(data["other-plugin"], {"enabled": True})
        self.assertEqual(data["tokeneff-coordination"]["SessionStart"][0], user)
        self.assertEqual(len(data["tokeneff-coordination"]["SessionStart"]), 2)

    def test_global_codex_respects_codex_home(self) -> None:
        custom_home = self.root / "custom-codex-home"
        with patch.dict(os.environ, {"CODEX_HOME": str(custom_home)}):
            setup_global(install_clients=["codex"])
        self.assertTrue((custom_home / "hooks.json").is_file())
        self.assertTrue((custom_home / "config.toml").is_file())
        self.assertTrue((custom_home / "AGENTS.md").is_file())

    def test_hook_command_quotes_runner_and_uses_runtime_client_routing(self) -> None:
        with patch("tokeneff.scaffold._resolve_runner", return_value=("/path with spaces/python", ["-m", "tokeneff"])):
            command = _hook_cmd("PreToolUse", "cursor")
        self.assertEqual(shlex.split(command), ["/path with spaces/python", "-m", "tokeneff", "hook",
                                                "PreToolUse", "--client", "cursor"])
        self.assertNotIn("TOKENEFF_PROVIDER=", command)

    def test_generated_hooks_execute_for_each_host(self) -> None:
        proj = self.root / "smoke"
        with patch("tokeneff.scaffold._resolve_runner", return_value=(sys.executable, ["-m", "tokeneff"])):
            init_project(proj, clients=["claude", "codex", "gemini", "cursor"])
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        env.pop("TOKENEFF_CHILD", None)
        env.pop("TOKENEFF_PROVIDER", None)
        for client in ("claude", "codex", "gemini", "cursor"):
            with self.subTest(client=client):
                filename = "settings.json" if client in ("claude", "gemini") else "hooks.json"
                hooks = json.loads((proj / f".{client}" / filename).read_text())["hooks"]
                event = "sessionStart" if client == "cursor" else "SessionStart"
                handler = hooks[event][0]
                if client != "cursor":
                    handler = handler["hooks"][0]
                result = subprocess.run(shlex.split(handler["command"]), cwd=proj, env=env,
                                        input=json.dumps({"session_id": client, "cwd": str(proj)}),
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                data = json.loads(result.stdout)
                context = data["additional_context"] if client == "cursor" else data["hookSpecificOutput"]["additionalContext"]
                provider = "codex" if client == "cursor" else client
                self.assertIn(f"provider={provider}", context)
                before = "preToolUse" if client == "cursor" else "BeforeTool" if client == "gemini" else "PreToolUse"
                handler = hooks[before][0]
                if client != "cursor":
                    handler = handler["hooks"][0]
                tool_name = {"codex": "apply_patch", "claude": "Write", "cursor": "Write", "gemini": "write_file"}[client]
                args = {"file_path": f"{client}.py"}
                if client == "codex":
                    args = {"command": "*** Begin Patch\n*** Add File: codex.py\n+pass\n*** End Patch"}
                payload = {"session_id": client, "cwd": str(proj), "tool_name": tool_name, "tool_input": args}
                for session, denied in ((client, False), (f"{client}-peer", True)):
                    payload["session_id"] = session
                    result = subprocess.run(shlex.split(handler["command"]), cwd=proj, env=env,
                                            input=json.dumps(payload), capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    response = json.loads(result.stdout)
                    if denied:
                        if client in ("claude", "codex"):
                            self.assertEqual(response["hookSpecificOutput"]["permissionDecision"], "deny")
                        else:
                            self.assertEqual(response["permission" if client == "cursor" else "decision"], "deny")
                # Exactly one session owns the file after the conflicting invocation.
                locks = [x for x in Coordinator(proj).get_status()["active_locks"] if x["file_path"] == f"{client}.py"]
                self.assertEqual([x["agent_id"] for x in locks], [client])


if __name__ == "__main__":
    unittest.main()
