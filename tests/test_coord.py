"""Tests for cross-conversation coordination and intent-aware locking."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tokeneff.coord import Coordinator


class CoordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.coord = Coordinator(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_register_and_exclusive_conflict_blocks_second_agent(self) -> None:
        self.coord.register_agent("conv-1", tool="antigravity", mission="Refactor auth")
        d1 = self.coord.acquire_lock(
            "conv-1", "src/auth.py", intent="Update login", lock_mode="exclusive"
        )
        self.assertTrue(d1.allowed)

        d2 = self.coord.acquire_lock(
            "conv-2", "src/auth.py", intent="Update token", mission="Add OAuth"
        )
        self.assertFalse(d2.allowed)
        self.assertEqual(len(d2.conflicts), 1)
        self.assertEqual(d2.conflicts[0].agent_id, "conv-1")

        # After conv-1 releases, conv-2 can acquire
        self.coord.release_locks("conv-1", "src/auth.py")
        d3 = self.coord.acquire_lock("conv-2", "src/auth.py", intent="Update token")
        self.assertTrue(d3.allowed)

    def test_disjoint_regions_allow_concurrent_shared_intent(self) -> None:
        d1 = self.coord.acquire_lock(
            "conv-1", "src/api.py", region="L10-40", intent="Add /login"
        )
        self.assertTrue(d1.allowed)

        d2 = self.coord.acquire_lock(
            "conv-2", "src/api.py", region="L80-120", intent="Add /health"
        )
        self.assertTrue(d2.allowed)

        # Overlapping region blocks
        d3 = self.coord.acquire_lock(
            "conv-3", "src/api.py", region="L20-50", intent="Modify /login"
        )
        self.assertFalse(d3.allowed)

    def test_semantic_conflict_checker_allows_or_blocks(self) -> None:
        coord = Coordinator(
            self.root,
            semantic_checker=lambda fp, holder, m, i: (
                "docstrings" in i.lower(),
                "docstrings only" if "docstrings" in i.lower() else "logic conflict",
            ),
        )
        coord.acquire_lock("conv-1", "src/core.py", mission="Fix billing", intent="Change tax calc")
        # Contradictory -> blocked
        d_block = coord.acquire_lock(
            "conv-2", "src/core.py", mission="Refactor billing", intent="Rewrite tax calc"
        )
        self.assertFalse(d_block.allowed)
        self.assertTrue(d_block.used_semantic_check)

        # Compatible -> allowed
        d_ok = coord.acquire_lock(
            "conv-2", "src/core.py", mission="Docs", intent="Add docstrings only"
        )
        self.assertTrue(d_ok.allowed)
        self.assertTrue(d_ok.used_semantic_check)

    def test_stale_lock_expires_automatically(self) -> None:
        d1 = self.coord.acquire_lock("conv-1", "app.py", ttl_seconds=-1)
        self.assertTrue(d1.allowed)
        d2 = self.coord.acquire_lock("conv-2", "app.py")
        self.assertTrue(d2.allowed)

    def test_jsonl_log_written(self) -> None:
        self.coord.register_agent("conv-1", tool="claude", mission="Build tests")
        self.coord.complete_agent("conv-1")
        lines = (self.root / ".tokeneff" / "agent_log.jsonl").read_text(encoding="utf-8").splitlines()
        events = [json.loads(line)["event"] for line in lines]
        self.assertIn("REGISTER", events)
        self.assertIn("COMPLETE", events)


if __name__ == "__main__":
    unittest.main()
