"""Token-efficiency and coordination telemetry for tokeneff."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional

from tokeneff.config import CONFIG_DIR_NAME, get_global_home, load_config
from tokeneff.retention import policy, prune_metrics, reclaim_space

_SCHEMA = """
CREATE TABLE IF NOT EXISTS efficiency_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    project_root TEXT NOT NULL DEFAULT '',
    task TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    backend TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    used_llm INTEGER NOT NULL DEFAULT 0,
    raw_chars INTEGER NOT NULL DEFAULT 0,
    compressed_chars INTEGER NOT NULL DEFAULT 0,
    returned_chars INTEGER NOT NULL DEFAULT 0,
    saved_chars INTEGER NOT NULL DEFAULT 0,
    est_tokens_saved INTEGER NOT NULL DEFAULT 0,
    attempts_count INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS efficiency_events_ts ON efficiency_events(ts);
"""


def est_tokens(chars: int) -> int:
    """Approximate token count (~4 chars/token) for character-level metrics."""
    if chars <= 0:
        return 0
    return max(1, (chars + 3) // 4)


def _init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.executescript(_SCHEMA)
    return conn


def _insert_event(
    db_path: Path,
    *,
    ts: float,
    project_root: str,
    task: str,
    provider: str,
    backend: str,
    model: str,
    used_llm: bool,
    raw_chars: int,
    compressed_chars: int,
    returned_chars: int,
    attempts_count: int,
) -> None:
    saved_chars = max(0, raw_chars - returned_chars)
    saved_tokens = max(0, est_tokens(raw_chars) - est_tokens(returned_chars))
    conn = _init_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO efficiency_events (
                ts, project_root, task, provider, backend, model, used_llm,
                raw_chars, compressed_chars, returned_chars, saved_chars,
                est_tokens_saved, attempts_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                project_root,
                task,
                provider,
                backend,
                model,
                1 if used_llm else 0,
                raw_chars,
                compressed_chars,
                returned_chars,
                saved_chars,
                saved_tokens,
                max(1, attempts_count),
            ),
        )
        settings_root = Path(project_root) if db_path.name == "coordination.db" else get_global_home()
        prune_metrics(conn, policy(load_config(settings_root).data), ts)
        conn.execute("COMMIT")
        reclaim_space(conn)
    finally:
        conn.close()


def record_summarize_metric(
    *,
    project_root: Optional[Path],
    task: str,
    provider: str,
    backend: str,
    model: str,
    used_llm: bool,
    raw_chars: int,
    compressed_chars: int,
    returned_chars: int,
    attempts_count: int = 1,
    mirror_global: bool = True,
) -> None:
    """Persist summarization metrics to project DB and optionally global metrics DB."""
    now = time.time()
    proj_str = str(project_root.resolve()) if project_root else ""

    if project_root is not None:
        proj_db = project_root.resolve() / CONFIG_DIR_NAME / "coordination.db"
        try:
            _insert_event(
                proj_db,
                ts=now,
                project_root=proj_str,
                task=task,
                provider=provider,
                backend=backend,
                model=model,
                used_llm=used_llm,
                raw_chars=raw_chars,
                compressed_chars=compressed_chars,
                returned_chars=returned_chars,
                attempts_count=attempts_count,
            )
        except (OSError, sqlite3.Error):
            pass

    if mirror_global:
        global_db = get_global_home() / "metrics.db"
        try:
            _insert_event(
                global_db,
                ts=now,
                project_root=proj_str,
                task=task,
                provider=provider,
                backend=backend,
                model=model,
                used_llm=used_llm,
                raw_chars=raw_chars,
                compressed_chars=compressed_chars,
                returned_chars=returned_chars,
                attempts_count=attempts_count,
            )
        except (OSError, sqlite3.Error):
            # Sandboxed environments may disallow writes outside the workspace
            pass


def _query_efficiency(db_path: Path, since_ts: Optional[float] = None) -> Dict[str, Any]:
    if not db_path.is_file():
        return {
            "total_runs": 0,
            "llm_offloaded_runs": 0,
            "zero_llm_runs": 0,
            "fallback_retries": 0,
            "raw_chars": 0,
            "returned_chars": 0,
            "saved_chars": 0,
            "reduction_pct": 0.0,
            "est_raw_tokens": 0,
            "est_returned_tokens": 0,
            "est_tokens_saved": 0,
            "by_model": [],
            "by_task": [],
        }

    conn = _init_db(db_path)
    try:
        settings_root = db_path.parent.parent if db_path.name == "coordination.db" else get_global_home()
        conn.execute("BEGIN IMMEDIATE")
        prune_metrics(conn, policy(load_config(settings_root).data), time.time())
        conn.execute("COMMIT")
        reclaim_space(conn)
        where = "WHERE ts >= ?" if since_ts is not None else ""
        params = (since_ts,) if since_ts is not None else ()

        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_runs,
                COALESCE(SUM(used_llm), 0) AS llm_runs,
                COALESCE(SUM(CASE WHEN used_llm = 0 THEN 1 ELSE 0 END), 0) AS zero_llm_runs,
                COALESCE(SUM(CASE WHEN attempts_count > 1 THEN attempts_count - 1 ELSE 0 END), 0) AS retries,
                COALESCE(SUM(raw_chars), 0) AS raw_chars,
                COALESCE(SUM(returned_chars), 0) AS returned_chars,
                COALESCE(SUM(saved_chars), 0) AS saved_chars,
                COALESCE(SUM(est_tokens_saved), 0) AS est_tokens_saved
            FROM efficiency_events
            {where}
            """,
            params,
        ).fetchone()

        raw_chars = int(row["raw_chars"])
        returned_chars = int(row["returned_chars"])
        saved_chars = int(row["saved_chars"])
        reduction_pct = round((saved_chars / raw_chars) * 100.0, 1) if raw_chars > 0 else 0.0

        by_model = [
            {
                "provider": r["provider"] or "none",
                "backend": r["backend"] or "local",
                "model": r["model"] or "deterministic",
                "runs": int(r["runs"]),
                "est_tokens_saved": int(r["tokens_saved"]),
            }
            for r in conn.execute(
                f"""
                SELECT provider, backend, model, COUNT(*) AS runs,
                       COALESCE(SUM(est_tokens_saved), 0) AS tokens_saved
                FROM efficiency_events
                {where}
                GROUP BY provider, backend, model
                ORDER BY runs DESC
                """,
                params,
            ).fetchall()
        ]

        by_task = [
            {
                "task": r["task"] or "unknown",
                "runs": int(r["runs"]),
                "est_tokens_saved": int(r["tokens_saved"]),
            }
            for r in conn.execute(
                f"""
                SELECT task, COUNT(*) AS runs,
                       COALESCE(SUM(est_tokens_saved), 0) AS tokens_saved
                FROM efficiency_events
                {where}
                GROUP BY task
                ORDER BY runs DESC
                """,
                params,
            ).fetchall()
        ]

        return {
            "total_runs": int(row["total_runs"]),
            "llm_offloaded_runs": int(row["llm_runs"]),
            "zero_llm_runs": int(row["zero_llm_runs"]),
            "fallback_retries": int(row["retries"]),
            "raw_chars": raw_chars,
            "returned_chars": returned_chars,
            "saved_chars": saved_chars,
            "reduction_pct": reduction_pct,
            "est_raw_tokens": est_tokens(raw_chars),
            "est_returned_tokens": est_tokens(returned_chars),
            "est_tokens_saved": int(row["est_tokens_saved"]),
            "by_model": by_model,
            "by_task": by_task,
        }
    finally:
        conn.close()


