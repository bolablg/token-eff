"""Content-free performance trace helpers; token estimates are not billing data."""

import math
from typing import Any, Dict, List


def error_category(exc: Exception) -> str:
    """Classify errors without persisting provider text (which may contain input)."""
    status = getattr(exc, "status_code", None)
    message = str(exc).lower()
    if status in (401, 403) or "permission denied" in message or "operation not permitted" in message:
        return "access_denied"
    if status == 429 or "rate limit" in message:
        return "rate_limited"
    if "timed out" in message or "timeout" in message:
        return "timeout"
    if "not found" in message or "not configured" in message or "missing api key" in message:
        return "missing_capability"
    if (status is not None and status >= 500) or "network error" in message:
        return "transient"
    if status in (400, 404, 422):
        return "invalid_request"
    return "provider_error"


def token_usage(usage: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize reported OpenAI/Anthropic/Gemini counts; missing stays unknown."""
    def count(*keys):
        for key in keys:
            value = usage.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return None

    return {
        "input_tokens": count("input_tokens", "prompt_tokens", "promptTokenCount"),
        "output_tokens": count("output_tokens", "completion_tokens", "candidatesTokenCount"),
    }


def summarize_performance(traces: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Describe observed latency and routing problems without claiming causality."""
    durations = sorted(t["elapsed_ms"] for t in traces)
    attempts = [a for t in traces for a in t["attempts"]]
    failed = [a for a in attempts if not a["success"]]
    by_candidate = {}
    for a in attempts:
        key = (a["provider"], a["backend"], a["model"])
        group = by_candidate.setdefault(key, {"attempts": 0, "failures": 0, "elapsed_ms": 0.0})
        group["attempts"] += 1
        group["failures"] += int(not a["success"])
        group["elapsed_ms"] += a["elapsed_ms"]
    fallback_runs = sum(t["outcome"] == "deterministic_fallback" for t in traces)
    expanded = sum(t["returned_chars"] >= t["raw_chars"] and t["raw_chars"] > 0 for t in traces)
    diagnostic_chars = sum(t.get("fallback_note_chars", 0) for t in traces)
    skipped = sum(len(t.get("skipped_candidates", [])) for t in traces)
    notes = []
    if failed:
        notes.append("Failed candidates add latency; inspect by_candidate and attempt error_category before reordering the fallback chain.")
    if skipped:
        notes.append("Candidates on unavailable backends were skipped; inspect skipped_candidates and backend cooldown settings.")
    if fallback_runs:
        notes.append("Some runs exhausted the model chain and returned deterministic excerpts; these are not zero-cost LLM skips.")
    if expanded:
        notes.append("Some outputs did not reduce context size; review the input threshold and summary length.")
    if diagnostic_chars:
        notes.append("Fallback notes add output beyond the summary; include this diagnostic overhead when assessing central-model context savings.")
    if attempts and any(a["input_tokens"] is None or a["output_tokens"] is None for a in attempts):
        notes.append("Provider token usage is incomplete (common for CLI calls); character estimates cannot establish net token or monetary savings.")
    if not traces:
        notes.append("No timed runs in this window yet; older efficiency events have no performance trace.")
    return {
        "traced_runs": len(traces),
        "avg_elapsed_ms": round(sum(durations) / len(durations), 3) if durations else None,
        "p50_elapsed_ms": durations[math.ceil(len(durations) * .5) - 1] if durations else None,
        "p95_elapsed_ms": durations[math.ceil(len(durations) * .95) - 1] if durations else None,
        "failed_attempts": len(failed),
        "skipped_candidates": skipped,
        "failed_attempt_ms": round(sum(a["elapsed_ms"] for a in failed), 3),
        "deterministic_fallback_runs": fallback_runs,
        "below_threshold_runs": sum(t["outcome"] == "below_threshold" for t in traces),
        "no_context_reduction_runs": expanded,
        "fallback_note_chars": diagnostic_chars,
        "usage_reported_attempts": sum(a["input_tokens"] is not None and a["output_tokens"] is not None for a in attempts),
        "attempts": len(attempts),
        "reported_input_tokens": sum(a["input_tokens"] or 0 for a in attempts),
        "reported_output_tokens": sum(a["output_tokens"] or 0 for a in attempts),
        "by_candidate": [dict(provider=k[0], backend=k[1], model=k[2], **v) for k, v in by_candidate.items()],
        "diagnostics": notes,
        "coverage": "TokenEff summarization only; host central-model usage, quality, and downstream rework are not observed.",
    }
