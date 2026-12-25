"""Provider-entry-point router with CLI-first + API fallback and per-tier model chains."""

from __future__ import annotations

from dataclasses import dataclass, field
from time import monotonic, perf_counter
import hashlib
import json
import os
from typing import Any, Callable, Dict, List, Optional

from tokeneff.config import ResolvedConfig, normalize_tier, resolve_provider_name
from tokeneff.providers import ProviderResponse, ProviderUnavailableError, call_provider
from tokeneff.performance import error_category, token_usage


@dataclass
class ModelCandidate:
    """Single resolved (provider, backend, model) execution candidate."""

    provider: str
    backend: str  # "cli" or "api"
    kind: str
    model: str
    tier: str
    cli_cfg: Dict[str, Any] = field(default_factory=dict)
    api_base: str = ""
    api_key_env: str = ""


@dataclass
class AttemptRecord:
    """Outcome of a single candidate invocation attempt."""

    provider: str
    backend: str
    model: str
    success: bool
    error: str = ""
    elapsed_ms: float = 0.0
    error_category: str = ""
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None


@dataclass
class RouteResult:
    """Successful routed LLM response including fallback telemetry."""

    text: str
    provider: str
    backend: str
    model: str
    tier: str
    scope: str
    usage: Dict[str, Any] = field(default_factory=dict)
    attempts: List[AttemptRecord] = field(default_factory=list)
    skipped_candidates: List[Dict[str, str]] = field(default_factory=list)


CallerFn = Callable[..., ProviderResponse]

# Process-local only: persistent MCP servers avoid repeatedly probing a known
# unavailable backend. No credentials, errors, or cache state are written to disk.
_BACKEND_FAILURES: Dict[str, tuple] = {}


def _backend_key(candidate: ModelCandidate) -> str:
    state = {
        "provider": candidate.provider, "backend": candidate.backend, "kind": candidate.kind,
        "cli": candidate.cli_cfg, "api_base": candidate.api_base,
        "api_key_env": candidate.api_key_env,
        "api_key": os.environ.get(candidate.api_key_env, ""),
        "path": os.environ.get("PATH", ""),
    }
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def resolve_tier(config: Dict[str, Any], task_or_tier: str) -> str:
    """Map a task name (e.g. 'read_logs') or tier alias ('basic') to canonical tier."""
    key = task_or_tier.strip().lower()
    task_routing = config.get("task_routing") or {}
    if key in task_routing:
        return normalize_tier(str(task_routing[key]))
    return normalize_tier(key)


def _provider_candidates(p_name: str, p_cfg: Dict[str, Any], tier: str) -> List[ModelCandidate]:
    tiers = p_cfg.get("tiers") or {}
    models = tiers.get(tier) or []
    if not isinstance(models, list):
        return []

    kind = str(p_cfg.get("kind") or p_name)
    cli_cfg = dict(p_cfg.get("cli") or {})
    api_cfg = dict(p_cfg.get("api") or {})
    # Support flat api_base / api_key_env as well as nested api: {...}
    api_base = str(api_cfg.get("api_base") or p_cfg.get("api_base") or "")
    api_key_env = str(api_cfg.get("api_key_env") or p_cfg.get("api_key_env") or "")

    raw_backends = p_cfg.get("backend_priority") or ["cli", "api"]
    backends = [str(b).strip().lower() for b in raw_backends if str(b).strip().lower() in ("cli", "api")]
    if not backends:
        backends = ["cli", "api"]

    candidates: List[ModelCandidate] = []
    # Exhaust all models on the preferred backend (e.g., local CLI subscription)
    # before falling back to the secondary backend (e.g., HTTP API).
    for backend in backends:
        for m in models:
            model_name = str(m).strip()
            if not model_name:
                continue
            candidates.append(
                ModelCandidate(
                    provider=p_name,
                    backend=backend,
                    kind=kind,
                    model=model_name,
                    tier=tier,
                    cli_cfg=cli_cfg,
                    api_base=api_base,
                    api_key_env=api_key_env,
                )
            )
    return candidates


def resolve_candidates(
    config: Dict[str, Any],
    task_or_tier: str,
    *,
    provider_override: Optional[str] = None,
    client_override: Optional[str] = None,
    allow_provider_fallback: Optional[bool] = None,
) -> List[ModelCandidate]:
    """Resolve ordered ModelCandidate objects for the target provider and tier.

    The target provider is the entry point. Cross-provider fallback is OFF by
    default unless `allow_provider_fallback=True` or config sets
    `"cross_provider_fallback": true`.
    """
    tier = resolve_tier(config, task_or_tier)
    providers = config.get("providers") or {}
    target_provider = resolve_provider_name(
        config,
        provider=provider_override,
        client=client_override,
    )

    cross_fallback = (
        bool(config.get("cross_provider_fallback", False))
        if allow_provider_fallback is None
        else allow_provider_fallback
    )

    provider_order: List[str] = []
    if target_provider and target_provider in providers:
        provider_order.append(target_provider)
    if cross_fallback:
        for p_name, p_cfg in providers.items():
            if p_name not in provider_order and isinstance(p_cfg, dict) and p_cfg.get("enabled", True):
                provider_order.append(p_name)

    candidates: List[ModelCandidate] = []
    for p_name in provider_order:
        p_cfg = providers.get(p_name)
        if not isinstance(p_cfg, dict) or not p_cfg.get("enabled", True):
            continue
        candidates.extend(_provider_candidates(p_name, p_cfg, tier))
    return candidates


