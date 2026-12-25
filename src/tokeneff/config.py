"""Hierarchical, provider-keyed configuration loader for tokeneff.

Design principles:
- Providers are the primary entry point (`providers.<name>`). Multiple providers
  can be active simultaneously in the same project (e.g., Gemini via Antigravity,
  Anthropic via Claude Code, OpenAI via Codex CLI).
- Each provider configures its own execution backends (`backend_priority`:
  ["cli", "api"]), local CLI subscription command, optional HTTP API settings,
  ordered model fallback lists per tier (`small`, `coding`, `reasoning`), and
  native subagent hints.
- Precedence:
  1. Project config (<project_root>/.tokeneff/config.json)
     - Default `"override_mode": "bypass"`: completely bypasses global config.
     - Optional `"override_mode": "merge"`: deep-merges over global config.
  2. Global desktop config (~/.tokeneff/config.json or $TOKENEFF_HOME/config.json)
  3. Built-in defaults
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from tokeneff.md_config import parse_tokeneff_md

CONFIG_DIR_NAME = ".tokeneff"
CONFIG_FILE_NAME = "config.json"
CONFIG_MD_NAME = "tokeneff.md"

TIER_ALIASES: Dict[str, str] = {
    "basic": "small",
    "cheap": "small",
    "fast": "small",
    "lite": "small",
    "standard": "coding",
    "code": "coding",
    "expensive": "reasoning",
    "architect": "reasoning",
    "plan": "reasoning",
}

DEFAULT_PROVIDERS: Dict[str, Any] = {
    "gemini": {
        "enabled": True,
        "kind": "gemini",
        "backend_priority": ["cli", "api"],
        "clients": ["antigravity", "gemini", "gemini-cli"],
        "cli": {
            "command": "gemini",
            "args": ["--model", "{model}", "-p", "{prompt}"],
            "input_mode": "arg",
            "env": {},
        },
        "api": {
            "api_base": "https://generativelanguage.googleapis.com/v1beta",
            "api_key_env": "GEMINI_API_KEY",
        },
        "tiers": {
            "small": [
                "gemini-3.5-flash-lite",
                "gemini-3.8-flash",
                "flash-lite",
            ],
            "coding": [
                "gemini-4-hydrogen",
                "gemini-3.8-flash",
                "flash",
            ],
            "reasoning": [
                "gemini-4-carbon",
                "gemini-4-neon",
                "gemini-4-argon",
                "pro",
            ],
        },
        "subagent_hints": {
            "small": "Delegate log/test reading and file scans to flash_lite (gemini-3.5-flash-lite) or tokeneff_summarize.",
            "coding": "Use coding-tier models (gemini-4-hydrogen / gemini-3.8-flash) for standard implementation.",
            "reasoning": "Reserve gemini-4-carbon / gemini-4-neon for architecture, planning, and hard debugging.",
        },
    },
    "codex": {
        "enabled": True,
        "kind": "openai",
        "backend_priority": ["cli", "api"],
        "clients": ["codex", "codex-cli", "openai", "cursor"],
        "cli": {
            "command": "codex",
            "args": ["exec", "-m", "{model}", "-"],
            "input_mode": "stdin",
            "env": {},
        },
        "api": {
            "api_base": "https://api.openai.com/v1",
            "api_key_env": "OPENAI_API_KEY",
        },
        "tiers": {
            "small": [
                "gpt-6-luna",
                "gpt-6.1-terra",
                "gpt-5.4-mini",
                "gpt-5.4-nano",
            ],
            "coding": [
                "gpt-6.2-sol",
                "gpt-6.1-sol",
                "gpt-6-sol",
                "gpt-5.5",
                "gpt-5.3-codex",
            ],
            "reasoning": [
                "gpt-6-astra",
                "gpt-6-pro",
                "gpt-5.5-pro",
                "gpt-5.4-pro",
            ],
        },
        "subagent_hints": {
            "small": "Use fast mini/efficient models (gpt-6-luna / gpt-5.4-mini) or tokeneff_summarize for log/test triage.",
            "coding": "Use gpt-6.2-sol / gpt-6.1-sol / gpt-5.3-codex for standard coding.",
            "reasoning": "Reserve gpt-6-astra / gpt-6-pro for complex reasoning and architectural design.",
        },
    },
    "claude": {
        "enabled": True,
        "kind": "anthropic",
        "backend_priority": ["cli", "api"],
        "clients": ["claude", "claude-code", "anthropic"],
        "cli": {
            "command": "claude",
            "args": ["-p", "--model", "{model}", "--no-session-persistence"],
            "input_mode": "stdin",
            "env": {},
        },
        "api": {
            "api_base": "https://api.anthropic.com/v1",
            "api_key_env": "ANTHROPIC_API_KEY",
        },
        "tiers": {
            "small": [
                "claude-haiku-5-5",
                "haiku",
            ],
            "coding": [
                "claude-sonnet-5-5",
                "sonnet",
            ],
            "reasoning": [
                "claude-opus-5-5",
                "claude-fable-5-2",
                "opus",
            ],
        },
        "subagent_hints": {
            "small": "Delegate log/test reading and exploration to a subagent with model='haiku' or tokeneff_summarize.",
            "coding": "Use Sonnet (claude-sonnet-5-5) for standard edits and refactoring.",
            "reasoning": "Reserve Opus (claude-opus-5-5) for architecture, planning, and deep debugging.",
        },
    },
}

OPTIONAL_PROVIDER_PRESETS: Dict[str, Any] = {
    "ollama": {
        "enabled": True,
        "kind": "ollama",
        "backend_priority": ["api", "cli"],
        "clients": ["ollama"],
        "cli": {
            "command": "ollama",
            "args": ["run", "{model}"],
            "input_mode": "stdin",
            "env": {},
        },
        "api": {
            "api_base": "http://localhost:11434/v1",
            "api_key_env": "",
        },
        "tiers": {
            "small": [
                "qwen2.5-coder:3b",
                "llama3.2:3b",
            ],
            "coding": [
                "qwen2.5-coder:14b",
                "qwen2.5-coder:7b",
            ],
            "reasoning": [
                "deepseek-r1:32b",
                "qwen2.5-coder:32b",
            ],
        },
        "subagent_hints": {
            "small": "Use local 3B models for log/test compression at zero marginal cost.",
            "coding": "Use local 7B-14B coder models for edits.",
            "reasoning": "Use local 32B reasoning models for planning.",
        },
    },
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    "override_mode": "bypass",
    "default_provider": "gemini",
    "cross_provider_fallback": False,
    "providers": copy.deepcopy(DEFAULT_PROVIDERS),
    "task_routing": {
        "read_logs": "small",
        "read_tests": "small",
        "summarize_files": "small",
        "search_codebase": "small",
        "conflict_check": "small",
        "implement_feature": "coding",
        "refactor": "coding",
        "write_tests": "coding",
        "architecture_plan": "reasoning",
        "complex_debug": "reasoning",
        "code_review": "reasoning",
    },
    "coordination": {
        "enabled": True,
        "lock_ttl_seconds": 1800,
        "log_retention_days": 1,
        "metrics_retention_days": 30,
        "max_history_events": 10000,
        "release_on_stop": True,
        "semantic_conflict_check": False,
        "default_lock_mode": "shared_intent",
    },
    "compression": {
        "prefer_rtk": True,
        "min_chars_for_llm": 2400,
        "max_input_chars_to_small_model": 32000,
        "timeout_seconds": 45,
        "backend_cooldown_seconds": 30,
    },
}


@dataclass
class ResolvedConfig:
    """Loaded configuration paired with provenance metadata."""

    data: Dict[str, Any]
    source_scope: str  # "project", "project+global", "global", or "default"
    project_root: Optional[Path]
    project_config_path: Optional[Path]
    global_config_path: Path


def get_global_home() -> Path:
    """Return the global tokeneff config directory (~/.tokeneff or $TOKENEFF_HOME)."""
    env_home = os.environ.get("TOKENEFF_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / CONFIG_DIR_NAME).resolve()


def get_global_config_path() -> Path:
    """Return preferred path to global config (tokeneff.md)."""
    return get_global_home() / CONFIG_MD_NAME


def _find_global_config_file() -> Optional[Path]:
    """Locate global config file in order: ~/.tokeneff/tokeneff.md, ~/tokeneff.md, ~/.tokeneff/config.json."""
    home_dir = get_global_home()
    candidates = [
        home_dir / CONFIG_MD_NAME,
    ]
    if home_dir == (Path.home() / CONFIG_DIR_NAME).resolve():
        candidates.append(Path.home() / CONFIG_MD_NAME)
    candidates.append(home_dir / CONFIG_FILE_NAME)
    for c in candidates:
        if c.is_file():
            return c
    return None


def _is_global_home_dir(candidate_dir: Path) -> bool:
    """Guard against mistaking ~ or ~/.tokeneff's parent for a project root."""
    cand = candidate_dir.resolve()
    global_parent = get_global_home().parent.resolve()
    return (cand / CONFIG_DIR_NAME).resolve() == get_global_home() or cand == global_parent


