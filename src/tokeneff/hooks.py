"""Native lifecycle hook protocols for supported coding hosts."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

from tokeneff.config import ResolvedConfig, find_project_root, load_config, resolve_provider_name
from tokeneff.coord import Coordinator
from tokeneff.router import resolve_candidates


def _extract_agent_id(payload: Dict[str, Any]) -> str:
    for key in ("conversation_id", "conversationId", "session_id", "sessionId", "agent_id"):
        val = str(payload.get(key) or "").strip()
        if val:
            return val
    return ""


def _extract_cwd(payload: Dict[str, Any]) -> Path:
    cwd = str(payload.get("cwd") or "").strip()
    if cwd:
        return Path(cwd).expanduser().resolve()
    ws = payload.get("workspace_roots") or payload.get("workspacePaths")
    if isinstance(ws, list) and ws:
        return Path(str(ws[0])).expanduser().resolve()
    return Path.cwd().resolve()


def _extract_tool_name(payload: Dict[str, Any]) -> str:
    tc = payload.get("toolCall")
    if isinstance(tc, dict) and tc.get("name"):
        return str(tc["name"])
    return str(payload.get("tool_name") or payload.get("toolName") or "")


def _extract_tool_args(payload: Dict[str, Any]) -> Dict[str, Any]:
    tc = payload.get("toolCall")
    if isinstance(tc, dict) and isinstance(tc.get("args"), dict):
        return tc["args"]
    ti = payload.get("tool_input") or payload.get("toolInput")
    if isinstance(ti, dict):
        return ti
    return {}


def _extract_file_paths(args: Dict[str, Any], tool_name: str = "") -> List[str]:
    paths: List[str] = []
    for key in ("Path", "TargetFile", "file_path", "filePath", "path", "target_file", "filename"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    for key in ("paths", "file_paths", "TargetFiles", "files"):
        val = args.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    paths.append(item.strip())
    # Codex sends the apply_patch text as tool_input.command. Headers are the
    # only paths to lock; never infer file writes by parsing arbitrary shell code.
    if tool_name == "apply_patch":
        patch = args.get("command") or args.get("patch") or args.get("input")
        if isinstance(patch, str) and patch.startswith("*** Begin Patch"):
            for line in patch.splitlines():
                if line == "*** End Patch":
                    break
                for prefix in ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: "):
                    if line.startswith(prefix):
                        path = line[len(prefix):].strip()
                        if path:
                            paths.append(path)
    return list(dict.fromkeys(paths))


def _allow_response(event_norm: str, client_norm: str) -> Dict[str, Any]:
    if event_norm in ("pretooluse", "pre_tool_use", "beforetool", "before_tool"):
        if client_norm in ("claude", "codex"):
            # No coordination objection. Let the host's normal permission policy
            # and other hooks decide whether this operation may proceed.
            return {}
        if client_norm == "cursor":
            return {"permission": "allow"}
        return {"decision": "allow"}
    return {}


def _deny_response(client: str, reason: str) -> Dict[str, Any]:
    if client in ("claude", "codex"):
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}
    if client == "cursor":
        return {"permission": "deny", "user_message": reason, "agent_message": reason}
    return {"decision": "deny", "reason": reason}


def _build_session_banner(
    resolved_cfg: ResolvedConfig,
    coord: Coordinator,
    agent_id: str,
    provider: str,
) -> str:
    cfg = resolved_cfg.data
    small_cands = resolve_candidates(
        cfg, "small", provider_override=provider, allow_provider_fallback=False
    )
    # Deduplicate model names across cli/api backends for display
    seen_models: List[str] = []
    for c in small_cands:
        if c.model not in seen_models:
            seen_models.append(c.model)
    small_models = ", ".join(seen_models) or "none"

    p_cfg = (cfg.get("providers") or {}).get(provider) or {}
    backends = ",".join(p_cfg.get("backend_priority") or ["cli", "api"])
    hint = ((p_cfg.get("subagent_hints") or {}).get("small") or "").strip()

    status = coord.get_status(log_limit=5)
    peers = [a for a in status["active_agents"] if a["agent_id"] != agent_id]
    peer_locks = [lock for lock in status["active_locks"] if lock["agent_id"] != agent_id]

    lines = [
        f"[tokeneff] scope={resolved_cfg.source_scope} provider={provider} backends=[{backends}] small=[{small_models}]",
        hint or "Token Efficiency: Delegate raw log/test reading to tokeneff_summarize or your small subagent.",
    ]
    if peers or peer_locks:
        lines.append("Active peer conversations in this project:")
        for p in peers[:5]:
            prov_label = f"{p.get('provider') or '?'}/{p['tool']}"
            lines.append(f"  - {p['agent_id']} ({prov_label}): {p['mission'] or '(no mission declared)'}")
        for lk in peer_locks[:8]:
            lines.append(
                f"  - LOCK {lk['file_path']} held by {lk['agent_id']} "
                f"(mode={lk['lock_mode']}, region={lk['region'] or '*'}, intent={lk['intent'] or '-'})"
            )
        lines.append("Coordinate via tokeneff_coord_register / tokeneff_coord_status before editing shared files.")
    return "\n".join(lines)


def handle_hook(
    event: str,
    payload: Dict[str, Any],
    *,
    client: str = "antigravity",
) -> Dict[str, Any]:
    """Process a hook event payload and return the client-appropriate JSON response."""
    event_norm = event.strip().lower()
    client_norm = client.strip().lower()

    # Never recursively coordinate or lock inside a tokeneff-spawned CLI summarizer child
    if os.environ.get("TOKENEFF_CHILD") == "1":
        return _allow_response(event_norm, client_norm)

    # Never share locks across unrelated requests lacking a session identity.
    agent_id = _extract_agent_id(payload)
    if not agent_id:
        return _allow_response(event_norm, client_norm)

    cwd = _extract_cwd(payload)
    resolved_cfg = load_config(cwd)
    project_root = resolved_cfg.project_root or find_project_root(cwd) or cwd
    provider = resolve_provider_name(
        resolved_cfg.data,
        provider=os.environ.get("TOKENEFF_PROVIDER") or None,
        client=client_norm,
    )

    coord_cfg = resolved_cfg.data.get("coordination") or {}
    if not bool(coord_cfg.get("enabled", True)):
        return _allow_response(event_norm, client_norm)

    coord = Coordinator(project_root, resolved_cfg=resolved_cfg)
    mission = str(payload.get("lastUserInput") or payload.get("prompt") or "").strip()[:300]

    if event_norm in ("sessionstart", "session_start"):
        coord.register_agent(agent_id, tool=client_norm, provider=provider, mission=mission)
        banner = _build_session_banner(resolved_cfg, coord, agent_id, provider)
        if client_norm in ("claude", "codex"):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": banner,
                }
            }
        if client_norm == "cursor":
            return {"additional_context": banner}
        if client_norm == "gemini":
            return {
                "systemMessage": banner,
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": banner,
                },
            }
        return {"injectSteps": [{"systemMessage": {"systemMessage": banner}}]}

    if event_norm in ("pretooluse", "pre_tool_use", "beforetool", "before_tool"):
        args = _extract_tool_args(payload)
        tool_name = _extract_tool_name(payload)
        paths = _extract_file_paths(args, tool_name)
        if not paths:
            return _allow_response(event_norm, client_norm)

        for p in paths:
            # Host paths are relative to the tool's cwd, which can be a project
            # subdirectory rather than the coordination database root.
            file_path = str((cwd / p).resolve())
            decision = coord.acquire_lock(
                agent_id,
                file_path,
                intent=f"tool={tool_name}",
                mission=mission,
                tool=client_norm,
                provider=provider,
            )
            if not decision.allowed:
                return _deny_response(client_norm, decision.reason)

        return _allow_response(event_norm, client_norm)

    if event_norm in ("posttooluse", "post_tool_use", "aftertool", "after_tool"):
        args = _extract_tool_args(payload)
        tool_name = _extract_tool_name(payload)
        for p in _extract_file_paths(args, tool_name):
            coord.record_edit(agent_id, str((cwd / p).resolve()), detail=f"tool={tool_name}")
        return {}

    if event_norm in ("stop", "sessionend", "session_end"):
        if bool(coord_cfg.get("release_on_stop", True)):
            coord.release_locks(agent_id)
        return {}

    return {}


def run_hook_stdio(event: str, client: str = "antigravity") -> int:
    """Read hook JSON from stdin, process, and write response JSON to stdout."""
    raw = sys.stdin.read().strip()
    payload: Dict[str, Any] = {}
    if raw:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                payload = loaded
        except json.JSONDecodeError:
            payload = {}

    response = handle_hook(event, payload, client=client)
    sys.stdout.write(json.dumps(response) + "\n")
    sys.stdout.flush()
    return 0
