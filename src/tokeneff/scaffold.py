"""Project & global desktop scaffolding for tokeneff across AI coding tools."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tokeneff.config import (
    CONFIG_DIR_NAME,
    CONFIG_MD_NAME,
    _find_global_config_file,
    _read_config_file,
    build_config_for_providers,
    get_global_config_path,
    get_global_home,
    load_config,
)
from tokeneff.md_config import render_tokeneff_md

ALL_CLIENTS = ("antigravity", "claude", "codex", "cursor", "gemini")

_MD_START = "<!-- tokeneff:start -->"
_MD_END = "<!-- tokeneff:end -->"
_MD_BLOCK_RE = re.compile(
    re.escape(_MD_START) + r".*?" + re.escape(_MD_END),
    re.DOTALL,
)

_TOML_START = "# tokeneff:start"
_TOML_END = "# tokeneff:end"
_TOML_BLOCK_RE = re.compile(
    re.escape(_TOML_START) + r".*?" + re.escape(_TOML_END),
    re.DOTALL,
)


def _resolve_runner() -> Tuple[str, List[str]]:
    """Return (executable, prefix_args) for invoking tokeneff reliably."""
    on_path = shutil.which("tokeneff")
    if on_path:
        return on_path, []
    return sys.executable, ["-m", "tokeneff"]


def _hook_cmd(event: str, client: str) -> str:
    exe, prefix = _resolve_runner()
    # Resolve routing from the host's client mapping at runtime, including custom
    # providers. Inline POSIX environment assignments also break Windows hooks.
    args = [exe, *prefix, "hook", event, "--client", client]
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


def render_agents_md(cfg: Dict[str, Any]) -> str:
    """Generate a lean instruction block pointing to tokeneff.md as source of truth."""
    providers = [
        p for p, p_cfg in (cfg.get("providers") or {}).items()
        if isinstance(p_cfg, dict) and p_cfg.get("enabled", True)
    ]
    prov_list = ", ".join(f"`{p}`" for p in providers) or "`gemini`"
    return f"""# Token Efficiency & Multi-Agent Coordination (`tokeneff`)

1. **Read `tokeneff.md` first**:
   - Check `tokeneff.md` at the project root (or `.tokeneff/tokeneff.md`). If present, it **bypasses** any computer-level `~/.tokeneff/tokeneff.md` / `~/tokeneff.md`.
   - Identify your provider section ({prov_list}) and follow its `small`, `coding`, and `reasoning` model lists and `small_hint`.
2. **Small Model First (Save Expensive Tokens)**:
   - Never dump huge raw logs, full test runs, or large directory scans straight into a `reasoning` model.
   - Delegate log/test reading to your provider's `small` model (via native subagent or `tokeneff_summarize` / `tokeneff run`) before planning fixes.
3. **Cross-Conversation Coordination**:
   - Multiple conversations across tools may edit this project at the same time.
   - Register your mission (`tokeneff_coord_register` / `tokeneff coord register`) and acquire a lock (`tokeneff_coord_acquire`) before editing shared files (enforced automatically when hooks are enabled).
   - If another active conversation holds a conflicting lock, wait for release or declare disjoint `region`s (`L10-40`, `func_name`). Release on completion (`tokeneff_coord_release(complete=True)`).
"""


def render_skill_md(cfg: Dict[str, Any]) -> str:
    """Generate a lean provider-aware SKILL.md referencing tokeneff.md."""
    providers = [
        p for p, p_cfg in (cfg.get("providers") or {}).items()
        if isinstance(p_cfg, dict) and p_cfg.get("enabled", True)
    ]
    prov_list = ", ".join(f"`{p}`" for p in providers) or "`gemini`"
    return f"""---
name: tokeneff
description: >-
  Follow project or global tokeneff.md routing rules ({prov_list}) to delegate
  noisy log/test reading to small models and coordinate edits across parallel
  conversations.
---

# tokeneff Workflow