def find_project_root(start: Optional[Path] = None) -> Optional[Path]:
    """Walk upward from start to find a project root (tokeneff.md, .tokeneff, or .git)."""
    cur = (start or Path.cwd()).expanduser().resolve()
    if cur.is_file():
        cur = cur.parent

    git_root: Optional[Path] = None
    for candidate in [cur, *cur.parents]:
        if not _is_global_home_dir(candidate):
            if (candidate / CONFIG_MD_NAME).is_file() or (candidate / CONFIG_DIR_NAME).is_dir():
                return candidate
        if git_root is None and (candidate / ".git").exists():
            git_root = candidate
    return git_root


def _find_project_config_file(project_root: Optional[Path]) -> Optional[Path]:
    if project_root is None:
        return None
    for candidate in (
        project_root / CONFIG_MD_NAME,
        project_root / CONFIG_DIR_NAME / CONFIG_MD_NAME,
        project_root / CONFIG_DIR_NAME / CONFIG_FILE_NAME,
    ):
        if candidate.is_file():
            return candidate
    return None


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge override onto a copy of base (lists are replaced)."""
    result = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


def _merge_with_schema_defaults(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Apply top-level defaults while respecting explicit `providers` selection.

    If a user defines their own `providers` map (e.g. only `gemini`), do NOT
    re-inject unconfigured built-in providers; only merge non-provider defaults.
    """
    base = copy.deepcopy(DEFAULT_CONFIG)
    if "providers" in raw and isinstance(raw["providers"], dict):
        base["providers"] = {}
    return _deep_merge(base, raw)