def _query_coordination_metrics(db_path: Path, since_ts: Optional[float] = None) -> Dict[str, Any]:
    empty = {
        "sessions_total": 0,
        "sessions_by_provider": [],
        "locks_acquired": 0,
        "files_edited": 0,
        "conflicts_prevented": 0,
        "waits_triggered": 0,
        "stale_locks_expired": 0,
    }
    if not db_path.is_file():
        return empty

    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "activity_log" not in tables or "agents" not in tables:
            return empty

        where_ts = "WHERE ts >= ?" if since_ts is not None else ""
        params = (since_ts,) if since_ts is not None else ()
        counts: Dict[str, int] = {}
        for r in conn.execute(
            f"SELECT event, COUNT(*) AS cnt FROM activity_log {where_ts} GROUP BY event",
            params,
        ).fetchall():
            counts[r["event"]] = int(r["cnt"])

        where_ag = "WHERE started_at >= ?" if since_ts is not None else ""
        ag_total = int(
            conn.execute(f"SELECT COUNT(*) FROM agents {where_ag}", params).fetchone()[0]
        )
        ag_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agents)").fetchall()}
        prov_expr = "provider" if "provider" in ag_cols else "'' AS provider"
        by_prov = [
            {
                "provider": r["provider"] or "unknown",
                "tool": r["tool"] or "unknown",
                "sessions": int(r["cnt"]),
            }
            for r in conn.execute(
                f"SELECT {prov_expr}, tool, COUNT(*) AS cnt FROM agents {where_ag} GROUP BY 1, 2 ORDER BY cnt DESC",
                params,
            ).fetchall()
        ]
        return {
            "sessions_total": ag_total,
            "sessions_by_provider": by_prov,
            "locks_acquired": counts.get("LOCK_ACQUIRE", 0),
            "files_edited": counts.get("FILE_EDITED", 0),
            "conflicts_prevented": counts.get("CONFLICT_DETECTED", 0),
            "waits_triggered": counts.get("WAIT", 0),
            "stale_locks_expired": counts.get("LOCK_EXPIRED", 0),
        }
    finally:
        conn.close()


