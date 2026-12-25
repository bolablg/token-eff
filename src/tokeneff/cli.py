"""Command-line interface for tokeneff."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import List, Optional

from tokeneff import __version__
from tokeneff.compressor import run_and_summarize, summarize_text
from tokeneff.config import find_project_root, get_global_home, load_config, resolve_provider_name
from tokeneff.coord import Coordinator
from tokeneff.hooks import run_hook_stdio
from tokeneff.mcp_server import serve_stdio
from tokeneff.metrics import get_stats, get_traces, reset_stats
from tokeneff.router import resolve_candidates, resolve_tier
from tokeneff.retention import cleanup_metrics, policy
from tokeneff.scaffold import ALL_CLIENTS, init_project, setup_global, sync_docs


def _coord_for_cwd(cwd: Optional[str] = None) -> Coordinator:
    base = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    cfg = load_config(base)
    root = cfg.project_root or find_project_root(base) or base
    return Coordinator(root, resolved_cfg=cfg)


def _parse_csv(val: Optional[str]) -> Optional[List[str]]:
    if not val:
        return None
    items = [x.strip() for x in val.split(",") if x.strip()]
    return items or None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tokeneff",
        description="Provider-keyed, CLI-first token-efficient model routing & cross-conversation coordination.",
    )
    parser.add_argument("--version", action="version", version=f"tokeneff {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # setup-global
    p_sg = sub.add_parser(
        "setup-global",
        help="Create computer-level ~/.tokeneff/tokeneff.md and global integrations for all supported tools.",
    )
    p_sg.add_argument("--providers", help="Comma-separated providers to include (e.g. gemini,codex,claude).")
    p_sg.add_argument("--default-provider", help="Fallback provider when neither --provider nor --client is passed.")
    p_sg.add_argument(
        "--clients",
        default=",".join(ALL_CLIENTS),
        help=f"Comma-separated global tool integrations to install (default: {','.join(ALL_CLIENTS)}).",
    )
    p_sg.add_argument(
        "--no-plugins",
        action="store_true",
        help="Only create ~/.tokeneff/tokeneff.md without installing tool plugins/configs.",
    )
    p_sg.add_argument(
        "--install-antigravity",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    p_sg.add_argument("--force", action="store_true", help="Overwrite existing tokeneff.md.")

    # init
    p_init = sub.add_parser("init", help="Initialize tokeneff in a project directory.")
    p_init.add_argument("path", nargs="?", default=".", help="Project root directory (default: current dir).")
    p_init.add_argument(
        "--use-global",
        action="store_true",
        help="Do not create project tokeneff.md so global desktop config applies by default.",
    )
    p_init.add_argument("--providers", help="Comma-separated providers to include (e.g. gemini or gemini,codex,claude).")
    p_init.add_argument("--default-provider", help="Fallback provider when neither --provider nor --client is passed.")
    p_init.add_argument(
        "--clients",
        default=",".join(ALL_CLIENTS),
        help=f"Comma-separated adapters to scaffold (default: {','.join(ALL_CLIENTS)}).",
    )
    p_init.add_argument("--force", action="store_true", help="Overwrite existing generated files.")

    # sync-docs
    p_sync = sub.add_parser("sync-docs", help="Regenerate AGENTS.md, CLAUDE.md, and SKILL.md from config.")
    p_sync.add_argument("path", nargs="?", default=".", help="Project root directory (default: current dir).")

    # config
    p_cfg = sub.add_parser("config", help="Inspect effective resolved configuration.")
    p_cfg_sub = p_cfg.add_subparsers(dest="config_cmd", required=True)
    p_cfg_show = p_cfg_sub.add_parser("show", help="Show active scope and resolved config JSON.")
    p_cfg_show.add_argument("--cwd", help="Directory to resolve config from.")

    # route
    p_route = sub.add_parser("route", help="Resolve model fallback chain for a provider + task/tier.")
    p_route.add_argument("task_or_tier", help="Task (read_logs, read_tests, ...) or tier (small, coding, reasoning).")
    p_route.add_argument("--provider", help="Provider entry point (gemini, anthropic, openai, ollama, ...).")
    p_route.add_argument("--client", help="Client name to map to a provider (claude, codex, antigravity).")
    p_route.add_argument("--cross-provider", action="store_true", help="Allow cross-provider fallback.")
    p_route.add_argument("--cwd", help="Directory to resolve config from.")
    p_route.add_argument("--json", action="store_true", dest="as_json", help="Output JSON.")

    # run
    p_run = sub.add_parser("run", help="Run a shell command and summarize output with the small model.")
    p_run.add_argument("--task", default="read_tests", help="Task routing key (default: read_tests).")
    p_run.add_argument("--focus", default="", help="Specific error or metric to extract.")
    p_run.add_argument("--provider", help="Provider entry point (gemini, anthropic, openai, ...).")
    p_run.add_argument("--client", help="Client name to map to a provider.")
    p_run.add_argument("--force-llm", action="store_true", help="Call small model even on short output.")
    p_run.add_argument("--cwd", help="Working directory.")
    p_run.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute.")

    # summarize
    p_sum = sub.add_parser("summarize", help="Summarize a file/log or stdin using the small model.")
    p_sum.add_argument("--file", help="Path to file/log to summarize.")
    p_sum.add_argument("--stdin", action="store_true", help="Read input text from stdin.")
    p_sum.add_argument("--task", default="read_logs", help="Task routing key (default: read_logs).")
    p_sum.add_argument("--focus", default="", help="Specific signal to extract.")
    p_sum.add_argument("--provider", help="Provider entry point (gemini, anthropic, openai, ...).")
    p_sum.add_argument("--client", help="Client name to map to a provider.")
    p_sum.add_argument("--force-llm", action="store_true", help="Call small model even on short input.")
    p_sum.add_argument("--cwd", help="Directory to resolve config from.")

    # coord
    p_coord = sub.add_parser("coord", help="Cross-conversation agent registry & file locks.")
    c_sub = p_coord.add_subparsers(dest="coord_cmd", required=True)

    c_reg = c_sub.add_parser("register", help="Register an agent/conversation mission.")
    c_reg.add_argument("--agent", required=True, help="Unique agent/conversation ID.")
    c_reg.add_argument("--mission", required=True, help="Short description of current task.")
    c_reg.add_argument("--tool", default="cli", help="Client name (antigravity, claude, codex, cli).")
    c_reg.add_argument("--provider", default="", help="Provider name (gemini, anthropic, openai, ...).")
    c_reg.add_argument("--scope", action="append", default=[], help="Planned file or directory (repeatable).")
    c_reg.add_argument("--cwd", help="Project directory.")

    c_acq = c_sub.add_parser("acquire", help="Acquire an intent-aware lock on a file.")
    c_acq.add_argument("--agent", required=True)
    c_acq.add_argument("--file", required=True)
    c_acq.add_argument("--intent", default="")
    c_acq.add_argument("--region", default="")
    c_acq.add_argument("--mode", choices=["shared_intent", "exclusive"], default=None)
    c_acq.add_argument("--mission", default="")
    c_acq.add_argument("--tool", default="cli")
    c_acq.add_argument("--provider", default="")
    c_acq.add_argument("--cwd", help="Project directory.")

    c_wait = c_sub.add_parser("wait", help="Wait until a file lock can be acquired.")
    c_wait.add_argument("--agent", required=True)
    c_wait.add_argument("--file", required=True)
    c_wait.add_argument("--timeout", type=float, default=60.0)
    c_wait.add_argument("--poll", type=float, default=1.0)
    c_wait.add_argument("--intent", default="")
    c_wait.add_argument("--region", default="")
    c_wait.add_argument("--mode", choices=["shared_intent", "exclusive"], default=None)
    c_wait.add_argument("--mission", default="")
    c_wait.add_argument("--tool", default="cli")
    c_wait.add_argument("--cwd", help="Project directory.")

    c_rel = c_sub.add_parser("release", help="Release one or all locks held by an agent.")
    c_rel.add_argument("--agent", required=True)
    c_rel.add_argument("--file", default=None)
    c_rel.add_argument("--cwd", help="Project directory.")

    c_comp = c_sub.add_parser("complete", help="Mark an agent completed and release all locks.")
    c_comp.add_argument("--agent", required=True)
    c_comp.add_argument("--cwd", help="Project directory.")

    c_stat = c_sub.add_parser("status", help="Show active agents, locks, and recent agent log.")
    c_stat.add_argument("--limit", type=int, default=20)
    c_stat.add_argument("--json", action="store_true", dest="as_json")
    c_stat.add_argument("--cwd", help="Project directory.")

    p_cleanup = sub.add_parser("cleanup", help="Prune retained history and reclaim disk space, preserving active work.")
    p_cleanup.add_argument("--cwd", help="Project directory.")
    p_cleanup.add_argument("--global", action="store_true", dest="global_scope", help="Clean global efficiency metrics only.")

    # hook
    p_hook = sub.add_parser("hook", help="Handle lifecycle hook JSON on stdin/stdout.")
    p_hook.add_argument("event", help="Host lifecycle event (e.g. SessionStart, BeforeTool, preToolUse, SessionEnd).")
    p_hook.add_argument("--client", default="antigravity", choices=list(ALL_CLIENTS))

    # mcp
    sub.add_parser("mcp", help="Run the stdio MCP server.")

    # doctor
    p_doc = sub.add_parser("doctor", help="Inspect config scope, detected CLIs, API keys, and coordination DB.")
    p_doc.add_argument("--cwd", help="Directory to inspect.")

    # stats
    p_stats = sub.add_parser("stats", help="Show token savings, small-model offloads, and conflicts prevented.")
    p_stats.add_argument("--global", action="store_true", dest="global_scope", help="Show aggregate stats across all projects.")
    p_stats.add_argument("--days", type=int, default=None, help="Filter to the last N days.")
    p_stats.add_argument("--json", action="store_true", dest="as_json", help="Output JSON.")
    p_stats.add_argument("--reset", action="store_true", help="Reset efficiency stats for this scope.")
    p_stats.add_argument("--cwd", help="Project directory.")

    p_traces = sub.add_parser("traces", help="Inspect recent content-free performance traces.")
    p_traces.add_argument("--global", action="store_true", dest="global_scope")
    p_traces.add_argument("--cwd", help="Project directory.")
    p_traces.add_argument("--days", type=int, default=None)
    p_traces.add_argument("--limit", type=int, default=20, help="Recent traces (1-1000).")
    p_traces.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "setup-global":
        clients_list = [] if args.no_plugins else (_parse_csv(args.clients) or list(ALL_CLIENTS))
        lines = setup_global(
            providers=_parse_csv(args.providers),
            default_provider=args.default_provider,
            force=args.force,
            install_clients=clients_list,
            install_antigravity_plugin=args.install_antigravity,
        )
        print("\n".join(lines))
        return 0

    if args.command == "init":
        lines = init_project(
            Path(args.path),
            use_global=args.use_global,
            providers=_parse_csv(args.providers),
            default_provider=args.default_provider,
            force=args.force,
            clients=_parse_csv(args.clients),
        )
        print("\n".join(lines))
        return 0

    if args.command == "sync-docs":
        lines = sync_docs(Path(args.path))
        print("\n".join(lines) if lines else "No generated doc files found to update.")
        return 0

    if args.command == "config" and args.config_cmd == "show":
        base = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
        resolved = load_config(base)
        out = {
            "source_scope": resolved.source_scope,
            "project_root": str(resolved.project_root) if resolved.project_root else None,
            "project_config_path": str(resolved.project_config_path) if resolved.project_config_path else None,
            "global_config_path": str(resolved.global_config_path),
            "config": resolved.data,
        }
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "route":
        base = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
        resolved = load_config(base)
        prov_name = resolve_provider_name(
            resolved.data, provider=args.provider, client=args.client
        )
        tier = resolve_tier(resolved.data, args.task_or_tier)
        cands = resolve_candidates(
            resolved.data,
            args.task_or_tier,
            provider_override=args.provider,
            client_override=args.client,
            allow_provider_fallback=True if args.cross_provider else None,
        )
        if args.as_json:
            print(
                json.dumps(
                    {
                        "scope": resolved.source_scope,
                        "provider": prov_name,
                        "tier": tier,
                        "candidates": [
                            {
                                "provider": c.provider,
                                "backend": c.backend,
                                "kind": c.kind,
                                "model": c.model,
                            }
                            for c in cands
                        ],
                    },
                    indent=2,
                )
            )
        else:
            print(f"scope={resolved.source_scope} provider={prov_name} tier={tier}")
            for idx, c in enumerate(cands, 1):
                print(f"  {idx}. [{c.backend}] {c.provider}: {c.model} ({c.kind})")
        return 0

    if args.command == "run":
        cmd_tokens = list(args.cmd)
        if cmd_tokens and cmd_tokens[0] == "--":
            cmd_tokens = cmd_tokens[1:]
        if not cmd_tokens:
            parser.error("tokeneff run requires a command to execute")
        cmd_str = cmd_tokens[0] if len(cmd_tokens) == 1 else " ".join(shlex.quote(t) for t in cmd_tokens)
        base = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
        resolved = load_config(base)
        code, res = run_and_summarize(
            resolved,
            cmd_str,
            cwd=base,
            task=args.task,
            focus=args.focus,
            provider_override=args.provider,
            client_override=args.client,
            force_llm=args.force_llm,
        )
        meta = (
            f"[tokeneff exit={code} used_llm={res.used_llm} "
            f"model={res.provider}/{res.backend or 'none'}/{res.model or 'none'} "
            f"raw={res.raw_chars} -> {res.returned_chars} chars]"
        )
        print(meta)
        if res.fallback_note:
            print(f"[note: {res.fallback_note}]")
        print(res.summary)
        return code

    if args.command == "summarize":
        base = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
        resolved = load_config(base)
        if args.file:
            raw = Path(args.file).expanduser().read_text(encoding="utf-8", errors="replace")
        elif args.stdin or not sys.stdin.isatty():
            raw = sys.stdin.read()
        else:
            parser.error("Provide --file <path> or pipe text via stdin")
            return 2
        res = summarize_text(
            resolved,
            raw,
            task=args.task,
            focus=args.focus,
            provider_override=args.provider,
            client_override=args.client,
            force_llm=args.force_llm,
            project_root=resolved.project_root or base,
        )
        print(
            f"[tokeneff used_llm={res.used_llm} "
            f"model={res.provider}/{res.backend or 'none'}/{res.model or 'none'} "
            f"raw={res.raw_chars} -> {res.returned_chars} chars]"
        )
        if res.fallback_note:
            print(f"[note: {res.fallback_note}]")
        print(res.summary)
        return 0

    if args.command == "cleanup":
        if args.global_scope:
            home = get_global_home()
            removed = cleanup_metrics(home / "metrics.db", policy(load_config(home).data))
        else:
            removed = _coord_for_cwd(args.cwd).cleanup()
        print(json.dumps(removed, indent=2))
        return 0

    if args.command == "coord":
        coord = _coord_for_cwd(getattr(args, "cwd", None))
        if args.coord_cmd == "register":
            res = coord.register_agent(
                args.agent,
                tool=args.tool,
                provider=args.provider,
                mission=args.mission,
                scope_paths=args.scope,
            )
            print(json.dumps(res, indent=2))
            return 0
        if args.coord_cmd == "acquire":
            dec = coord.acquire_lock(
                args.agent,
                args.file,
                intent=args.intent,
                region=args.region,
                lock_mode=args.mode,
                mission=args.mission,
                tool=args.tool,
                provider=args.provider,
            )
            print(json.dumps({"allowed": dec.allowed, "file_path": dec.file_path, "reason": dec.reason}, indent=2))
            return 0 if dec.allowed else 1
        if args.coord_cmd == "wait":
            dec = coord.wait_for_lock(
                args.agent,
                args.file,
                timeout_seconds=args.timeout,
                poll_interval=args.poll,
                intent=args.intent,
                region=args.region,
                lock_mode=args.mode,
                mission=args.mission,
                tool=args.tool,
            )
            print(json.dumps({"allowed": dec.allowed, "file_path": dec.file_path, "reason": dec.reason}, indent=2))
            return 0 if dec.allowed else 1
        if args.coord_cmd == "release":
            n = coord.release_locks(args.agent, file_path=args.file)
            print(json.dumps({"released_locks": n}, indent=2))
            return 0
        if args.coord_cmd == "complete":
            n = coord.complete_agent(args.agent)
            print(json.dumps({"completed": True, "released_locks": n}, indent=2))
            return 0
        if args.coord_cmd == "status":
            st = coord.get_status(log_limit=args.limit)
            if args.as_json:
                print(json.dumps(st, indent=2))
            else:
                print(f"Project: {st['project_root']}")
                print(f"Active agents ({len(st['active_agents'])}):")
                for a in st["active_agents"]:
                    prov = a.get("provider") or "?"
                    print(f"  - {a['agent_id']} [{prov}/{a['tool']}]: {a['mission']}")
                print(f"Active locks ({len(st['active_locks'])}):")
                for lk in st["active_locks"]:
                    print(
                        f"  - {lk['file_path']} <- {lk['agent_id']} "
                        f"(mode={lk['lock_mode']}, region={lk['region'] or '*'}, intent={lk['intent'] or '-'})"
                    )
                print(f"Recent log ({len(st['recent_logs'])}):")
                for ev in st["recent_logs"]:
                    print(f"  [{ev['ts']}] {ev['event']} {ev['agent_id']} {ev['file_path']} {ev['detail']}")
            return 0

    if args.command == "hook":
        return run_hook_stdio(args.event, client=args.client)

    if args.command == "mcp":
        return serve_stdio()

    if args.command == "doctor":
        base = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
        resolved = load_config(base)
        print(f"scope: {resolved.source_scope}")
        print(f"project_root: {resolved.project_root or '(none)'}")
        print(f"project_config: {resolved.project_config_path or '(none)'}")
        print(f"global_config: {resolved.global_config_path}")
        print(f"rtk_on_path: {'yes' if shutil.which('rtk') else 'no'}")
        print("providers:")
        for p_name, p_cfg in (resolved.data.get("providers") or {}).items():
            if not isinstance(p_cfg, dict):
                continue
            cli_cmd = str((p_cfg.get("cli") or {}).get("command") or "")
            cli_found = bool(cli_cmd and shutil.which(cli_cmd))
            api_env = str((p_cfg.get("api") or {}).get("api_key_env") or "")
            api_set = bool(api_env and os.environ.get(api_env))
            print(
                f"  - {p_name}: enabled={p_cfg.get('enabled', True)} "
                f"cli=({cli_cmd or '-'} found={cli_found}) "
                f"api_env=({api_env or '-'} set={api_set})"
            )
        return 0

    if args.command == "traces":
        if not 1 <= args.limit <= 1000:
            parser.error("--limit must be between 1 and 1000")
        base = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
        proj_root = load_config(base).project_root or find_project_root(base) or base
        result = get_traces(proj_root, global_scope=args.global_scope, days=args.days, limit=args.limit)
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            for t in result["traces"]:
                print(f"{t['trace_id']} {t['task']} {t['outcome']} total={t['elapsed_ms']}ms "
                      f"command={t['command_ms']}ms model={t['model_ms']}ms "
                      f"chars={t['raw_chars']}->{t['returned_chars']}")
                for a in t["attempts"]:
                    print(f"  {a['provider']}/{a['backend']}/{a['model']} {a['elapsed_ms']}ms "
                          f"{'ok' if a['success'] else a['error_category']} "
                          f"tokens={a['input_tokens']}/{a['output_tokens']}")
            if not result["traces"]:
                print("No performance traces recorded in this window yet.")
        return 0

    if args.command == "stats":
        base = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
        resolved = load_config(base)
        proj_root = resolved.project_root or find_project_root(base) or base
        if args.reset:
            deleted = reset_stats(proj_root, global_scope=args.global_scope)
            print(json.dumps({"reset": True, "deleted_events": deleted}, indent=2))
            return 0
        st = get_stats(proj_root, global_scope=args.global_scope, days=args.days)
        if args.as_json:
            print(json.dumps(st, indent=2))
            return 0

        eff = st["token_efficiency"]
        scope_label = "global (all projects)" if st["scope"] == "global" else f"project ({st.get('project_root')})"
        print(f"tokeneff stats — {scope_label}" + (f" [last {args.days}d]" if args.days else ""))
        if st["scope"] == "global":
            print(f"  projects_tracked: {st.get('projects_tracked', 0)}")
        print("Token Efficiency (Reasoning Context Saved):")
        print(
            f"  runs: {eff['total_runs']} total "
            f"(offloaded_to_small_model={eff['llm_offloaded_runs']}, zero_llm={eff['zero_llm_runs']}, "
            f"fallback_retries={eff['fallback_retries']})"
        )
        print(
            f"  chars: {eff['raw_chars']} raw -> {eff['returned_chars']} returned "
            f"(saved {eff['saved_chars']} chars, {eff['reduction_pct']}% reduction)"
        )
        print(
            f"  est_tokens (~4 chars/tok): {eff['est_raw_tokens']} raw -> {eff['est_returned_tokens']} returned "
            f"(~{eff['est_tokens_saved']} tokens saved from primary model)"
        )
        if eff["by_model"]:
            print("  by model:")
            for m in eff["by_model"]:
                print(
                    f"    - {m['provider']}/{m['backend']}/{m['model']}: "
                    f"{m['runs']} runs (~{m['est_tokens_saved']} est tokens saved)"
                )
        perf = st["performance"]
        print(f"Performance: {perf['traced_runs']} traced runs | "
              f"p50={perf['p50_elapsed_ms']}ms p95={perf['p95_elapsed_ms']}ms | "
              f"failed_attempts={perf['failed_attempts']} ({perf['failed_attempt_ms']}ms)")
        for note in perf["diagnostics"]:
            print(f"  - {note}")
        if "coordination" in st:
            co = st["coordination"]
            print("Cross-Conversation Coordination:")
            print(
                f"  sessions: {co['sessions_total']} | locks_acquired: {co['locks_acquired']} | "
                f"files_edited: {co['files_edited']}"
            )
            print(
                f"  conflicts_prevented: {co['conflicts_prevented']} | waits: {co['waits_triggered']} | "
                f"stale_expired: {co['stale_locks_expired']}"
            )
            if co["sessions_by_provider"]:
                print("  sessions by provider/tool:")
                for s in co["sessions_by_provider"]:
                    print(f"    - {s['provider']}/{s['tool']}: {s['sessions']}")
        return 0

    return 1
