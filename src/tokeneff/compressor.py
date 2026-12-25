"""Pre-LLM compression and small-model summarization for logs, tests, and files."""

from __future__ import annotations

import re
import shutil
import subprocess
from time import perf_counter
from uuid import uuid4
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tokeneff.config import ResolvedConfig, resolve_provider_name
from tokeneff.metrics import record_summarize_metric
from tokeneff.providers import ProviderUnavailableError
from tokeneff.router import CallerFn, call_with_fallback

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ERROR_LINE_RE = re.compile(
    r"(error|fail|failed|exception|traceback|panic|fatal|assert|warning|warn:|exit code|stderr)",
    re.IGNORECASE,
)


@dataclass
class SummarizeResult:
    """Output from compressing and optionally summarizing text with a small model."""

    summary: str
    used_llm: bool
    provider: str = ""
    backend: str = ""
    model: str = ""
    tier: str = "small"
    raw_chars: int = 0
    compressed_chars: int = 0
    returned_chars: int = 0
    fallback_note: str = ""
    attempts: List[str] = field(default_factory=list)
    performance: Dict[str, Any] = field(default_factory=dict)


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences."""
    return _ANSI_RE.sub("", text)


def deterministic_compress(text: str, max_chars: int = 12000) -> str:
    """Reduce log/test noise before sending to a small model (or when offline).

    - Strips ANSI escape codes and carriage-return progress overwrites.
    - Collapses consecutive identical lines.
    - If longer than max_chars, keeps head, all error/warning context windows, and tail.
    """
    cleaned = strip_ansi(text).replace("\r\n", "\n")
    # Handle CR-based progress bars by keeping the last segment on each line
    normalized_lines: List[str] = []
    for raw_line in cleaned.split("\n"):
        if "\r" in raw_line:
            raw_line = raw_line.split("\r")[-1]
        normalized_lines.append(raw_line.rstrip())

    deduped: List[str] = []
    prev: Optional[str] = None
    repeat_count = 0
    for line in normalized_lines:
        if line == prev:
            repeat_count += 1
            continue
        if repeat_count > 0:
            deduped.append(f"... [repeated {repeat_count} more times]")
            repeat_count = 0
        deduped.append(line)
        prev = line
    if repeat_count > 0:
        deduped.append(f"... [repeated {repeat_count} more times]")

    joined = "\n".join(deduped).strip()
    if len(joined) <= max_chars:
        return joined

    # Preserve head, error windows, and tail within budget
    lines = joined.splitlines()
    selected_indices = set(range(min(25, len(lines))))
    tail_start = max(0, len(lines) - 45)
    selected_indices.update(range(tail_start, len(lines)))

    for idx, line in enumerate(lines):
        if _ERROR_LINE_RE.search(line):
            for w in range(max(0, idx - 2), min(len(lines), idx + 5)):
                selected_indices.add(w)

    ordered = sorted(selected_indices)
    out_lines: List[str] = []
    last_idx = -1
    total_len = 0
    for idx in ordered:
        if last_idx != -1 and idx > last_idx + 1:
            marker = f"... [{idx - last_idx - 1} lines omitted] ..."
            out_lines.append(marker)
            total_len += len(marker) + 1
        line = lines[idx]
        if total_len + len(line) + 1 > max_chars:
            out_lines.append("... [truncated to max_chars budget] ...")
            break
        out_lines.append(line)
        total_len += len(line) + 1
        last_idx = idx

    return "\n".join(out_lines)


def summarize_text(
    resolved_cfg: ResolvedConfig,
    raw_text: str,
    *,
    task: str = "read_logs",
    focus: str = "",
    provider_override: Optional[str] = None,
    client_override: Optional[str] = None,
    force_llm: bool = False,
    project_root: Optional[Path] = None,
    record_metrics: bool = True,
    caller: Optional[CallerFn] = None,
    command_ms: float = 0.0,
    command_exit_code: Optional[int] = None,
) -> SummarizeResult:
    """Compress raw_text and summarize it via the configured small-model chain."""
    started = perf_counter()
    comp_cfg = resolved_cfg.data.get("compression") or {}
    min_chars = int(comp_cfg.get("min_chars_for_llm", 2400))
    max_input_chars = int(comp_cfg.get("max_input_chars_to_small_model", 32000))
    eff_root = project_root or resolved_cfg.project_root

    raw_chars = len(raw_text)
    compressed = deterministic_compress(raw_text, max_chars=max_input_chars)
    compressed_chars = len(compressed)
    compression_ms = (perf_counter() - started) * 1000
    model_ms = 0.0
    prompt_chars = 0

    def finish(out: SummarizeResult, outcome: str, attempts=None, skipped=None) -> SummarizeResult:
        records = attempts or []
        out.performance = {
            "version": 1,
            "trace_id": uuid4().hex,
            "scope": resolved_cfg.source_scope,
            "requested_provider": resolve_provider_name(resolved_cfg.data, provider=provider_override, client=client_override),
            "outcome": outcome,
            "tier": out.tier,
            "min_chars_for_llm": min_chars,
            "max_input_chars": max_input_chars,
            "force_llm": force_llm,
            "skipped_candidates": skipped or [],
            "elapsed_ms": round(command_ms + (perf_counter() - started) * 1000, 3),
            "command_ms": round(command_ms, 3),
            "command_exit_code": command_exit_code,
            "compression_ms": round(compression_ms, 3),
            "model_ms": round(model_ms, 3),
            "raw_chars": raw_chars,
            "compressed_chars": compressed_chars,
            "returned_chars": out.returned_chars,
            "fallback_note_chars": len(out.fallback_note),
            "prompt_chars_per_attempt": prompt_chars,
            "attempts": [
                {key: getattr(a, key) for key in (
                    "provider", "backend", "model", "success", "elapsed_ms",
                    "error_category", "input_tokens", "output_tokens",
                )} for a in records
            ],
        }
        if record_metrics:
            record_summarize_metric(
                project_root=eff_root, task=task, provider=out.provider,
                backend=out.backend or "local",
                model=out.model or ("below-threshold" if outcome == "below_threshold" else "deterministic-fallback"),
                used_llm=out.used_llm, raw_chars=raw_chars,
                compressed_chars=compressed_chars, returned_chars=out.returned_chars,
                attempts_count=len(records), trace=out.performance,
            )
        return out

    if not force_llm and compressed_chars <= min_chars:
        out = SummarizeResult(
            summary=compressed,
            used_llm=False,
            tier="none (below threshold)",
            raw_chars=raw_chars,
            compressed_chars=compressed_chars,
            returned_chars=compressed_chars,
        )
        return finish(out, "below_threshold")

    system_prompt = (
        "You are a concise engineering log/test/code reader assisting a senior reasoning model. "
        "Extract ONLY factual signals: status (pass/fail), exact error messages, failing test names, "
        "file paths with line numbers, and root cause clues. Omit boilerplate and prose."
    )
    focus_clause = f"\nFocus requested: {focus}\n" if focus else "\n"
    user_prompt = (
        f"Task type: {task}.{focus_clause}"
        f"Summarize the following output in <= 25 bullet lines:\n\n{compressed}"
    )

    prompt_chars = len(system_prompt) + len(user_prompt)
    model_started = perf_counter()
    try:
        res = call_with_fallback(
            resolved_cfg,
            task,
            user_prompt,
            system_prompt=system_prompt,
            provider_override=provider_override,
            client_override=client_override,
            max_tokens=900,
            temperature=0.0,
            caller=caller,
        )
        model_ms = (perf_counter() - model_started) * 1000
        out = SummarizeResult(
            summary=res.text,
            used_llm=True,
            provider=res.provider,
            backend=res.backend,
            model=res.model,
            tier=res.tier,
            raw_chars=raw_chars,
            compressed_chars=compressed_chars,
            returned_chars=len(res.text),
            attempts=[
                f"{a.provider}/{a.backend}/{a.model}:{'ok' if a.success else a.error}"
                for a in res.attempts
            ],
        )
        return finish(out, "llm_success", res.attempts, res.skipped_candidates)
    except ProviderUnavailableError as exc:
        model_ms = (perf_counter() - model_started) * 1000
        excerpt = deterministic_compress(compressed, max_chars=min(4000, max_input_chars))
        out = SummarizeResult(
            summary=excerpt,
            used_llm=False,
            tier="small (deterministic fallback)",
            raw_chars=raw_chars,
            compressed_chars=compressed_chars,
            returned_chars=len(excerpt),
            fallback_note=str(exc),
            attempts=[f"{a.provider}/{a.backend}/{a.model}:{a.error}" for a in getattr(exc, "attempts", [])],
        )
        return finish(out, "deterministic_fallback", getattr(exc, "attempts", []), getattr(exc, "skipped_candidates", []))


def run_and_summarize(
    resolved_cfg: ResolvedConfig,
    command: str,
    *,
    cwd: Optional[Path] = None,
    task: str = "read_tests",
    focus: str = "",
    provider_override: Optional[str] = None,
    client_override: Optional[str] = None,
    force_llm: bool = False,
    caller: Optional[CallerFn] = None,
) -> Tuple[int, SummarizeResult]:
    """Execute a shell command (optionally via rtk) and return (exit_code, SummarizeResult)."""
    comp_cfg = resolved_cfg.data.get("compression") or {}
    prefer_rtk = bool(comp_cfg.get("prefer_rtk", True))
    exec_cmd = command
    if prefer_rtk and shutil.which("rtk") and not command.lstrip().startswith("rtk "):
        # Use rtk only for common dev commands when safe; plain shell otherwise
        first_tok = command.strip().split()[0] if command.strip() else ""
        if first_tok in {"git", "pytest", "npm", "pnpm", "cargo", "go", "vitest", "jest", "ruff"}:
            exec_cmd = f"rtk {command}"

    command_started = perf_counter()
    proc = subprocess.run(
        exec_cmd,
        shell=True,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    command_ms = (perf_counter() - command_started) * 1000
    combined = ""
    if proc.stdout:
        combined += proc.stdout
    if proc.stderr:
        combined += ("\n[stderr]\n" if combined else "[stderr]\n") + proc.stderr
    header = f"$ {command}\nexit_code={proc.returncode}\n"
    result = summarize_text(
        resolved_cfg,
        header + combined,
        task=task,
        focus=focus,
        provider_override=provider_override,
        client_override=client_override,
        force_llm=force_llm,
        project_root=resolved_cfg.project_root or cwd,
        caller=caller,
        command_ms=command_ms,
        command_exit_code=proc.returncode,
    )
    return proc.returncode, result