def _read_config_file(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".md":
        return parse_tokeneff_md(text)
    loaded = json.loads(text)
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(loaded).__name__}")
    return loaded


def normalize_tier(tier_or_alias: str) -> str:
    """Resolve user aliases (e.g. 'basic' -> 'small', 'expensive' -> 'reasoning')."""
    key = tier_or_alias.strip().lower()
    return TIER_ALIASES.get(key, key)


def build_config_for_providers(selected_providers: Optional[List[str]] = None) -> Dict[str, Any]:
    """Create a fresh config dict containing only the requested providers (or all defaults)."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not selected_providers:
        return cfg

    all_presets = {**DEFAULT_PROVIDERS, **OPTIONAL_PROVIDER_PRESETS}
    # Friendly aliases when requesting --providers openai or --providers anthropic
    alias_map = {"openai": "codex", "anthropic": "claude"}
    filtered: Dict[str, Any] = {}
    for raw_name in selected_providers:
        name = raw_name.strip().lower()
        if not name:
            continue
        preset_key = alias_map.get(name, name)
        if preset_key in all_presets:
            filtered[preset_key if name in all_presets else name] = copy.deepcopy(all_presets[preset_key])
        else:
            # Scaffold a clean generic OpenAI-compatible/CLI provider template
            filtered[name] = {
                "enabled": True,
                "kind": "openai_compat",
                "backend_priority": ["cli", "api"],
                "clients": [name],
                "cli": {
                    "command": name,
                    "args": ["-m", "{model}"],
                    "input_mode": "stdin",
                    "env": {},
                },
                "api": {
                    "api_base": "",
                    "api_key_env": f"{name.upper()}_API_KEY",
                },
                "tiers": {
                    "small": [],
                    "coding": [],
                    "reasoning": [],
                },
                "subagent_hints": {},
            }
    if filtered:
        cfg["providers"] = filtered
        cfg["default_provider"] = next(iter(filtered))
    return cfg


def resolve_provider_name(
    config: Dict[str, Any],
    *,
    provider: Optional[str] = None,
    client: Optional[str] = None,
) -> str:
    """Determine which provider entry point handles a request.

    Resolution order:
    1. Explicit `provider` argument (if present in config['providers'] or non-empty)
    2. `client` matched against each enabled provider's `clients` list
    3. `TOKENEFF_PROVIDER` environment variable
    4. `default_provider` (or legacy `active_provider`)
    5. First enabled provider in `providers`
    """
    providers = config.get("providers") or {}

    if provider and provider.strip():
        return provider.strip().lower()

    if client and client.strip():
        c_norm = client.strip().lower()
        for p_name, p_cfg in providers.items():
            if not isinstance(p_cfg, dict) or not p_cfg.get("enabled", True):
                continue
            clients = [str(x).strip().lower() for x in (p_cfg.get("clients") or [])]
            if c_norm in clients or c_norm == p_name.lower():
                return p_name

    env_prov = os.environ.get("TOKENEFF_PROVIDER", "").strip().lower()
    if env_prov and env_prov in providers:
        return env_prov

    default_p = str(config.get("default_provider") or config.get("active_provider") or "").strip().lower()
    if default_p and default_p in providers:
        return default_p

    for p_name, p_cfg in providers.items():
        if isinstance(p_cfg, dict) and p_cfg.get("enabled", True):
            return p_name

    return default_p or "gemini"


def load_config(start_dir: Optional[Path] = None) -> ResolvedConfig:
    """Load effective configuration following project > global > default precedence."""
    global_cfg_path = _find_global_config_file() or get_global_config_path()
    project_root = find_project_root(start_dir)
    project_cfg_path = _find_project_config_file(project_root)

    global_raw: Optional[Dict[str, Any]] = None
    if global_cfg_path.is_file():
        global_raw = _read_config_file(global_cfg_path)

    if project_cfg_path is not None:
        project_raw = _read_config_file(project_cfg_path)
        mode = str(project_raw.get("override_mode", "bypass")).strip().lower()
        if mode == "merge" and global_raw is not None:
            base = _merge_with_schema_defaults(global_raw)
            merged = _deep_merge(base, project_raw)
            scope = "project+global"
        else:
            merged = _merge_with_schema_defaults(project_raw)
            scope = "project"
        return ResolvedConfig(
            data=merged,
            source_scope=scope,
            project_root=project_root,
            project_config_path=project_cfg_path,
            global_config_path=global_cfg_path,
        )

    if global_raw is not None:
        merged = _merge_with_schema_defaults(global_raw)
        return ResolvedConfig(
            data=merged,
            source_scope="global",
            project_root=project_root,
            project_config_path=None,
            global_config_path=global_cfg_path,
        )

    return ResolvedConfig(
        data=copy.deepcopy(DEFAULT_CONFIG),
        source_scope="default",
        project_root=project_root,
        project_config_path=None,
        global_config_path=global_cfg_path,
    )
