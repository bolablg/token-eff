"""Tests for the stdio JSON-RPC MCP server."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tokeneff.mcp_server import handle_jsonrpc


class McpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".tokeneff").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_initialize_and_tools_list(self) -> None:
        init_resp = handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
        )
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "tokeneff")

        notif = handle_jsonrpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIsNone(notif)

        tools_resp = handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in tools_resp["result"]["tools"]]
        self.assertIn("tokeneff_route_resolve", names)
        self.assertIn("tokeneff_summarize", names)
        self.assertIn("tokeneff_coord_acquire", names)

    def test_coord_and_route_tool_calls(self) -> None:
        route_resp = handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "tokeneff_route_resolve",
                    "arguments": {"task_or_tier": "read_logs", "cwd": str(self.root)},
                },
            }
        )
        payload = json.loads(route_resp["result"]["content"][0]["text"])
        self.assertEqual(payload["resolved_tier"], "small")

        reg_resp = handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "tokeneff_coord_register",
                    "arguments": {
                        "agent_id": "mcp-1",
                        "mission": "Write tests",
                        "cwd": str(self.root),
                    },
                },
            }
        )
        self.assertFalse(reg_resp["result"]["isError"])

        stat_resp = handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "tokeneff_coord_status",
                    "arguments": {"cwd": str(self.root)},
                },
            }
        )
        stat_data = json.loads(stat_resp["result"]["content"][0]["text"])
        self.assertEqual(stat_data["active_agents"][0]["agent_id"], "mcp-1")


if __name__ == "__main__":
    unittest.main()
