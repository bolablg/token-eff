"""Tests for global and project scaffolding, non-destructive prepending, and multi-tool install."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from tokeneff.config import load_config
from tokeneff.scaffold import ALL_CLIENTS, init_project, setup_global, sync_docs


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
        self.assertTrue(gemini_settings["tools"]["enableHooks"])
        self.assertIn("BeforeTool", gemini_settings["hooks"])
        self.assertEqual(gemini_settings["mcpServers"]["tokeneff"]["env"]["TOKENEFF_PROVIDER"], "gemini")

        # Cursor global
        cursor_mcp = json.loads((fake_home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(cursor_mcp["mcpServers"]["tokeneff"]["env"]["TOKENEFF_PROVIDER"], "codex")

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


if __name__ == "__main__":
    unittest.main()
