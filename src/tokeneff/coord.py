"""Cross-conversation agent registry, activity log, and intent-aware file locking."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from tokeneff.config import CONFIG_DIR_NAME, ResolvedConfig, load_config, resolve_provider_name
from tokeneff.providers import ProviderUnavailableError
from tokeneff.project_storage import ensure_project_storage
from tokeneff.router import CallerFn, call_with_fallback
from tokeneff.retention import policy, prune_metrics, reclaim_space

_LINE_RANGE_RE = re.compile(r"^\s*(?:L)?(\d+)\s*[-:]\s*(?:L)?(\d+)\s*$", re.IGNORECASE)


def _utc_iso(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class LockHolder:
    """Active lock held by another agent on a file."""

    agent_id: str
    tool: str
    mission: str
    intent: str
    region: str
    lock_mode: str
    acquired_at: float
    expires_at: float


@dataclass
class LockDecision:
    """Result of requesting a write lock on a file."""

    allowed: bool
    file_path: str
    reason: str
    mode: str = "shared_intent"
    conflicts: List[LockHolder] = field(default_factory=list)
    used_semantic_check: bool = False


SemanticCheckerFn = Callable[[str, LockHolder, str, str], Tuple[bool, str]]


def _regions_disjoint(region_a: str, region_b: str) -> bool:
    """Return True if two non-empty region descriptors are provably disjoint."""
    ra = (region_a or "").strip()
    rb = (region_b or "").strip()
    if not ra or not rb:
        return False

    ma = _LINE_RANGE_RE.match(ra)
    mb = _LINE_RANGE_RE.match(rb)
    if ma and mb:
        a1, a2 = int(ma.group(1)), int(ma.group(2))
        b1, b2 = int(mb.group(1)), int(mb.group(2))
        lo_a, hi_a = min(a1, a2), max(a1, a2)
        lo_b, hi_b = min(b1, b2), max(b1, b2)
        return hi_a < lo_b or hi_b < lo_a

    # Symbol / section names (e.g. "class Auth" vs "class Billing")
    na = ra.lower()
    nb = rb.lower()
    if na == nb or na in nb or nb in na:
        return False
    return True


class Coordinator:
    """SQLite + JSONL coordinator scoped to a project root."""

    def __init__(
        self,
        project_root: Path,
        resolved_cfg: Optional[ResolvedConfig] = None,
        caller: Optional[CallerFn] = None,
        semantic_checker: Optional[SemanticCheckerFn] = None,
    ) -> None:
        self.project_root = project_root.expanduser().resolve()
        self.tokeneff_dir = self.project_root / CONFIG_DIR_NAME
        self.db_path = self.tokeneff_dir / "coordination.db"
        self.log_path = self.tokeneff_dir / "agent_log.jsonl"
        self.resolved_cfg = resolved_cfg or load_config(self.project_root)
        self.caller = caller
        self.semantic_checker = semantic_checker
        self._init_storage()

    def _coord_cfg(self) -> Dict[str, Any]:
        return self.resolved_cfg.data.get("coordination") or {}

    def _default_ttl(self) -> int:
        return int(self._coord_cfg().get("lock_ttl_seconds", 1800))

    def _default_lock_mode(self) -> str:
        mode = str(self._coord_cfg().get("default_lock_mode", "shared_intent")).strip().lower()
        return mode if mode in ("exclusive", "shared_intent") else "shared_intent"

    def _init_storage(self) -> None:
        ensure_project_storage(self.project_root)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    agent_id TEXT PRIMARY KEY,
                    tool TEXT NOT NULL DEFAULT 'unknown',
                    provider TEXT NOT NULL DEFAULT '',
                    mission TEXT NOT NULL DEFAULT '',
                    scope_paths TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'active',
                    started_at REAL NOT NULL,
                    last_heartbeat REAL NOT NULL,
                    ttl_seconds INTEGER NOT NULL DEFAULT 1800
                );

                CREATE TABLE IF NOT EXISTS file_locks (
                    file_path TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    lock_mode TEXT NOT NULL DEFAULT 'shared_intent',
                    intent TEXT NOT NULL DEFAULT '',
                    region TEXT NOT NULL DEFAULT '',
                    acquired_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (file_path, agent_id)
                );

                CREATE TABLE IF NOT EXISTS activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    agent_id TEXT NOT NULL,
                    event TEXT NOT NULL,
                    file_path TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT ''
                );
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(agents)").fetchall()
            }
            if "provider" not in cols:
                conn.execute("ALTER TABLE agents ADD COLUMN provider TEXT NOT NULL DEFAULT '';")
            # SQLite is authoritative: reconcile the inspection mirror after interrupted
            # appends/rewrites, including any filesystem writes from a rolled-back transaction.
            conn.execute("BEGIN IMMEDIATE;")
            self._startup_cleanup = self._commit(conn, rewrite=True)
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _rewrite_log(self, conn: sqlite3.Connection) -> None:
        """Rebuild the inspection mirror under the SQLite writer lock, atomically."""
        # A fixed staging path cannot accumulate one orphan per interrupted cleanup.
        # All mirror writers hold the SQLite writer lock.
        temp_path = self.log_path.with_suffix(".jsonl.tmp")
        try:
            with temp_path.open("w", encoding="utf-8") as f:
                for row in conn.execute("SELECT ts, agent_id, event, file_path, detail FROM activity_log ORDER BY id"):
                    record = dict(row)
                    record["ts"] = _utc_iso(record["ts"])
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            temp_path.replace(self.log_path)
        finally:
            temp_path.unlink(missing_ok=True)

    def _prune_history(self, conn: sqlite3.Connection, now: float) -> Dict[str, int]:
        settings = policy(self.resolved_cfg.data)
        cutoff = now - settings["log_retention_days"] * 86400
        # An unexpired lock protects even an inconsistent/missing registry entry.
        inactive = """status != 'active' AND agent_id NOT IN (SELECT agent_id FROM file_locks)"""
        agents = conn.execute(
            f"DELETE FROM agents WHERE {inactive} AND "
            "(last_heartbeat + CASE WHEN status = 'expired' THEN ttl_seconds ELSE 0 END <= ? "
            f"OR agent_id IN (SELECT agent_id FROM agents WHERE {inactive} "
            "ORDER BY last_heartbeat DESC LIMIT -1 OFFSET ?))",
            (cutoff, settings["max_history_events"]),
        ).rowcount
        unprotected = """agent_id NOT IN (SELECT agent_id FROM agents WHERE status = 'active')
            AND agent_id NOT IN (SELECT agent_id FROM file_locks)"""
        events = conn.execute(
            f"DELETE FROM activity_log WHERE {unprotected} AND "
            "(agent_id NOT IN (SELECT agent_id FROM agents) AND ts <= ? "
            f"OR id IN (SELECT id FROM activity_log WHERE {unprotected} "
            "ORDER BY id DESC LIMIT -1 OFFSET ?))",
            (cutoff, settings["max_history_events"]),
        ).rowcount
        return {"agents_deleted": agents, "events_deleted": events,
                "metrics_deleted": prune_metrics(conn, settings, now)}

    def _commit(self, conn: sqlite3.Connection, *, rewrite: bool = False) -> Dict[str, int]:
        now = time.time()
        self._purge_expired(conn, now)
        removed = self._prune_history(conn, now)
        if rewrite or removed["events_deleted"]:
            self._rewrite_log(conn)
        conn.execute("COMMIT;")
        # Reclaimed pages are reused automatically; shrink sizeable historical bloat.
        reclaim_space(conn)
        return removed

    def cleanup(self) -> Dict[str, int]:
        """Apply retention now, repair the JSONL mirror and compact the database."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            removed = self._commit(conn, rewrite=True)
            reclaim_space(conn, force=True)
            for key, count in self._startup_cleanup.items():
                removed[key] += count
            self._startup_cleanup = dict.fromkeys(removed, 0)
            return removed
        finally:
            conn.close()

    def _append_jsonl(self, ts: float, agent_id: str, event: str, file_path: str, detail: str) -> None:
        record = {
            "ts": _utc_iso(ts),
            "agent_id": agent_id,
            "event": event,
            "file_path": file_path,
            "detail": detail,
        }
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _log_event(
        self,
        conn: sqlite3.Connection,
        agent_id: str,
        event: str,
        file_path: str = "",
        detail: str = "",
        ts: Optional[float] = None,
    ) -> None:
        now = ts or time.time()
        conn.execute(
            "INSERT INTO activity_log (ts, agent_id, event, file_path, detail) VALUES (?, ?, ?, ?, ?)",
            (now, agent_id, event, file_path, detail),
        )
        self._append_jsonl(now, agent_id, event, file_path, detail)

    def normalize_file_path(self, raw_path: str) -> Tuple[str, bool]:
        """Return (normalized_path, is_inside_project)."""
        p = Path(raw_path).expanduser()
        if not p.is_absolute():
            p = (self.project_root / p).resolve()
        else:
            p = p.resolve()
        try:
            rel = p.relative_to(self.project_root)
            return rel.as_posix(), True
        except ValueError:
            return p.as_posix(), False

    def _purge_expired(self, conn: sqlite3.Connection, now: float) -> None:
        expired_locks = conn.execute(
            "SELECT file_path, agent_id FROM file_locks WHERE expires_at < ?",
            (now,),
        ).fetchall()
        if expired_locks:
            conn.execute("DELETE FROM file_locks WHERE expires_at < ?", (now,))
            for row in expired_locks:
                self._log_event(
                    conn,
                    row["agent_id"],
                    "LOCK_EXPIRED",
                    row["file_path"],
                    "Lock TTL expired",
                    ts=now,
                )

        expired_agents = conn.execute(
            "SELECT agent_id FROM agents WHERE status = 'active' AND (last_heartbeat + ttl_seconds) < ?",
            (now,),
        ).fetchall()
        if expired_agents:
            conn.execute(
                "UPDATE agents SET status = 'expired' WHERE status = 'active' AND (last_heartbeat + ttl_seconds) < ?",
                (now,),
            )
            for row in expired_agents:
                self._log_event(
                    conn,
                    row["agent_id"],
                    "AGENT_EXPIRED",
                    "",
                    "Agent heartbeat TTL expired",
                    ts=now,
                )

    def register_agent(
        self,
        agent_id: str,
        *,
        tool: str = "unknown",
        provider: str = "",
        mission: str = "",
        scope_paths: Optional[List[str]] = None,
        ttl_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Register or update an active conversation/agent in the project log."""
        now = time.time()
        ttl = ttl_seconds or self._default_ttl()
        eff_provider = provider or resolve_provider_name(self.resolved_cfg.data, client=tool)
        norm_scopes = [self.normalize_file_path(p)[0] for p in (scope_paths or [])]
        scopes_json = json.dumps(norm_scopes)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            self._purge_expired(conn, now)
            existing = conn.execute(
                "SELECT agent_id, mission, scope_paths, provider FROM agents WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()
            if existing:
                eff_mission = mission or existing["mission"]
                eff_scopes = scopes_json if scope_paths is not None else existing["scope_paths"]
                eff_provider = provider or existing["provider"] or eff_provider
                conn.execute(
                    """
                    UPDATE agents
                    SET tool = ?, provider = ?, mission = ?, scope_paths = ?, status = 'active',
                        last_heartbeat = ?, ttl_seconds = ?
                    WHERE agent_id = ?
                    """,
                    (tool, eff_provider, eff_mission, eff_scopes, now, ttl, agent_id),
                )
            else:
                eff_mission = mission
                conn.execute(
                    """
                    INSERT INTO agents (agent_id, tool, provider, mission, scope_paths, status, started_at, last_heartbeat, ttl_seconds)
                    VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)
                    """,
                    (agent_id, tool, eff_provider, eff_mission, scopes_json, now, now, ttl),
                )
            self._log_event(
                conn,
                agent_id,
                "REGISTER",
                ",".join(norm_scopes),
                f"provider={eff_provider} tool={tool} mission={eff_mission}",
                ts=now,
            )
            self._commit(conn)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        return {
            "agent_id": agent_id,
            "tool": tool,
            "provider": eff_provider,
            "mission": mission,
            "scope_paths": norm_scopes,
            "ttl_seconds": ttl,
        }

    def _check_semantic_compatibility(
        self,
        file_path: str,
        holder: LockHolder,
        req_mission: str,
        req_intent: str,
    ) -> Tuple[Optional[bool], str]:
        """Return (True/False, reason) or (None, reason) if semantic check is disabled/unavailable."""
        if self.semantic_checker is not None:
            compatible, reason = self.semantic_checker(file_path, holder, req_mission, req_intent)
            return compatible, reason

        if not bool(self._coord_cfg().get("semantic_conflict_check", False)):
            return None, "semantic_conflict_check disabled"

        holder_desc = f"mission='{holder.mission}', file_intent='{holder.intent}', region='{holder.region}'"
        req_desc = f"mission='{req_mission}', file_intent='{req_intent}'"
        if not (holder.mission or holder.intent) or not (req_mission or req_intent):
            return None, "insufficient mission/intent details for semantic check"

        prompt = (
            f"Two AI coding agents want to edit the same file '{file_path}' concurrently.\n"
            f"Agent A (current holder): {holder_desc}\n"
            f"Agent B (requester): {req_desc}\n\n"
            "Can they safely edit this file concurrently without contradictory logic or conflicting edits? "
            "Reply on the first line with exactly COMPATIBLE or CONFLICT, followed by a short 1-sentence reason."
        )
        try:
            res = call_with_fallback(
                self.resolved_cfg,
                "conflict_check",
                prompt,
                system_prompt="You are a strict concurrency coordinator. When uncertain, answer CONFLICT.",
                max_tokens=120,
                temperature=0.0,
                caller=self.caller,
            )
            first_line = res.text.strip().splitlines()[0].upper()
            if first_line.startswith("COMPATIBLE"):
                return True, res.text.strip()
            return False, res.text.strip()
        except ProviderUnavailableError as exc:
            return None, f"semantic check unavailable: {exc}"

    def acquire_lock(
        self,
        agent_id: str,
        file_path: str,
        *,
        intent: str = "",
        region: str = "",
        lock_mode: Optional[str] = None,
        mission: str = "",
        tool: str = "unknown",
        provider: str = "",
        ttl_seconds: Optional[int] = None,
        auto_register: bool = True,
    ) -> LockDecision:
        """Attempt to acquire an intent-aware write lock on file_path."""
        norm_path, inside_project = self.normalize_file_path(file_path)
        if not inside_project:
            return LockDecision(
                allowed=True,
                file_path=norm_path,
                reason="File is outside project root; project coordination skipped.",
            )

        mode = (lock_mode or self._default_lock_mode()).strip().lower()
        if mode not in ("exclusive", "shared_intent"):
            mode = "shared_intent"

        now = time.time()
        ttl = ttl_seconds or self._default_ttl()
        expires_at = now + ttl

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            self._purge_expired(conn, now)

            if auto_register:
                eff_provider = provider or resolve_provider_name(self.resolved_cfg.data, client=tool)
                existing_agent = conn.execute(
                    "SELECT mission, provider FROM agents WHERE agent_id = ?",
                    (agent_id,),
                ).fetchone()
                if existing_agent is None:
                    conn.execute(
                        """
                        INSERT INTO agents (agent_id, tool, provider, mission, scope_paths, status, started_at, last_heartbeat, ttl_seconds)
                        VALUES (?, ?, ?, ?, '[]', 'active', ?, ?, ?)
                        """,
                        (agent_id, tool, eff_provider, mission, now, now, ttl),
                    )
                    self._log_event(
                        conn,
                        agent_id,
                        "REGISTER",
                        norm_path,
                        f"auto-registered provider={eff_provider} tool={tool} mission={mission}",
                        ts=now,
                    )
                else:
                    eff_mission = mission or existing_agent["mission"]
                    eff_provider = provider or existing_agent["provider"] or eff_provider
                    conn.execute(
                        "UPDATE agents SET status = 'active', last_heartbeat = ?, mission = ?, provider = ? WHERE agent_id = ?",
                        (now, eff_mission, eff_provider, agent_id),
                    )
                    mission = eff_mission

            rows = conn.execute(
                """
                SELECT l.file_path, l.agent_id, l.lock_mode, l.intent, l.region,
                       l.acquired_at, l.expires_at, a.tool, a.mission
                FROM file_locks l
                LEFT JOIN agents a ON a.agent_id = l.agent_id
                WHERE l.file_path = ? AND l.agent_id != ?
                """,
                (norm_path, agent_id),
            ).fetchall()

            conflicts: List[LockHolder] = []
            used_semantic = False
            compat_reasons: List[str] = []

            for r in rows:
                holder = LockHolder(
                    agent_id=r["agent_id"],
                    tool=r["tool"] or "unknown",
                    mission=r["mission"] or "",
                    intent=r["intent"] or "",
                    region=r["region"] or "",
                    lock_mode=r["lock_mode"] or "shared_intent",
                    acquired_at=float(r["acquired_at"]),
                    expires_at=float(r["expires_at"]),
                )
                if holder.lock_mode == "exclusive" or mode == "exclusive":
                    conflicts.append(holder)
                    continue
                if _regions_disjoint(holder.region, region):
                    compat_reasons.append(
                        f"disjoint regions ({holder.region!r} vs {region!r}) with {holder.agent_id}"
                    )
                    continue

                sem_ok, sem_reason = self._check_semantic_compatibility(
                    norm_path, holder, mission, intent
                )
                if sem_ok is True:
                    used_semantic = True
                    compat_reasons.append(f"semantic check with {holder.agent_id}: {sem_reason}")
                    continue
                if sem_ok is False:
                    used_semantic = True
                conflicts.append(holder)

            if conflicts:
                conflict_summary = "; ".join(
                    f"{c.agent_id} ({c.tool}, mode={c.lock_mode}, region={c.region or '*'}, "
                    f"mission={c.mission or c.intent or 'unspecified'})"
                    for c in conflicts
                )
                self._log_event(
                    conn,
                    agent_id,
                    "CONFLICT_DETECTED",
                    norm_path,
                    f"Blocked by: {conflict_summary}",
                    ts=now,
                )
                self._commit(conn)
                return LockDecision(
                    allowed=False,
                    file_path=norm_path,
                    mode=mode,
                    conflicts=conflicts,
                    used_semantic_check=used_semantic,
                    reason=(
                        f"File '{norm_path}' is currently locked by another active conversation: "
                        f"{conflict_summary}. Wait until they release it or declare disjoint regions."
                    ),
                )

            conn.execute(
                """
                INSERT INTO file_locks (file_path, agent_id, lock_mode, intent, region, acquired_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_path, agent_id) DO UPDATE SET
                    lock_mode = excluded.lock_mode,
                    intent = CASE WHEN excluded.intent != '' THEN excluded.intent ELSE file_locks.intent END,
                    region = CASE WHEN excluded.region != '' THEN excluded.region ELSE file_locks.region END,
                    expires_at = excluded.expires_at
                """,
                (norm_path, agent_id, mode, intent, region, now, expires_at),
            )
            detail = f"mode={mode} region={region or '*'} intent={intent}"
            if compat_reasons:
                detail += " | concurrent_ok: " + "; ".join(compat_reasons)
            self._log_event(conn, agent_id, "LOCK_ACQUIRE", norm_path, detail, ts=now)
            self._commit(conn)
            return LockDecision(
                allowed=True,
                file_path=norm_path,
                mode=mode,
                used_semantic_check=used_semantic,
                reason="; ".join(compat_reasons) if compat_reasons else "Lock acquired.",
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def wait_for_lock(
        self,
        agent_id: str,
        file_path: str,
        *,
        timeout_seconds: float = 60.0,
        poll_interval: float = 1.0,
        intent: str = "",
        region: str = "",
        lock_mode: Optional[str] = None,
        mission: str = "",
        tool: str = "unknown",
    ) -> LockDecision:
        """Poll acquire_lock until granted or timeout_seconds elapses."""
        deadline = time.time() + max(0.0, timeout_seconds)
        logged_wait = False
        while True:
            decision = self.acquire_lock(
                agent_id,
                file_path,
                intent=intent,
                region=region,
                lock_mode=lock_mode,
                mission=mission,
                tool=tool,
            )
            if decision.allowed or time.time() >= deadline:
                return decision
            if not logged_wait:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    self._log_event(conn, agent_id, "WAIT", decision.file_path, decision.reason)
                    self._commit(conn)
                finally:
                    conn.close()
                logged_wait = True
            time.sleep(min(poll_interval, max(0.05, deadline - time.time())))

    def record_edit(self, agent_id: str, file_path: str, detail: str = "") -> None:
        """Record a completed edit and refresh heartbeat."""
        norm_path, inside_project = self.normalize_file_path(file_path)
        if not inside_project:
            return
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "UPDATE agents SET last_heartbeat = ? WHERE agent_id = ?",
                (now, agent_id),
            )
            self._log_event(conn, agent_id, "FILE_EDITED", norm_path, detail, ts=now)
            self._commit(conn)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def release_locks(self, agent_id: str, file_path: Optional[str] = None) -> int:
        """Release one file lock or all locks held by agent_id."""
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if file_path is not None:
                norm_path, _ = self.normalize_file_path(file_path)
                cur = conn.execute(
                    "DELETE FROM file_locks WHERE agent_id = ? AND file_path = ?",
                    (agent_id, norm_path),
                )
                count = cur.rowcount
                if count:
                    self._log_event(conn, agent_id, "LOCK_RELEASE", norm_path, "Released", ts=now)
            else:
                rows = conn.execute(
                    "SELECT file_path FROM file_locks WHERE agent_id = ?",
                    (agent_id,),
                ).fetchall()
                cur = conn.execute("DELETE FROM file_locks WHERE agent_id = ?", (agent_id,))
                count = cur.rowcount
                for r in rows:
                    self._log_event(conn, agent_id, "LOCK_RELEASE", r["file_path"], "Released all", ts=now)
            self._commit(conn)
            return count
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def complete_agent(self, agent_id: str) -> int:
        """Mark agent as completed and release all of its locks."""
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute("DELETE FROM file_locks WHERE agent_id = ?", (agent_id,))
            released = cur.rowcount
            conn.execute(
                "UPDATE agents SET status = 'completed', last_heartbeat = ? WHERE agent_id = ?",
                (now, agent_id),
            )
            self._log_event(
                conn,
                agent_id,
                "COMPLETE",
                "",
                f"released_locks={released}",
                ts=now,
            )
            self._commit(conn)
            return released
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    def get_status(self, log_limit: int = 20) -> Dict[str, Any]:
        """Return active/recent agents, active locks, and recent log entries."""
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            self._purge_expired(conn, now)
            self._commit(conn)

            agents = [
                {
                    "agent_id": r["agent_id"],
                    "tool": r["tool"],
                    "provider": r["provider"],
                    "mission": r["mission"],
                    "scope_paths": json.loads(r["scope_paths"] or "[]"),
                    "status": r["status"],
                    "started_at": _utc_iso(r["started_at"]),
                    "last_heartbeat": _utc_iso(r["last_heartbeat"]),
                }
                for r in conn.execute(
                    "SELECT * FROM agents WHERE status = 'active' ORDER BY last_heartbeat DESC"
                ).fetchall()
            ]
            locks = [
                {
                    "file_path": r["file_path"],
                    "agent_id": r["agent_id"],
                    "lock_mode": r["lock_mode"],
                    "intent": r["intent"],
                    "region": r["region"],
                    "acquired_at": _utc_iso(r["acquired_at"]),
                    "expires_at": _utc_iso(r["expires_at"]),
                }
                for r in conn.execute("SELECT * FROM file_locks ORDER BY acquired_at ASC").fetchall()
            ]
            logs = [
                {
                    "ts": _utc_iso(r["ts"]),
                    "agent_id": r["agent_id"],
                    "event": r["event"],
                    "file_path": r["file_path"],
                    "detail": r["detail"],
                }
                for r in conn.execute(
                    "SELECT * FROM activity_log ORDER BY id DESC LIMIT ?", (log_limit,)
                ).fetchall()
            ]
            logs.reverse()
            return {
                "project_root": str(self.project_root),
                "active_agents": agents,
                "active_locks": locks,
                "recent_logs": logs,
            }
        finally:
            conn.close()
