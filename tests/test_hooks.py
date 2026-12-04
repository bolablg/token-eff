"""Tests for Antigravity, Claude Code, and recursion-safe lifecycle hooks."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from tokeneff.hooks import handle_hook


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".tokeneff").mkdir()
        self.old_child = os.environ.get("TOKENEFF_CHILD")
        os.environ.pop("TOKENEFF_CHILD", None)

    def tearDown(self) -> None:
        if self.old_child is None:
            os.environ.pop("TOKENEFF_CHILD", None)
        else:
            os.environ["TOKENEFF_CHILD"] = self.old_child
        self.tmp.cleanup()

    def test_antigravity_session_pre_post_stop_flow(self) -> None:
        s1 = handle_hook(
            "SessionStart",
            {"conversationId": "c1", "cwd": str(self.root), "lastUserInput": "Edit main.py"},
            client="antigravity",
        )
        self.assertIn("injectSteps", s1)
        self.assertIn("provider=gemini", s1["injectSteps"][0]["systemMessage"]["systemMessage"])

        p1 = handle_hook(
            "PreToolUse",
            {
                "conversationId": "c1",
                "cwd": str(self.root),
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.root / "main.py")}},
            },
            client="antigravity",
        )
        self.assertEqual(p1["decision"], "allow")

        # Second conversation (say, Codex) sees Gemini peer and is blocked on main.py
        s2 = handle_hook(
            "SessionStart",
            {"conversationId": "c2", "cwd": str(self.root), "lastUserInput": "Also edit main.py"},
            client="codex",
        )
        msg = s2["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("provider=codex", msg)
        self.assertIn("c1", msg)
        self.assertIn("main.py", msg)

        p2 = handle_hook(
            "PreToolUse",
            {
                "conversationId": "c2",
                "cwd": str(self.root),
                "toolCall": {"name": "write_file", "args": {"Path": str(self.root / "main.py")}},
            },
            client="codex",
        )
        self.assertEqual(p2["decision"], "deny")
        self.assertIn("c1", p2["reason"])

        # Stop releases lock -> Session 2 allowed
        handle_hook("Stop", {"conversationId": "c1", "cwd": str(self.root)}, client="antigravity")
        p2_retry = handle_hook(
            "PreToolUse",
            {
                "conversationId": "c2",
                "cwd": str(self.root),
                "toolCall": {"name": "write_file", "args": {"Path": str(self.root / "main.py")}},
            },
            client="codex",
        )
        self.assertEqual(p2_retry["decision"], "allow")

    def test_claude_client_denies_with_hook_specific_output(self) -> None:
        handle_hook(
            "PreToolUse",
            {
                "session_id": "claude-1",
                "cwd": str(self.root),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(self.root / "app.py")},
            },
            client="claude",
        )
        resp = handle_hook(
            "PreToolUse",
            {
                "session_id": "claude-2",
                "cwd": str(self.root),
                "tool_name": "Write",
                "tool_input": {"file_path": str(self.root / "app.py")},
            },
            client="claude",
        )
        self.assertEqual(resp["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_gemini_cli_before_after_session_end_hooks(self) -> None:
        s1 = handle_hook(
            "SessionStart",
            {"session_id": "gem-1", "cwd": str(self.root), "prompt": "Update utils.py"},
            client="gemini",
        )
        self.assertIn("systemMessage", s1)
        b1 = handle_hook(
            "BeforeTool",
            {
                "session_id": "gem-1",
                "cwd": str(self.root),
                "tool_name": "write_file",
                "tool_input": {"file_path": str(self.root / "utils.py")},
            },
            client="gemini",
        )
        self.assertEqual(b1["decision"], "allow")

        b2 = handle_hook(
            "BeforeTool",
            {
                "session_id": "gem-2",
                "cwd": str(self.root),
                "tool_name": "replace",
                "tool_input": {"file_path": str(self.root / "utils.py")},
            },
            client="gemini",
        )
        self.assertEqual(b2["decision"], "deny")

        handle_hook("SessionEnd", {"session_id": "gem-1", "cwd": str(self.root)}, client="gemini")
        b2_retry = handle_hook(
            "BeforeTool",
            {
                "session_id": "gem-2",
                "cwd": str(self.root),
                "tool_name": "replace",
                "tool_input": {"file_path": str(self.root / "utils.py")},
            },
            client="gemini",
        )
        self.assertEqual(b2_retry["decision"], "allow")

    def test_child_summarizer_process_bypasses_hooks(self) -> None:
        # Lock file from conv-1
        handle_hook(
            "PreToolUse",
            {
                "conversationId": "c1",
                "cwd": str(self.root),
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.root / "locked.py")}},
            },
            client="antigravity",
        )
        # Spawned child process has TOKENEFF_CHILD=1 -> should not register or block
        os.environ["TOKENEFF_CHILD"] = "1"
        resp = handle_hook(
            "PreToolUse",
            {
                "conversationId": "child",
                "cwd": str(self.root),
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.root / "locked.py")}},
            },
            client="antigravity",
        )
        self.assertEqual(resp["decision"], "allow")


if __name__ == "__main__":
    unittest.main()
