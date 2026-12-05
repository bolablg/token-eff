"""Tests for Antigravity, Claude Code, and recursion-safe lifecycle hooks."""

from __future__ import annotations

import os
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tokeneff.coord import Coordinator
from tokeneff.hooks import handle_hook, run_hook_stdio


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".tokeneff").mkdir()
        self.old_child = os.environ.get("TOKENEFF_CHILD")
        os.environ.pop("TOKENEFF_CHILD", None)
        self.env_patch = patch.dict(os.environ, {"TOKENEFF_HOME": str(self.root / "user" / "global")})
        self.env_patch.start()
        self.provider = os.environ.pop("TOKENEFF_PROVIDER", None)

    def tearDown(self) -> None:
        self.env_patch.stop()
        if self.provider is not None:
            os.environ["TOKENEFF_PROVIDER"] = self.provider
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
        msg = s2["hookSpecificOutput"]["additionalContext"]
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
        self.assertEqual(p2["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("c1", p2["hookSpecificOutput"]["permissionDecisionReason"])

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
        self.assertEqual(p2_retry, {})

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

    def test_cursor_native_session_and_conflict_protocol(self) -> None:
        payload = {"conversation_id": "cursor-one", "workspace_roots": [str(self.root)]}
        banner = handle_hook("sessionStart", payload, client="cursor")
        self.assertIn("provider=codex", banner["additional_context"])
        write = {**payload, "tool_name": "Write", "tool_input": {"file_path": "shared.py"}}
        self.assertEqual(handle_hook("preToolUse", write, client="cursor"), {"permission": "allow"})
        handle_hook("postToolUse", write, client="cursor")
        other = {**write, "conversation_id": "cursor-two"}
        denial = handle_hook("preToolUse", other, client="cursor")
        self.assertEqual(denial["permission"], "deny")
        self.assertIn("cursor-one", denial["agent_message"])
        self.assertEqual(denial["agent_message"], denial["user_message"])
        status = Coordinator(self.root).get_status(log_limit=20)
        self.assertTrue(any(e["event"] == "FILE_EDITED" for e in status["recent_logs"]))
        handle_hook("sessionEnd", payload, client="cursor")
        self.assertEqual(handle_hook("preToolUse", other, client="cursor"), {"permission": "allow"})

    def test_codex_patch_paths_and_native_deny_response(self) -> None:
        patch_text = ("*** Begin Patch\n*** Add File: new.py\n+pass\n"
                      "*** Update File: old.py\n*** Move to: moved.py\n@@\n-old\n+new\n"
                      "*** Delete File: gone.py\n*** End Patch")
        payload = {"session_id": "codex-one", "cwd": str(self.root),
                   "tool_name": "apply_patch", "tool_input": {"command": patch_text}}
        self.assertEqual(handle_hook("PreToolUse", payload, client="codex"), {})
        handle_hook("PostToolUse", payload, client="codex")
        status = Coordinator(self.root).get_status(log_limit=20)
        self.assertEqual({Path(x["file_path"]).name for x in status["active_locks"]},
                         {"new.py", "old.py", "moved.py", "gone.py"})
        denial = handle_hook("PreToolUse", {**payload, "session_id": "codex-two"}, client="codex")
        self.assertEqual(denial["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(denial["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertNotIn("decision", denial)
        handle_hook("SessionEnd", payload, client="codex")
        self.assertEqual(Coordinator(self.root).get_status()["active_locks"], [])

    def test_relative_tool_paths_use_hook_cwd(self) -> None:
        subdir = self.root / "src"
        subdir.mkdir()
        handle_hook("PreToolUse", {"session_id": "one", "cwd": str(subdir), "tool_name": "Write",
                                   "tool_input": {"file_path": "app.py"}}, client="claude")
        denial = handle_hook("BeforeTool", {"session_id": "two", "cwd": str(self.root),
                                             "tool_input": {"file_path": "src/app.py"}}, client="gemini")
        self.assertEqual(denial["decision"], "deny")

    def test_neutral_responses_do_not_grant_host_permissions(self) -> None:
        for client in ("claude", "codex"):
            with self.subTest(client=client):
                self.assertEqual(handle_hook("PreToolUse", {"cwd": str(self.root)}, client=client), {})
        self.assertFalse((self.root / ".tokeneff" / "coordination.db").exists())

    def test_cursor_uses_configured_provider_mapping(self) -> None:
        (self.root / "tokeneff.md").write_text(
            "## Providers\n\n### claude\n- enabled: true\n- kind: anthropic\n"
            "- clients: cursor\n- small: haiku\n"
        )
        result = handle_hook("sessionStart", {"conversation_id": "cursor-claude", "cwd": str(self.root)},
                             client="cursor")
        self.assertIn("provider=claude", result["additional_context"])
        self.assertIn("haiku", result["additional_context"])

    def test_native_stdio_writes_one_json_object(self) -> None:
        for client, event, expected in (("claude", "SessionStart", "hookSpecificOutput"),
                                        ("codex", "SessionStart", "hookSpecificOutput"),
                                        ("gemini", "SessionStart", "hookSpecificOutput"),
                                        ("cursor", "sessionStart", "additional_context")):
            with self.subTest(client=client):
                output = io.StringIO()
                payload = json.dumps({"session_id": client, "cwd": str(self.root)})
                with patch("sys.stdin", io.StringIO(payload)), redirect_stdout(output):
                    self.assertEqual(run_hook_stdio(event, client), 0)
                self.assertEqual(len(output.getvalue().splitlines()), 1)
                self.assertIn(expected, json.loads(output.getvalue()))


if __name__ == "__main__":
    unittest.main()