1. **Load rules**: Read `tokeneff.md` at project root (bypasses `~/.tokeneff/tokeneff.md`), or call `tokeneff_route_resolve(task_or_tier="small", provider="<your_provider>")`.
2. **Register mission**: Call `tokeneff_coord_register` with your `agent_id`, `provider`, `mission`, and `scope_paths`.
3. **Summarize with `small` tier**:
   - Run tests/commands via `tokeneff_summarize(command="...", provider="<your_provider>")` or your host's `small` subagent (`small_hint` in `tokeneff.md`).
4. **Coordinate edits**:
   - Check `tokeneff_coord_status` and acquire `tokeneff_coord_acquire` (with `region` when editing a specific section) before modifying files.
5. **Release on completion**: Call `tokeneff_coord_release(agent_id=..., complete=True)`.
"""


CURSOR_MDC_CONTENT = """---
description: Token-efficient model delegation and cross-conversation file coordination
globs:
alwaysApply: true
---

- Read `tokeneff.md` at project root (bypasses `~/.tokeneff/tokeneff.md`) and follow your provider's `small` / `coding` / `reasoning` rules.
- Use `tokeneff_summarize` (MCP) or `tokeneff run` for logs and test outputs instead of pasting huge raw outputs.
- Register your task with `tokeneff_coord_register` and respect locks from `tokeneff_coord_status` / `tokeneff_coord_acquire`.
"""


def _write_text_if_needed(path: Path, content: str, force: bool) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not force:
        return f"skipped (exists): {path}"
    path.write_text(content, encoding="utf-8")
    return f"wrote: {path}"


def _write_json_if_needed(path: Path, data: Dict[str, Any], force: bool) -> str:
    return _write_text_if_needed(path, json.dumps(data, indent=2) + "\n", force=force)


def _upsert_marked_block(path: Path, body: str) -> str:
    """Create file with marked block, update existing markers, or prepend to existing content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    wrapped = f"{_MD_START}\n{body.strip()}\n{_MD_END}"

    if not path.exists():
        path.write_text(wrapped + "\n", encoding="utf-8")
        return f"wrote: {path}"

    existing = path.read_text(encoding="utf-8")
    if _MD_BLOCK_RE.search(existing):
        updated = _MD_BLOCK_RE.sub(lambda _m: wrapped, existing, count=1)
        path.write_text(updated, encoding="utf-8")
        return f"updated block: {path}"

    stripped = existing.lstrip("\n")
    combined = f"{wrapped}\n\n{stripped}" if stripped else wrapped + "\n"
    path.write_text(combined, encoding="utf-8")
    return f"prepended: {path}"


def _toml_quote(s: str) -> str:
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _upsert_codex_toml(path: Path) -> str:
    """Safely insert or update `[mcp_servers.tokeneff]` inside a Codex config.toml."""
    path.parent.mkdir(parents=True, exist_ok=True)
    exe, prefix = _resolve_runner()
    args_list = ", ".join(_toml_quote(a) for a in [*prefix, "mcp"])
    block = "\n".join(
        [
            _TOML_START,
            "[mcp_servers.tokeneff]",
            f"command = {_toml_quote(exe)}",
            f"args = [{args_list}]",
            "",
            "[mcp_servers.tokeneff.env]",
            'TOKENEFF_PROVIDER = "codex"',
            _TOML_END,
        ]
    )
    if not path.exists():
        path.write_text(block + "\n", encoding="utf-8")
        return f"wrote: {path}"

    existing = path.read_text(encoding="utf-8")
    if _TOML_BLOCK_RE.search(existing):
        updated = _TOML_BLOCK_RE.sub(lambda _m: block, existing, count=1)
        path.write_text(updated, encoding="utf-8")
        return f"updated: {path}"

    # If user already manually configured [mcp_servers.tokeneff], don't duplicate
    if "[mcp_servers.tokeneff]" in existing:
        return f"skipped (already configured): {path}"

    sep = "\n\n" if existing.strip() else ""
    path.write_text(existing.rstrip() + sep + block + "\n", encoding="utf-8")
    return f"updated: {path}"


def _read_json_object(path: Path) -> Dict[str, Any]:
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Cannot merge invalid JSON in {path}; repair it and rerun setup.") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Expected a JSON object in {path}; existing file was preserved.")
        return loaded
    return {}