def call_with_fallback(
    resolved_cfg: ResolvedConfig,
    task_or_tier: str,
    prompt: str,
    *,
    system_prompt: str = "",
    provider_override: Optional[str] = None,
    client_override: Optional[str] = None,
    allow_provider_fallback: Optional[bool] = None,
    max_tokens: int = 1024,
    temperature: float = 0.1,
    timeout: Optional[int] = None,
    caller: Optional[CallerFn] = None,
) -> RouteResult:
    """Invoke the first available model/backend in the provider's tier list."""
    cfg = resolved_cfg.data
    target_provider = resolve_provider_name(
        cfg,
        provider=provider_override,
        client=client_override,
    )
    candidates = resolve_candidates(
        cfg,
        task_or_tier,
        provider_override=target_provider,
        client_override=client_override,
        allow_provider_fallback=allow_provider_fallback,
    )
    if not candidates:
        tier = resolve_tier(cfg, task_or_tier)
        raise ProviderUnavailableError(
            f"No models configured for provider '{target_provider}' tier '{tier}' "
            f"(scope={resolved_cfg.source_scope})"
        )

    eff_timeout = timeout or int((cfg.get("compression") or {}).get("timeout_seconds", 45))
    invoke = caller or call_provider
    attempts: List[AttemptRecord] = []
    skipped: List[Dict[str, str]] = []
    unavailable: Dict[str, str] = {}
    cooldown = max(0, int((cfg.get("compression") or {}).get("backend_cooldown_seconds", 30)))
    # Injected callers have no real backend to cache and remain isolated in tests.
    use_cache = caller is None and cooldown > 0
    now = monotonic()
    for key, (expires, _) in list(_BACKEND_FAILURES.items()):
        if expires <= now:
            _BACKEND_FAILURES.pop(key, None)

    for cand in candidates:
        key = _backend_key(cand)
        reason = unavailable.get(key)
        if reason is None and use_cache and key in _BACKEND_FAILURES:
            reason = _BACKEND_FAILURES[key][1]
        if reason is not None:
            skipped.append({"provider": cand.provider, "backend": cand.backend,
                            "model": cand.model, "reason": reason})
            continue
        started = perf_counter()
        try:
            resp = invoke(
                backend=cand.backend,
                kind=cand.kind,
                model=cand.model,
                prompt=prompt,
                system_prompt=system_prompt,
                cli_cfg=cand.cli_cfg,
                api_base=cand.api_base,
                api_key_env=cand.api_key_env,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout=eff_timeout,
            )
            attempts.append(
                AttemptRecord(
                    provider=cand.provider,
                    backend=cand.backend,
                    model=cand.model,
                    success=True,
                    elapsed_ms=round((perf_counter() - started) * 1000, 3),
                    **token_usage(resp.usage),
                )
            )
            return RouteResult(
                text=resp.text,
                provider=cand.provider,
                backend=getattr(resp, "backend", cand.backend) or cand.backend,
                model=cand.model,
                tier=cand.tier,
                scope=resolved_cfg.source_scope,
                usage=resp.usage,
                attempts=attempts,
                skipped_candidates=skipped,
            )
        except ProviderUnavailableError as exc:
            attempts.append(
                AttemptRecord(
                    provider=cand.provider,
                    backend=cand.backend,
                    model=cand.model,
                    success=False,
                    error=str(exc),
                    elapsed_ms=round((perf_counter() - started) * 1000, 3),
                    error_category=error_category(exc),
                )
            )
            if exc.backend_unavailable:
                unavailable[key] = error_category(exc)
                if use_cache:
                    if len(_BACKEND_FAILURES) >= 128:
                        _BACKEND_FAILURES.pop(next(iter(_BACKEND_FAILURES)))
                    _BACKEND_FAILURES[key] = (monotonic() + cooldown, error_category(exc))

    summary = "; ".join(f"{a.provider}/{a.backend}/{a.model}: {a.error}" for a in attempts)
    if skipped:
        summary += f"; skipped {len(skipped)} candidates on unavailable backends"
    error = ProviderUnavailableError(f"All fallback candidates failed for '{target_provider}': {summary}")
    error.attempts = attempts
    error.skipped_candidates = skipped
    raise error
