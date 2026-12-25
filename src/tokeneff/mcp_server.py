"""Zero-dependency JSON-RPC 2.0 stdio MCP server for tokeneff."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from tokeneff import __version__
from tokeneff.compressor import run_and_summarize, summarize_text
from tokeneff.config import ResolvedConfig, find_project_root, load_config, resolve_provider_name
from tokeneff.coord import Coordinator
from tokeneff.metrics import get_stats, get_traces
from tokeneff.router import CallerFn, resolve_candidates, resolve_tier

TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "name": "tokeneff_traces",
        "description": "Inspect recent performance traces: timings, fallback errors, and reported usage; no prompt/output content.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string"},
                "global_scope": {"type": "boolean"},
                "days": {"type": "integer"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
            },
        },
    },
    {
        "name": "tokeneff_route_resolve",
        "description": (
            "Resolve the active tokeneff config scope (project vs global), provider entry point, "
            "backend priority (cli vs api), subagent hints, and ordered fallback model list "
            "for a task (read_logs, read_tests, architecture_plan) or tier (small, coding, reasoning)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_or_tier": {"type": "string", "description": "Task name or tier (small, coding, reasoning)."},
                "provider": {"type": "string", "description": "Provider key (e.g. gemini, anthropic, openai, ollama)."},
                "client": {"type": "string", "description": "Client name if provider not given (e.g. claude-code, codex, antigravity)."},
                "cwd": {"type": "string", "description": "Optional working directory for project config lookup."},
            },
            "required": ["task_or_tier"],
        },
    },
    {
        "name": "tokeneff_summarize",
        "description": (
            "Execute a shell command OR read a log/file OR take raw text, compress noise, "
            "and summarize it using the calling provider's small-model chain (local CLI subscription "
            "first, HTTP API fallback) so reasoning models only receive concise facts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run and summarize (e.g. 'pytest')."},
                "file_path": {"type": "string", "description": "Path to a log/file to read and summarize."},
                "text": {"type": "string", "description": "Raw text to compress and summarize."},
                "task": {"type": "string", "description": "Routing task name (default: read_logs or read_tests)."},
                "focus": {"type": "string", "description": "What specific signal/error to extract."},
                "force_llm": {"type": "boolean", "description": "Override the small-input local fast path."},
                "provider": {"type": "string", "description": "Provider entry point (gemini, anthropic, openai, ...)."},
                "client": {"type": "string", "description": "Client name to map to a provider."},
                "cwd": {"type": "string", "description": "Working directory for command/file resolution."},
            },
        },
    },
    {
        "name": "tokeneff_coord_register",
        "description": (
            "Register this conversation/agent in the project coordination log with its "
            "provider, mission, and planned files so parallel conversations across any tool can coordinate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string", "description": "Unique conversation/session ID."},
                "mission": {"type": "string", "description": "Short summary of what this agent is doing."},
                "tool": {"type": "string", "description": "Client name (antigravity, claude, codex, gemini, cursor)."},
                "provider": {"type": "string", "description": "Provider name (gemini, anthropic, openai, ...)."},
                "scope_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of files or folders this agent expects to touch.",
                },
                "cwd": {"type": "string", "description": "Project working directory."},
            },
            "required": ["agent_id", "mission"],
        },
    },
    {
        "name": "tokeneff_coord_acquire",
        "description": (
            "Request an intent-aware write lock on a file before editing. Succeeds if free "
            "or compatible (disjoint regions / non-contradictory intent); denies with conflict "
            "details if another active conversation holds a conflicting lock."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "file_path": {"type": "string"},
                "intent": {"type": "string", "description": "What change will be made to this file."},
                "region": {"type": "string", "description": "Optional symbol name or line range (e.g. '10-45')."},
                "lock_mode": {"type": "string", "enum": ["shared_intent", "exclusive"]},
                "mission": {"type": "string"},
                "tool": {"type": "string"},
                "provider": {"type": "string"},
                "cwd": {"type": "string"},
            },
            "required": ["agent_id", "file_path"],
        },
    },
    {
        "name": "tokeneff_coord_release",
        "description": "Release one or all file locks held by an agent, or mark the agent completed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "file_path": {"type": "string", "description": "Optional single file path; omit to release all."},
                "complete": {"type": "boolean", "description": "If true, mark agent status as completed."},
                "cwd": {"type": "string"},
            },
            "required": ["agent_id"],
        },
    },
    {
        "name": "tokeneff_coord_status",
        "description": "Inspect active agents, current file locks, and recent coordination log events.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "log_limit": {"type": "integer", "description": "Number of recent log events to return."},
                "cwd": {"type": "string"},
            },
        },
    },
    {
        "name": "tokeneff_stats",
        "description": (
            "Return token-efficiency and coordination metrics (estimated tokens saved, "
            "small-model offloads, reduction %, and conflicts prevented) for the project or globally."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "global_scope": {"type": "boolean", "description": "If true, aggregate across all projects."},
                "days": {"type": "integer", "description": "Limit stats to the last N days."},
                "cwd": {"type": "string"},
            },
        },
    },
]


def dispatch_tool_call(
    name: str,
    args: Dict[str, Any],
    *,
    caller: Optional[CallerFn] = None,
) -> Dict[str, Any]:
    """Execute a tokeneff MCP tool and return a JSON-serializable result dict."""
    cwd = Path(str(args.get("cwd") or Path.cwd())).expanduser().resolve()
    resolved_cfg: ResolvedConfig = load_config(cwd)
    project_root = resolved_cfg.project_root or find_project_root(cwd) or cwd

    if name == "tokeneff_route_resolve":
        task_or_tier = str(args["task_or_tier"])
        provider_arg = args.get("provider")
        client_arg = args.get("client")
        provider_name = resolve_provider_name(
            resolved_cfg.data, provider=provider_arg, client=client_arg
        )
        tier = resolve_tier(resolved_cfg.data, task_or_tier)
        cands = resolve_candidates(
            resolved_cfg.data,
            task_or_tier,
            provider_override=provider_arg,
            client_override=client_arg,
        )
        p_cfg = (resolved_cfg.data.get("providers") or {}).get(provider_name) or {}
        return {
            "scope": resolved_cfg.source_scope,
            "project_config": str(resolved_cfg.project_config_path) if resolved_cfg.project_config_path else None,
            "global_config": str(resolved_cfg.global_config_path),
            "provider": provider_name,
            "configured_providers": list((resolved_cfg.data.get("providers") or {}).keys()),
            "backend_priority": p_cfg.get("backend_priority") or ["cli", "api"],
            "subagent_hints": p_cfg.get("subagent_hints") or {},
            "resolved_tier": tier,
            "candidates": [
                {"provider": c.provider, "backend": c.backend, "kind": c.kind, "model": c.model}
                for c in cands
            ],
        }

    if name == "tokeneff_summarize":
        focus = str(args.get("focus") or "")
        provider_arg = args.get("provider")
        client_arg = args.get("client")
        if args.get("command"):
            cmd = str(args["command"])
            task = str(args.get("task") or "read_tests")
            code, res = run_and_summarize(
                resolved_cfg,
                cmd,
                cwd=cwd,
                task=task,
                focus=focus,
                force_llm=bool(args.get("force_llm", False)),
                provider_override=provider_arg,
                client_override=client_arg,
                caller=caller,
            )
            return {
                "exit_code": code,
                "used_llm": res.used_llm,
                "provider": res.provider,
                "backend": res.backend,
                "model": res.model,
                "tier": res.tier,
                "raw_chars": res.raw_chars,
                "returned_chars": res.returned_chars,
                "fallback_note": res.fallback_note,
                "trace_id": res.performance.get("trace_id"),
                "summary": res.summary,
            }
        if args.get("file_path"):
            fp = Path(str(args["file_path"])).expanduser()
            if not fp.is_absolute():
                fp = (cwd / fp).resolve()
            content = fp.read_text(encoding="utf-8", errors="replace")
            task = str(args.get("task") or "summarize_files")
            res = summarize_text(
                resolved_cfg,
                content,
                task=task,
                focus=focus,
                force_llm=bool(args.get("force_llm", False)),
                provider_override=provider_arg,
                client_override=client_arg,
                project_root=project_root,
                caller=caller,
            )
            return {
                "file_path": str(fp),
                "used_llm": res.used_llm,
                "provider": res.provider,
                "backend": res.backend,
                "model": res.model,
                "tier": res.tier,
                "raw_chars": res.raw_chars,
                "returned_chars": res.returned_chars,
                "fallback_note": res.fallback_note,
                "trace_id": res.performance.get("trace_id"),
                "summary": res.summary,
            }
        raw_text = str(args.get("text") or "")
        task = str(args.get("task") or "read_logs")
        res = summarize_text(
            resolved_cfg,
            raw_text,
            task=task,
            focus=focus,
            force_llm=bool(args.get("force_llm", False)),
            provider_override=provider_arg,
            client_override=client_arg,
            project_root=project_root,
            caller=caller,
        )
        return {
            "used_llm": res.used_llm,
            "provider": res.provider,
            "backend": res.backend,
            "model": res.model,
            "tier": res.tier,
            "raw_chars": res.raw_chars,
            "returned_chars": res.returned_chars,
            "fallback_note": res.fallback_note,
            "trace_id": res.performance.get("trace_id"),
            "summary": res.summary,
        }

    if name == "tokeneff_traces":
        return get_traces(project_root, global_scope=bool(args.get("global_scope", False)),
                          days=args.get("days"), limit=int(args.get("limit", 20)))

    if name == "tokeneff_stats":
        return get_stats(
            project_root,
            global_scope=bool(args.get("global_scope", False)),
            days=args.get("days"),
        )

    coord = Coordinator(project_root, resolved_cfg=resolved_cfg, caller=caller)

    if name == "tokeneff_coord_register":
        return coord.register_agent(
            str(args["agent_id"]),
            tool=str(args.get("tool") or "mcp"),
            provider=str(args.get("provider") or ""),
            mission=str(args.get("mission") or ""),
            scope_paths=args.get("scope_paths"),
        )

    if name == "tokeneff_coord_acquire":
        dec = coord.acquire_lock(
            str(args["agent_id"]),
            str(args["file_path"]),
            intent=str(args.get("intent") or ""),
            region=str(args.get("region") or ""),
            lock_mode=args.get("lock_mode"),
            mission=str(args.get("mission") or ""),
            tool=str(args.get("tool") or "mcp"),
            provider=str(args.get("provider") or ""),
        )
        return {
            "allowed": dec.allowed,
            "file_path": dec.file_path,
            "mode": dec.mode,
            "reason": dec.reason,
            "used_semantic_check": dec.used_semantic_check,
            "conflicts": [
                {
                    "agent_id": c.agent_id,
                    "tool": c.tool,
                    "mission": c.mission,
                    "intent": c.intent,
                    "region": c.region,
                    "lock_mode": c.lock_mode,
                }
                for c in dec.conflicts
            ],
        }

    if name == "tokeneff_coord_release":
        agent_id = str(args["agent_id"])
        if args.get("complete"):
            released = coord.complete_agent(agent_id)
            return {"agent_id": agent_id, "completed": True, "released_locks": released}
        released = coord.release_locks(agent_id, file_path=args.get("file_path"))
        return {"agent_id": agent_id, "completed": False, "released_locks": released}

    if name == "tokeneff_coord_status":
        limit = int(args.get("log_limit") or 20)
        return coord.get_status(log_limit=limit)

    raise KeyError(f"Unknown tool: {name}")


def handle_jsonrpc(
    request: Dict[str, Any],
    *,
    caller: Optional[CallerFn] = None,
) -> Optional[Dict[str, Any]]:
    """Handle a single JSON-RPC 2.0 MCP message. Returns None for notifications."""
    method = request.get("method")
    req_id = request.get("id")
    params = request.get("params") or {}

    if req_id is None:
        return None

    if method == "initialize":
        proto = params.get("protocolVersion") or "2024-11-05"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "tokeneff", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": TOOLS_SPEC},
        }

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        try:
            payload = dispatch_tool_call(tool_name, tool_args, caller=caller)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}
                    ],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> int:
    """Run the MCP JSON-RPC 2.0 server over stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        resp = handle_jsonrpc(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