def get_stats(
    project_root: Optional[Path] = None,
    *,
    global_scope: bool = False,
    days: Optional[int] = None,
) -> Dict[str, Any]:
    """Return token-efficiency and coordination metrics for a project or globally."""
    since_ts = (time.time() - (days * 86400)) if days is not None and days > 0 else None

    if global_scope:
        db_path = get_global_home() / "metrics.db"
        eff = _query_efficiency(db_path, since_ts=since_ts)
        projects_count = 0
        if db_path.is_file():
            conn = _init_db(db_path)
            try:
                where = "WHERE project_root != ''" + (" AND ts >= ?" if since_ts is not None else "")
                params = (since_ts,) if since_ts is not None else ()
                projects_count = int(
                    conn.execute(
                        f"SELECT COUNT(DISTINCT project_root) FROM efficiency_events {where}",
                        params,
                    ).fetchone()[0]
                )
            finally:
                conn.close()
        return {
            "scope": "global",
            "days": days,
            "projects_tracked": projects_count,
            "token_efficiency": eff,
        }

    if project_root is None:
        return {
            "scope": "project",
            "project_root": None,
            "days": days,
            "token_efficiency": _query_efficiency(Path("/nonexistent"), since_ts=since_ts),
            "coordination": _query_coordination_metrics(Path("/nonexistent"), since_ts=since_ts),
        }

    db_path = project_root.resolve() / CONFIG_DIR_NAME / "coordination.db"
    return {
        "scope": "project",
        "project_root": str(project_root.resolve()),
        "days": days,
        "token_efficiency": _query_efficiency(db_path, since_ts=since_ts),
        "coordination": _query_coordination_metrics(db_path, since_ts=since_ts),
    }


def reset_stats(project_root: Optional[Path] = None, *, global_scope: bool = False) -> int:
    """Clear efficiency_events rows for a project or global metrics DB."""
    db_path = (
        (get_global_home() / "metrics.db")
        if global_scope
        else ((project_root.resolve() / CONFIG_DIR_NAME / "coordination.db") if project_root else None)
    )
    if db_path is None or not db_path.is_file():
        return 0
    conn = _init_db(db_path)
    try:
        cur = conn.execute("DELETE FROM efficiency_events")
        return cur.rowcount
    finally:
        conn.close()