def _merge_json_file(path: Path, patch: Dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_json_object(path)

    def deep_update(dst: Dict[str, Any], src: Dict[str, Any]) -> Dict[str, Any]:
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                deep_update(dst[k], v)
            else:
                dst[k] = v
        return dst

    merged = deep_update(existing, patch)
    path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return f"updated: {path}"


def _is_tokeneff_hook_handler(handler: Any) -> bool:
    if not isinstance(handler, dict):
        return False
    # Recognize our CLI invocation, not arbitrary user scripts mentioning tokeneff.
    try:
        parts = shlex.split(str(handler.get("command") or ""), posix=os.name != "nt")
    except ValueError:
        return False
    if parts and parts[0] == "env":
        parts.pop(0)
    while parts and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", parts[0]):
        parts.pop(0)
    parts = [part.strip('"') if os.name == "nt" else part for part in parts]
    if not parts:
        return False
    executable = parts[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if executable in ("tokeneff", "tokeneff.exe"):
        return parts[1:2] == ["hook"]
    return executable.startswith(("python", "pypy")) and parts[1:4] == ["-m", "tokeneff", "hook"]


def _merge_hooks_json(
    path: Path,
    hooks_map: Dict[str, List[Dict[str, Any]]],
    extra_top_level: Optional[Dict[str, Any]] = None,
    *,
    hook_namespace: str = "hooks",
) -> str:
    """Merge hook groups idempotently into settings.json without clobbering user hooks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_json_object(path)

    if extra_top_level:
        for k, v in extra_top_level.items():
            if isinstance(v, dict) and isinstance(existing.get(k), dict):
                existing[k].update(v)
            else:
                existing[k] = v

    cur_hooks = existing.setdefault(hook_namespace, {})
    if not isinstance(cur_hooks, dict):
        raise ValueError(f"Expected a hooks object in {path}; existing file was preserved.")

    for event_name, new_entries in hooks_map.items():
        prev_list = cur_hooks.get(event_name)
        if prev_list is None:
            prev_list = []
        if not isinstance(prev_list, list):
            raise ValueError(f"Expected a hook list for {event_name} in {path}; existing file was preserved.")
        cleaned = []
        for entry in prev_list:
            if _is_tokeneff_hook_handler(entry):
                continue  # Cursor uses flat command handlers.
            if isinstance(entry, dict) and isinstance(entry.get("hooks"), list):
                handlers = [h for h in entry["hooks"] if not _is_tokeneff_hook_handler(h)]
                if not handlers and entry["hooks"]:
                    continue
                entry = {**entry, "hooks": handlers}
            cleaned.append(entry)
        cur_hooks[event_name] = [*cleaned, *new_entries]

    path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return f"updated: {path}"


def _mcp_server_entry(provider: Optional[str] = None) -> Dict[str, Any]:
    exe, prefix = _resolve_runner()
    entry: Dict[str, Any] = {
        "command": exe,
        "args": [*prefix, "mcp"],
    }
    if provider:
        entry["env"] = {"TOKENEFF_PROVIDER": provider}
    return entry


def _antigravity_hooks_payload() -> Dict[str, Any]:
    write_matcher = "write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content"
    return {
        "tokeneff-coordination": {
            "SessionStart": [
                {"type": "command", "command": _hook_cmd("SessionStart", "antigravity"), "timeout": 10}
            ],
            "PreToolUse": [
                {
                    "matcher": write_matcher,
                    "hooks": [
                        {"type": "command", "command": _hook_cmd("PreToolUse", "antigravity"), "timeout": 15}
                    ],
                }
            ],
            "PostToolUse": [
                {
                    "matcher": write_matcher,
                    "hooks": [
                        {"type": "command", "command": _hook_cmd("PostToolUse", "antigravity"), "timeout": 10}
                    ],
                }
            ],
            "Stop": [
                {"type": "command", "command": _hook_cmd("Stop", "antigravity"), "timeout": 10}
            ],
        }
    }


def _claude_hooks_map() -> Dict[str, List[Dict[str, Any]]]:
    return {
        "SessionStart": [
            {
                "hooks": [
                    {"type": "command", "command": _hook_cmd("SessionStart", "claude"), "timeout": 10}
                ]
            }
        ],
        "PreToolUse": [
            {
                "matcher": "Edit|Write|MultiEdit",
                "hooks": [
                    {"type": "command", "command": _hook_cmd("PreToolUse", "claude"), "timeout": 15}
                ],
            }
        ],
        "PostToolUse": [
            {
                "matcher": "Edit|Write|MultiEdit",
                "hooks": [
                    {"type": "command", "command": _hook_cmd("PostToolUse", "claude"), "timeout": 10}
                ],
            }
        ],
        "Stop": [
            {
                "hooks": [
                    {"type": "command", "command": _hook_cmd("Stop", "claude"), "timeout": 10}
                ]
            }
        ],
        "SessionEnd": [
            {"hooks": [{"type": "command", "command": _hook_cmd("SessionEnd", "claude"), "timeout": 3}]}
        ],
    }


def _codex_hooks_map() -> Dict[str, List[Dict[str, Any]]]:
    # Codex accepts Claude-style groups but has its own host/tool vocabulary.
    return {
        event: [{
            **({"matcher": "^(apply_patch|Edit|Write)$"} if event in ("PreToolUse", "PostToolUse") else {}),
            "hooks": [{
                "type": "command",
                "command": _hook_cmd(event, "codex"),
                "timeout": 3 if event == "SessionEnd" else 10,
            }],
        }]
        for event in ("SessionStart", "PreToolUse", "PostToolUse", "Stop", "SessionEnd")
    }


def _cursor_hooks_map() -> Dict[str, List[Dict[str, Any]]]:
    # Cursor handlers are flat commands (no nested hooks/type fields).
    return {
        event: [{
            "command": _hook_cmd(event, "cursor"),
            **({"matcher": "^(Write|Delete)$"} if event in ("preToolUse", "postToolUse") else {}),
        }]
        for event in ("sessionStart", "preToolUse", "postToolUse", "stop", "sessionEnd")
    }


def _gemini_hooks_map() -> Dict[str, List[Dict[str, Any]]]:
    return {
        "SessionStart": [
            {
                "hooks": [
                    {
                        "name": "tokeneff-session-start",
                        "type": "command",
                        "command": _hook_cmd("SessionStart", "gemini"),
                        "timeout": 10000,
                    }
                ]
            }
        ],
        "BeforeTool": [
            {
                "matcher": "write_file|replace",
                "hooks": [
                    {
                        "name": "tokeneff-before-tool",
                        "type": "command",
                        "command": _hook_cmd("BeforeTool", "gemini"),
                        "timeout": 15000,
                    }
                ],
            }
        ],
        "AfterTool": [
            {
                "matcher": "write_file|replace",
                "hooks": [
                    {
                        "name": "tokeneff-after-tool",
                        "type": "command",
                        "command": _hook_cmd("AfterTool", "gemini"),
                        "timeout": 10000,
                    }
                ],
            }
        ],
        "SessionEnd": [
            {
                "hooks": [
                    {
                        "name": "tokeneff-session-end",
                        "type": "command",
                        "command": _hook_cmd("SessionEnd", "gemini"),
                        "timeout": 10000,
                    }
                ]
            }
        ],
    }


def _write_antigravity_plugin(plugin_dir: Path, cfg: Dict[str, Any], force: bool) -> List[str]:
    out: List[str] = []
    out.append(
        _write_json_if_needed(
            plugin_dir / "plugin.json",
            {
                "name": "tokeneff",
                "description": "Provider-keyed token-efficient model routing and cross-conversation coordination",
            },
            force=force,
        )
    )
    out.append(_merge_hooks_json(
        plugin_dir / "hooks.json",
        _antigravity_hooks_payload()["tokeneff-coordination"],
        hook_namespace="tokeneff-coordination",
    ))
    out.append(
        _write_json_if_needed(
            plugin_dir / "mcp_config.json",
            {"mcpServers": {"tokeneff": _mcp_server_entry("gemini")}},
            force=force,
        )
    )
    out.append(_upsert_marked_block(plugin_dir / "rules" / "AGENTS.md", render_agents_md(cfg)))
    out.append(
        _write_text_if_needed(
            plugin_dir / "skills" / "tokeneff" / "SKILL.md",
            render_skill_md(cfg),
            force=force,
        )
    )
    return out


def setup_global(
    *,
    providers: Optional[List[str]] = None,
    default_provider: Optional[str] = None,
    force: bool = False,
    install_clients: Optional[List[str]] = None,
    install_antigravity_plugin: bool = False,
    antigravity_config_dir: Optional[Path] = None,
    home_dir: Optional[Path] = None,
) -> List[str]:
    """Create computer/desktop-level ~/.tokeneff/tokeneff.md and global tool integrations."""
    results: List[str] = []
    global_home = get_global_home()
    global_home.mkdir(parents=True, exist_ok=True)
    cfg = build_config_for_providers(providers)
    if default_provider:
        cfg["default_provider"] = default_provider

    cfg_path = get_global_config_path()
    results.append(_write_text_if_needed(cfg_path, render_tokeneff_md(cfg), force=force))

    selected: List[str] = []
    if install_clients is not None:
        selected = [c.strip().lower() for c in install_clients if c.strip()]
    elif install_antigravity_plugin:
        selected = ["antigravity"]

    user_home = (home_dir or Path.home()).expanduser().resolve()
    agents_md = render_agents_md(cfg)

    if "antigravity" in selected:
        agy_root = (antigravity_config_dir or (user_home / ".gemini" / "config")).expanduser().resolve()
        results.extend(_write_antigravity_plugin(agy_root / "plugins" / "tokeneff", cfg, force=force))

    if "claude" in selected:
        results.append(_upsert_marked_block(user_home / ".claude" / "CLAUDE.md", agents_md))
        results.append(_merge_hooks_json(user_home / ".claude" / "settings.json", _claude_hooks_map()))
        results.append(
            _merge_json_file(
                user_home / ".claude.json",
                {"mcpServers": {"tokeneff": _mcp_server_entry("claude")}},
            )
        )

    if "codex" in selected:
        codex_home = Path(os.environ.get("CODEX_HOME") or user_home / ".codex") if home_dir is None else user_home / ".codex"
        codex_home = codex_home.expanduser().resolve()
        results.append(_upsert_marked_block(codex_home / "AGENTS.md", agents_md))
        results.append(_upsert_codex_toml(codex_home / "config.toml"))
        results.append(_merge_hooks_json(codex_home / "hooks.json", _codex_hooks_map()))
        results.append("Codex: restart and review/trust tokeneff hooks with /hooks (Settings > Hooks in desktop).")

    if "gemini" in selected:
        results.append(_upsert_marked_block(user_home / ".gemini" / "GEMINI.md", agents_md))
        results.append(
            _merge_json_file(
                user_home / ".gemini" / "settings.json",
                {"mcpServers": {"tokeneff": _mcp_server_entry("gemini")}},
            )
        )
        results.append(
            _merge_hooks_json(
                user_home / ".gemini" / "settings.json",
                _gemini_hooks_map(),
                extra_top_level={"hooksConfig": {"enabled": True}},
            )
        )

    if "cursor" in selected:
        results.append(_merge_hooks_json(user_home / ".cursor" / "hooks.json", _cursor_hooks_map(), {"version": 1}))
        results.append(
            _merge_json_file(
                user_home / ".cursor" / "mcp.json",
                {"mcpServers": {"tokeneff": _mcp_server_entry("codex")}},
            )
        )

    return results


def sync_docs(project_root: Path) -> List[str]:
    """Update marked tokeneff blocks in AGENTS.md, CLAUDE.md, GEMINI.md, and plugin docs."""
    root = project_root.expanduser().resolve()
    eff_cfg = load_config(root).data
    agents_md = render_agents_md(eff_cfg)
    skill_md = render_skill_md(eff_cfg)
    out: List[str] = []

    for doc_name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        doc_path = root / doc_name
        if doc_path.exists():
            out.append(_upsert_marked_block(doc_path, agents_md))

    plugin_dir = root / ".agents" / "plugins" / "tokeneff"
    if plugin_dir.exists():
        out.append(_upsert_marked_block(plugin_dir / "rules" / "AGENTS.md", agents_md))
        out.append(_write_text_if_needed(plugin_dir / "skills" / "tokeneff" / "SKILL.md", skill_md, force=True))
    return out


def init_project(
    project_root: Path,
    *,
    use_global: bool = False,
    providers: Optional[List[str]] = None,
    default_provider: Optional[str] = None,
    force: bool = False,
    clients: Optional[List[str]] = None,
) -> List[str]:
    """Initialize project tokeneff.md, auto-managed .tokeneff/ runtime dir, and tool adapters.

    Non-destructive on existing AGENTS.md / CLAUDE.md / GEMINI.md: prepends/updates
    a delimited `<!-- tokeneff:start --> ... <!-- tokeneff:end -->` block at the top
    of the file while preserving existing project instructions below it.
    """
    root = project_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    selected_clients = [c.strip().lower() for c in (clients or list(ALL_CLIENTS))]
    results: List[str] = []

    te_dir = root / CONFIG_DIR_NAME
    te_dir.mkdir(parents=True, exist_ok=True)
    results.append(
        _write_text_if_needed(
            te_dir / ".gitignore",
            "coordination.db\ncoordination.db-wal\ncoordination.db-shm\nagent_log.jsonl\n",
            force=force,
        )
    )

    global_cfg_file = _find_global_config_file()
    if providers:
        base_cfg = build_config_for_providers(providers)
    elif global_cfg_file is not None:
        try:
            base_cfg = _read_config_file(global_cfg_file)
        except Exception:
            base_cfg = build_config_for_providers(None)
    else:
        base_cfg = build_config_for_providers(None)

    if default_provider:
        base_cfg["default_provider"] = default_provider

    md_content = render_tokeneff_md(base_cfg)
    if use_global:
        results.append(_write_text_if_needed(root / "tokeneff.example.md", md_content, force=force))
    else:
        results.append(_write_text_if_needed(root / CONFIG_MD_NAME, md_content, force=force))

    eff_cfg = load_config(root).data
    agents_md = render_agents_md(eff_cfg)

    if "antigravity" in selected_clients or "codex" in selected_clients or "gemini" in selected_clients:
        results.append(_upsert_marked_block(root / "AGENTS.md", agents_md))

    if "antigravity" in selected_clients:
        plugin_dir = root / ".agents" / "plugins" / "tokeneff"
        results.extend(_write_antigravity_plugin(plugin_dir, eff_cfg, force=force))

    if "claude" in selected_clients:
        results.append(_upsert_marked_block(root / "CLAUDE.md", agents_md))
        results.append(
            _merge_json_file(root / ".mcp.json", {"mcpServers": {"tokeneff": _mcp_server_entry("claude")}})
        )
        results.append(_merge_hooks_json(root / ".claude" / "settings.json", _claude_hooks_map()))

    if "codex" in selected_clients:
        results.append(_upsert_codex_toml(root / ".codex" / "config.toml"))
        results.append(_merge_hooks_json(root / ".codex" / "hooks.json", _codex_hooks_map()))
        results.append("Codex: restart and review/trust tokeneff hooks with /hooks (Settings > Hooks in desktop).")

    if "cursor" in selected_clients:
        results.append(_merge_hooks_json(root / ".cursor" / "hooks.json", _cursor_hooks_map(), {"version": 1}))
        results.append(
            _merge_json_file(
                root / ".cursor" / "mcp.json", {"mcpServers": {"tokeneff": _mcp_server_entry("codex")}}
            )
        )
        results.append(
            _write_text_if_needed(root / ".cursor" / "rules" / "tokeneff.mdc", CURSOR_MDC_CONTENT, force=force)
        )

    if "gemini" in selected_clients:
        results.append(_upsert_marked_block(root / "GEMINI.md", agents_md))
        results.append(
            _merge_json_file(
                root / ".gemini" / "settings.json", {"mcpServers": {"tokeneff": _mcp_server_entry("gemini")}}
            )
        )
        results.append(
            _merge_hooks_json(
                root / ".gemini" / "settings.json",
                _gemini_hooks_map(),
                extra_top_level={"hooksConfig": {"enabled": True}},
            )
        )

    return results
