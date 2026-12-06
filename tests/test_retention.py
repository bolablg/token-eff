"""Retention must remove obsolete data while preserving live cross-chat locks."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from tokeneff.cli import main
from tokeneff.config import DEFAULT_CONFIG, ResolvedConfig
from tokeneff.coord import Coordinator
from tokeneff.md_config import parse_tokeneff_md, render_tokeneff_md
from tokeneff.metrics import get_stats, record_summarize_metric
from tokeneff.retention import cleanup_metrics, policy


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "project"
        self.root.mkdir()
        self.home = Path(self.tmp.name) / "global"
        self.env = patch.dict(os.environ, {"TOKENEFF_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.cfg = ResolvedConfig(
            data=copy.deepcopy(DEFAULT_CONFIG), source_scope="default", project_root=self.root,
            project_config_path=None, global_config_path=self.home / "tokeneff.md",
        )
        self.coord = Coordinator(self.root, resolved_cfg=self.cfg)

    def rows(self, table):
        with sqlite3.connect(self.coord.db_path) as conn:
            return conn.execute(f"SELECT * FROM {table}").fetchall()

    def test_completed_history_removed_after_grace_with_active_history_protected(self):
        self.coord.acquire_lock("live", "app.py", lock_mode="exclusive")
        self.coord.register_agent("done")
        self.coord.complete_agent("done")
        self.assertEqual(len(self.rows("agents")), 2)
        with sqlite3.connect(self.coord.db_path) as conn:
            conn.execute("UPDATE agents SET last_heartbeat = ? WHERE agent_id = 'done'", (time.time() - 172800,))
            conn.execute("UPDATE activity_log SET ts = ?", (time.time() - 172800,))
        result = self.coord.cleanup()
        self.assertEqual(result["agents_deleted"], 1)
        self.assertEqual({r[0] for r in self.rows("agents")}, {"live"})
        self.assertTrue(self.rows("file_locks"))
        self.assertEqual({r[2] for r in self.rows("activity_log")}, {"live"})
        mirror = [json.loads(line) for line in self.coord.log_path.read_text().splitlines()]
        self.assertEqual({r["agent_id"] for r in mirror}, {"live"})
        self.assertFalse(self.coord.acquire_lock("other", "app.py").allowed)

    def test_zero_retention_removes_completion_immediately(self):
        self.cfg.data["coordination"]["log_retention_days"] = 0
        self.coord.register_agent("done")
        self.coord.acquire_lock("done", "app.py")
        self.coord.complete_agent("done")
        self.assertEqual(self.rows("agents"), [])
        self.assertEqual(self.rows("activity_log"), [])
        self.assertEqual(self.rows("file_locks"), [])
        self.assertEqual(self.coord.log_path.read_text(), "")

    def test_abandoned_session_expires_and_unexpired_lock_remains_protected(self):
        self.coord.acquire_lock("abandoned", "old.py")
        self.coord.acquire_lock("protected", "current.py", lock_mode="exclusive")
        old = time.time() - 200000
        with sqlite3.connect(self.coord.db_path) as conn:
            conn.execute("UPDATE agents SET last_heartbeat = ?", (old,))
            conn.execute("UPDATE file_locks SET expires_at = ? WHERE agent_id = 'abandoned'", (old,))
            conn.execute("UPDATE activity_log SET ts = ?", (old,))
        self.coord.cleanup()
        self.assertEqual({r[0] for r in self.rows("agents")}, {"protected"})
        self.assertFalse(self.coord.acquire_lock("other", "current.py").allowed)
        self.assertTrue(self.coord.acquire_lock("other", "old.py").allowed)

    def test_history_cap_and_legacy_mirror_repair(self):
        self.cfg.data["coordination"]["max_history_events"] = 2
        self.coord.register_agent("done")
        for _ in range(8):
            self.coord.record_edit("done", "app.py")
        self.coord.complete_agent("done")
        self.assertEqual(len(self.rows("activity_log")), 2)
        self.coord.log_path.write_text("junk\n" * 10000)
        Coordinator(self.root, resolved_cfg=self.cfg)
        self.assertEqual(len(self.coord.log_path.read_text().splitlines()), 2)

    def test_startup_repairs_mirror_after_interrupted_transaction(self):
        self.cfg.data["coordination"]["log_retention_days"] = 0
        self.coord.register_agent("live")
        rewrite = self.coord._rewrite_log
        def interrupt(conn):
            rewrite(conn)
            raise OSError("simulated interruption before commit")
        conn = self.coord._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE agents SET status = 'completed'")
            with patch.object(self.coord, "_rewrite_log", side_effect=interrupt):
                with self.assertRaises(OSError):
                    self.coord._commit(conn)
        finally:
            conn.close()  # Rolls back; the database still contains the live registration.
        self.assertEqual(self.coord.log_path.read_text(), "")
        staging = self.coord.log_path.with_suffix(".jsonl.tmp")
        staging.write_text("interrupted staging data")
        Coordinator(self.root, resolved_cfg=self.cfg)
        self.assertFalse(staging.exists())
        records = [json.loads(line) for line in self.coord.log_path.read_text().splitlines()]
        self.assertEqual([r["agent_id"] for r in records], ["live"])

    def test_cleanup_reclaims_physical_space(self):
        self.coord.register_agent("done")
        with sqlite3.connect(self.coord.db_path) as conn:
            conn.executemany(
                "INSERT INTO activity_log(ts, agent_id, event, detail) VALUES (?, 'done', 'TEST', ?)",
                [(time.time(), "x" * 10000)] * 300,
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = self.coord.db_path.stat().st_size
        self.cfg.data["coordination"]["log_retention_days"] = 0
        self.coord.complete_agent("done")
        self.coord.cleanup()
        self.assertLess(self.coord.db_path.stat().st_size, before // 2)

    def test_concurrent_cleanup_does_not_lose_live_events(self):
        self.coord.register_agent("live")
        def edit():
            other = Coordinator(self.root, resolved_cfg=self.cfg)
            for _ in range(8):
                other.record_edit("live", "app.py")
        with ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(edit)
            for _ in range(4):
                self.coord.cleanup()
            future.result()
        mirror = [json.loads(line) for line in self.coord.log_path.read_text().splitlines()]
        self.assertEqual(sum(r["event"] == "FILE_EDITED" for r in mirror), 8)
        self.assertEqual(len(mirror), len(self.rows("activity_log")))

    def test_metrics_age_and_count_limits_project_and_global(self):
        self.cfg.data["coordination"]["max_history_events"] = 2
        with patch("tokeneff.metrics.load_config", return_value=self.cfg):
            for _ in range(4):
                record_summarize_metric(project_root=self.root, task="read_tests", provider="codex",
                                        backend="cli", model="small", used_llm=True,
                                        raw_chars=100, compressed_chars=80, returned_chars=20)
            for db in [self.coord.db_path, self.home / "metrics.db"]:
                with sqlite3.connect(db) as conn:
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM efficiency_events").fetchone()[0], 2)
                    conn.execute("UPDATE efficiency_events SET ts = ?", (time.time() - 31 * 86400,))
            self.assertEqual(get_stats(self.root)["token_efficiency"]["total_runs"], 0)
            self.assertEqual(get_stats(global_scope=True)["token_efficiency"]["total_runs"], 0)
        self.assertEqual(cleanup_metrics(self.home / "missing.db", policy({})), {"metrics_deleted": 0})

    def test_markdown_policy_roundtrip_and_cli(self):
        self.cfg.data["coordination"].update(log_retention_days=0, metrics_retention_days=14, max_history_events=50)
        parsed = parse_tokeneff_md(render_tokeneff_md(self.cfg.data))
        self.assertEqual(policy(parsed), policy(self.cfg.data))
        with patch("tokeneff.cli._coord_for_cwd", return_value=self.coord), patch("builtins.print"):
            self.assertEqual(main(["cleanup", "--cwd", str(self.root)]), 0)


if __name__ == "__main__":
    unittest.main()
