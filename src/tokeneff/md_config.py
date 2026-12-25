"""Human-friendly Markdown configuration parser and renderer for `tokeneff.md`."""

from __future__ import annotations

import copy
import shlex
from typing import Any, Dict, List


def _strip_ticks(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s.startswith("`") and s.endswith("`"):
        return s[1:-1].strip()
    return s


def _parse_bool(val: str) -> bool:
    v = _strip_ticks(val).lower()
    if v in ("true", "yes", "on", "1"):
        return True
    if v in ("false", "no", "off", "0"):
        return False
    raise ValueError(f"Invalid boolean value in tokeneff.md: {val!r}")


def _parse_csv(val: str) -> List[str]:
    # Strip backticks per item first; also handle single-wrapped "`a, b`" lists
    raw_items = [part.strip() for part in val.split(",")]
    if len(raw_items) > 1 and raw_items[0].startswith("`") and not raw_items[0].endswith("`") and raw_items[-1].endswith("`"):
        raw_items = [part.strip() for part in _strip_ticks(val).split(",")]
    return [_strip_ticks(x) for x in raw_items if _strip_ticks(x)]


def parse_tokeneff_md(text: str) -> Dict[str, Any]:
    """Parse a `tokeneff.md` document into a partial config dictionary.

    Sections recognized (case-insensitive):
    - `## Settings`
    - `## Task Routing`
    - `## Providers` with `### <provider_name>` subsections
    """
    result: Dict[str, Any] = {}
    settings_coord: Dict[str, Any] = {}
    settings_comp: Dict[str, Any] = {}
    task_routing: Dict[str, str] = {}
    providers: Dict[str, Dict[str, Any]] = {}

    section = ""
    current_provider: str = ""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(">") or line.startswith("<!--"):
            continue

        if line.startswith("## "):
            heading = line[3:].strip().lower()
            current_provider = ""
            if "setting" in heading:
                section = "settings"
            elif "task" in heading or "routing" in heading:
                section = "task_routing"
            elif "provider" in heading:
                section = "providers"
            else:
                section = ""
            continue

        if line.startswith("### ") and section == "providers":
            current_provider = _strip_ticks(line[4:]).lower()
            if current_provider:
                kind_map = {
                    "gemini": "gemini",
                    "anthropic": "anthropic",
                    "claude": "anthropic",
                    "openai": "openai",
                    "codex": "openai",
                    "ollama": "ollama",
                }
                providers.setdefault(
                    current_provider,
                    {
                        "enabled": True,
                        "kind": kind_map.get(current_provider, "openai_compat"),
                        "backend_priority": ["cli", "api"],
                        "clients": [current_provider],
                        "cli": {"command": "", "args": [], "input_mode": "stdin", "env": {}},
                        "api": {"api_base": "", "api_key_env": ""},
                        "tiers": {},
                        "subagent_hints": {},
                    },
                )
            continue

        if not (line.startswith("- ") or line.startswith("* ")):
            continue
        body = line[2:].strip()
        if ":" not in body:
            continue
        raw_key, raw_val = body.split(":", 1)
        key = _strip_ticks(raw_key).lower().replace(" ", "_")
        val = _strip_ticks(raw_val)

        if section == "settings":
            if key in ("override_mode", "default_provider"):
                result[key] = val.lower()
            elif key == "cross_provider_fallback":
                result[key] = _parse_bool(val)
            elif key in ("lock_ttl_seconds", "log_retention_days", "metrics_retention_days", "max_history_events"):
                settings_coord[key] = int(val)
            elif key in ("coordination_enabled", "enabled"):
                settings_coord["enabled"] = _parse_bool(val)
            elif key in ("release_on_stop", "semantic_conflict_check"):
                settings_coord[key] = _parse_bool(val)
            elif key == "default_lock_mode":
                settings_coord[key] = val.lower()
            elif key == "prefer_rtk":
                settings_comp[key] = _parse_bool(val)
            elif key in ("min_chars_for_llm", "max_input_chars_to_small_model", "timeout_seconds", "backend_cooldown_seconds"):
                settings_comp[key] = int(val)

        elif section == "task_routing":
            if key and val:
                task_routing[key] = val.lower()

        elif section == "providers" and current_provider:
            p = providers[current_provider]
            if key == "enabled":
                p["enabled"] = _parse_bool(val)
            elif key == "kind":
                p["kind"] = val.lower()
            elif key == "clients":
                p["clients"] = [c.lower() for c in _parse_csv(raw_val)]
            elif key == "backend_priority":
                p["backend_priority"] = [b.lower() for b in _parse_csv(raw_val)]
            elif key == "cli_command":
                tokens = shlex.split(val)
                if tokens:
                    p["cli"]["command"] = tokens[0]
                    p["cli"]["args"] = tokens[1:]
            elif key in ("cli_input", "input_mode"):
                p["cli"]["input_mode"] = val.lower()
            elif key == "api_base":
                p["api"]["api_base"] = val
            elif key == "api_key_env":
                p["api"]["api_key_env"] = val
            elif key in ("small_hint", "coding_hint", "reasoning_hint"):
                tier_name = key.removesuffix("_hint") if hasattr(key, "removesuffix") else key[:-5]
                p["subagent_hints"][tier_name] = val
            else:
                # Any other key under a provider (small, coding, reasoning, or custom tier)
                p["tiers"][key] = _parse_csv(raw_val)

    if settings_coord:
        result["coordination"] = settings_coord
    if settings_comp:
        result["compression"] = settings_comp
    if task_routing:
        result["task_routing"] = task_routing
    if providers:
        result["providers"] = providers
    return result


def _format_cli_command(cli_cfg: Dict[str, Any]) -> str:
    cmd = str(cli_cfg.get("command") or "").strip()
    args = [str(a) for a in (cli_cfg.get("args") or [])]
    if not cmd:
        return ""
    parts = [cmd, *args]
    rendered = []
    for tok in parts:
        if any(ch.isspace() for ch in tok):
            rendered.append(shlex.quote(tok))
        else:
            rendered.append(tok)
    return " ".join(rendered)


def render_tokeneff_md(cfg: Dict[str, Any]) -> str:
    """Render a configuration dictionary as a clean, human-editable `tokeneff.md`."""
    c = copy.deepcopy(cfg)
    coord = c.get("coordination") or {}
    comp = c.get("compression") or {}
    routing = c.get("task_routing") or {}
    providers = c.get("providers") or {}

    lines: List[str] = [
        "# tokeneff Configuration",
        "",
        "> Project-level `tokeneff.md` bypasses computer-level (`~/.tokeneff/tokeneff.md`) by default.",
        "> Edit model lists, CLI commands, or providers directly in plain Markdown—no JSON required.",
        "",
        "## Settings",
        f"- override_mode: {c.get('override_mode', 'bypass')}",
        f"- default_provider: {c.get('default_provider', 'gemini')}",
        f"- cross_provider_fallback: {'true' if c.get('cross_provider_fallback', False) else 'false'}",
        f"- coordination_enabled: {'true' if coord.get('enabled', True) else 'false'}",
        f"- lock_ttl_seconds: {coord.get('lock_ttl_seconds', 1800)}",
        f"- log_retention_days: {coord.get('log_retention_days', 1)}",
        f"- metrics_retention_days: {coord.get('metrics_retention_days', 30)}",
        f"- max_history_events: {coord.get('max_history_events', 10000)}",
        f"- release_on_stop: {'true' if coord.get('release_on_stop', True) else 'false'}",
        f"- semantic_conflict_check: {'true' if coord.get('semantic_conflict_check', False) else 'false'}",
        f"- default_lock_mode: {coord.get('default_lock_mode', 'shared_intent')}",
        f"- prefer_rtk: {'true' if comp.get('prefer_rtk', True) else 'false'}",
        f"- min_chars_for_llm: {comp.get('min_chars_for_llm', 2400)}",
        f"- max_input_chars_to_small_model: {comp.get('max_input_chars_to_small_model', 32000)}",
        f"- timeout_seconds: {comp.get('timeout_seconds', 45)}",
        f"- backend_cooldown_seconds: {comp.get('backend_cooldown_seconds', 30)}",
        "",
        "## Task Routing",
    ]
    for task_name, tier in routing.items():
        lines.append(f"- {task_name}: {tier}")

    lines.extend(["", "## Providers", ""])
    for p_name, p_cfg in providers.items():
        if not isinstance(p_cfg, dict):
            continue
        cli_cfg = p_cfg.get("cli") or {}
        api_cfg = p_cfg.get("api") or {}
        tiers = p_cfg.get("tiers") or {}
        hints = p_cfg.get("subagent_hints") or {}

        lines.append(f"### {p_name}")
        lines.append(f"- enabled: {'true' if p_cfg.get('enabled', True) else 'false'}")
        lines.append(f"- kind: {p_cfg.get('kind', p_name)}")
        lines.append(f"- clients: {', '.join(str(x) for x in (p_cfg.get('clients') or []))}")
        lines.append(f"- backend_priority: {', '.join(str(x) for x in (p_cfg.get('backend_priority') or ['cli', 'api']))}")
        cli_str = _format_cli_command(cli_cfg)
        if cli_str:
            lines.append(f"- cli_command: {cli_str}")
        lines.append(f"- cli_input: {cli_cfg.get('input_mode', 'stdin')}")
        if api_cfg.get("api_base"):
            lines.append(f"- api_base: {api_cfg['api_base']}")
        if api_cfg.get("api_key_env") is not None:
            lines.append(f"- api_key_env: {api_cfg.get('api_key_env', '')}")
        for tier_name, models in tiers.items():
            lines.append(f"- {tier_name}: {', '.join(str(m) for m in (models or []))}")
        for hint_tier, hint_text in hints.items():
            if hint_text:
                lines.append(f"- {hint_tier}_hint: {hint_text}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
