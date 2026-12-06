"""Bounded history retention and safe SQLite space reclamation."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Dict


def policy(data: Dict[str, Any]) -> Dict[str, int]:
    settings = data.get("coordination") or {}
    return {
        "log_retention_days": max(0, int(settings.get("log_retention_days", 1))),
        "metrics_retention_days": max(0, int(settings.get("metrics_retention_days", 30))),
        "max_history_events": max(0, int(settings.get("max_history_events", 10000))),
    }


def prune_metrics(conn: sqlite3.Connection, settings: Dict[str, int], now: float) -> int:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'efficiency_events'").fetchone():
        return 0
    removed = conn.execute(
        "DELETE FROM efficiency_events WHERE ts <= ?",
        (now - settings["metrics_retention_days"] * 86400,),
    ).rowcount
    removed += conn.execute(
        "DELETE FROM efficiency_events WHERE id IN "
        "(SELECT id FROM efficiency_events ORDER BY id DESC LIMIT -1 OFFSET ?)",
        (settings["max_history_events"],),
    ).rowcount
    return removed


def reclaim_space(conn: sqlite3.Connection, *, force: bool = False) -> None:
    """Compact sizeable free space, letting SQLite arbitrate concurrent access."""
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    if force or (free * page_size >= 1024 * 1024 and free >= pages // 4):
        try:
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError as exc:
            # Defer compaction when another connection is busy; never delete sidecars.
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise


def cleanup_metrics(db_path: Path, settings: Dict[str, int]) -> Dict[str, int]:
    if not db_path.is_file():
        return {"metrics_deleted": 0}
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        removed = prune_metrics(conn, settings, time.time())
        conn.execute("COMMIT")
        reclaim_space(conn, force=True)
        return {"metrics_deleted": removed}
    finally:
        conn.close()
