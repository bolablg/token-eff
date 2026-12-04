"""Tests for token-efficiency and coordination metrics (tokeneff stats)."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

from tokeneff.compressor import summarize_text
from tokeneff.config import DEFAULT_CONFIG, ResolvedConfig
from tokeneff.coord import Coordinator
from tokeneff.mcp_server import handle_jsonrpc
from tokeneff.metrics import get_stats, reset_stats
from tokeneff.providers import ProviderResponse


class MetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_home = os.environ.get("TOKENEFF_HOME")
        os.environ["TOKENEFF_HOME"] = str(self.root / "global_home")
        self.proj = self.root / "proj_a"
        (self.proj / ".tokeneff").mkdir(parents=True)

    def tearDown(self) -> None:
        if self.old_home is None:
            os.environ.pop("TOKENEFF_HOME", None)
        else:
            os.environ["TOKENEFF_HOME"] = self.old_home
        self.tmp.cleanup()

    def _cfg(self, proj: Path) -> ResolvedConfig:
        return ResolvedConfig(
            data=copy.deepcopy(DEFAULT_CONFIG),
            source_scope="default",
            project_root=proj,
            project_config_path=None,
            global_config_path=self.root / "global_home" / "tokeneff.md",
        )

    def test_efficiency_and_coordination_stats_recorded(self) -> None:
        cfg = self._cfg(self.proj)
        # 1) Small input -> zero-LLM run
        summarize_text(cfg, "ok 2 tests passed")

        # 2) Large input -> offloaded to small model
        big_log = "\n".join(f"info line {i}" for i in range(150)) + "\nERROR: failed at x.py:9"
        summarize_text(
            cfg,
            big_log,
            task="read_tests",
            provider_override="claude",
            caller=lambda **kw: ProviderResponse(text="FAIL x.py:9", usage={}, backend="cli"),
        )

        # 3) Coordination sessions + conflict prevented
        coord = Coordinator(self.proj, resolved_cfg=cfg)
        coord.register_agent("c1", tool="antigravity", provider="gemini", mission="Refactor A")
        coord.acquire_lock("c1", "src/app.py", lock_mode="exclusive")
        coord.acquire_lock("c2", "src/app.py", tool="claude", provider="claude", mission="Edit B")

        st = get_stats(self.proj)
        eff = st["token_efficiency"]
        self.assertEqual(eff["total_runs"], 2)
        self.assertEqual(eff["llm_offloaded_runs"], 1)
        self.assertEqual(eff["zero_llm_runs"], 1)
        self.assertGreater(eff["saved_chars"], 1000)
        self.assertGreater(eff["est_tokens_saved"], 250)
        self.assertGreater(eff["reduction_pct"], 50.0)

        co = st["coordination"]
        self.assertEqual(co["sessions_total"], 2)
        self.assertEqual(co["locks_acquired"], 1)
        self.assertEqual(co["conflicts_prevented"], 1)

        # Global aggregate across projects
        proj_b = self.root / "proj_b"
        (proj_b / ".tokeneff").mkdir(parents=True)
        summarize_text(
            self._cfg(proj_b),
            big_log,
            task="read_logs",
            provider_override="gemini",
            caller=lambda **kw: ProviderResponse(text="ERR", usage={}, backend="cli"),
        )
        g_st = get_stats(global_scope=True)
        self.assertEqual(g_st["projects_tracked"], 2)
        self.assertEqual(g_st["token_efficiency"]["total_runs"], 3)

        # MCP tokeneff_stats tool
        mcp_resp = handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "tokeneff_stats", "arguments": {"cwd": str(self.proj)}},
            }
        )
        mcp_data = json.loads(mcp_resp["result"]["content"][0]["text"])
        self.assertEqual(mcp_data["token_efficiency"]["total_runs"], 2)

        # Reset project stats
        self.assertEqual(reset_stats(self.proj), 2)
        self.assertEqual(get_stats(self.proj)["token_efficiency"]["total_runs"], 0)


if __name__ == "__main__":
    unittest.main()
