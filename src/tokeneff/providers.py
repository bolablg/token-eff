"""Provider-agnostic local CLI & HTTP API adapters using Python stdlib only."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


class ProviderUnavailableError(RuntimeError):
    """Raised when a model/backend/provider is unavailable, rate-limited, or missing."""

    def __init__(self, message: str, status_code: Optional[int] = None, *, backend_unavailable: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.backend_unavailable = backend_unavailable


@dataclass
class ProviderResponse:
    """Normalized LLM text generation response."""

    text: str
    usage: Dict[str, Any]
    backend: str = "api"


def _post_json(
    url: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
    timeout: int = 30,
) -> Dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise ProviderUnavailableError(
            f"HTTP {exc.code} from {url}: {err_body or exc.reason}",
            status_code=exc.code,
            backend_unavailable=exc.code == 401,
        ) from exc
    except urllib.error.URLError as exc:
        raise ProviderUnavailableError(f"Network error calling {url}: {exc.reason}", backend_unavailable=True) from exc
    except TimeoutError as exc:
        raise ProviderUnavailableError(f"Timeout calling {url}") from exc
    except json.JSONDecodeError as exc:
        raise ProviderUnavailableError(f"Invalid JSON from {url}: {exc}") from exc


def resolve_api_key(api_key_env: str, kind: str) -> str:
    """Resolve API key from environment variable or raise if required and missing."""
    env_name = (api_key_env or "").strip()
    if not env_name:
        return ""
    value = os.environ.get(env_name, "").strip()
    if not value and kind != "ollama":
        raise ProviderUnavailableError(f"Missing API key in environment variable {env_name}", backend_unavailable=True)
    return value


def call_cli_provider(
    *,
    cli_cfg: Dict[str, Any],
    model: str,
    prompt: str,
    system_prompt: str = "",
    timeout: int = 45,
) -> ProviderResponse:
    """Execute a local subscription CLI command (claude, codex, gemini, ollama, ...)."""
    cmd_name = str(cli_cfg.get("command") or "").strip()
    if not cmd_name:
        raise ProviderUnavailableError("CLI command is not configured for this provider", backend_unavailable=True)

    resolved_bin = shutil.which(cmd_name)
    if not resolved_bin:
        raise ProviderUnavailableError(f"CLI binary '{cmd_name}' not found on PATH", backend_unavailable=True)

    full_prompt = f"{system_prompt}\n\n{prompt}".strip() if system_prompt else prompt
    raw_args: List[str] = [str(a) for a in (cli_cfg.get("args") or [])]
    input_mode = str(cli_cfg.get("input_mode") or "stdin").strip().lower()

    formatted_args: List[str] = []
    prompt_in_args = False
    for arg in raw_args:
        if "{prompt}" in arg:
            prompt_in_args = True
        formatted = (
            arg.replace("{model}", model)
            .replace("{prompt}", full_prompt)
            .replace("{system_prompt}", system_prompt)
        )
        formatted_args.append(formatted)

    if input_mode == "arg" and not prompt_in_args:
        formatted_args.append(full_prompt)

    stdin_data: Optional[str] = None if input_mode == "arg" else full_prompt

    child_env = os.environ.copy()
    # Prevent spawned CLI child processes from re-triggering tokeneff coordination hooks
    child_env["TOKENEFF_CHILD"] = "1"
    for k, v in (cli_cfg.get("env") or {}).items():
        child_env[str(k)] = str(v)

    try:
        proc = subprocess.run(
            [resolved_bin, *formatted_args],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=child_env,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderUnavailableError(
            f"CLI '{cmd_name}' timed out after {timeout}s for model {model}"
        ) from exc
    except OSError as exc:
        raise ProviderUnavailableError(f"Failed executing CLI '{cmd_name}': {exc}", backend_unavailable=True) from exc

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:400]
        raise ProviderUnavailableError(
            f"CLI '{cmd_name}' exited with code {proc.returncode} for model {model}: {err}",
            backend_unavailable=any(marker in err.lower() for marker in (
                "operation not permitted (os error 1)", "permission denied (os error 13)",
            )),
        )

    text = (proc.stdout or "").strip()
    if not text:
        raise ProviderUnavailableError(f"CLI '{cmd_name}' returned empty output for model {model}")

    return ProviderResponse(text=text, usage={"backend": "cli", "command": cmd_name}, backend="cli")


def call_api_provider(
    *,
    kind: str,
    api_base: str,
    api_key_env: str,
    model: str,
    prompt: str,
    system_prompt: str = "",
    max_tokens: int = 1024,
    temperature: float = 0.1,
    timeout: int = 45,
) -> ProviderResponse:
    """Execute a completion request against the configured HTTP provider API."""
    kind_norm = kind.strip().lower()
    base = api_base.rstrip("/")
    if not base:
        raise ProviderUnavailableError(f"Missing api_base for {kind_norm} API backend", backend_unavailable=True)
    api_key = resolve_api_key(api_key_env, kind_norm)

    if kind_norm == "gemini":
        url = f"{base}/models/{model}:generateContent"
        payload: Dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
            },
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        headers = {"x-goog-api-key": api_key} if api_key else {}
        data = _post_json(url, payload, headers, timeout=timeout)
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderUnavailableError(f"Gemini returned no candidates for model {model}")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise ProviderUnavailableError(f"Gemini returned empty text for model {model}")
        return ProviderResponse(text=text, usage=data.get("usageMetadata") or {}, backend="api")

    if kind_norm == "anthropic":
        url = f"{base}/messages"
        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system_prompt:
            payload["system"] = system_prompt
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        data = _post_json(url, payload, headers, timeout=timeout)
        blocks = data.get("content") or []
        text = "".join(
            b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
        if not text:
            raise ProviderUnavailableError(f"Anthropic returned empty text for model {model}")
        return ProviderResponse(text=text, usage=data.get("usage") or {}, backend="api")

    if kind_norm in ("openai", "ollama", "openai_compat", "openai-compatible"):
        url = f"{base}/chat/completions"
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        payload = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        data = _post_json(url, payload, headers, timeout=timeout)
        choices = data.get("choices") or []
        if not choices:
            raise ProviderUnavailableError(f"{kind_norm} returned no choices for model {model}")
        msg = choices[0].get("message") or {}
        text = str(msg.get("content") or "").strip()
        if not text:
            raise ProviderUnavailableError(f"{kind_norm} returned empty text for model {model}")
        return ProviderResponse(text=text, usage=data.get("usage") or {}, backend="api")

    raise ProviderUnavailableError(f"Unsupported provider kind: {kind}")


def call_provider(
    *,
    backend: str = "api",
    kind: str,
    model: str,
    prompt: str,
    system_prompt: str = "",
    cli_cfg: Optional[Dict[str, Any]] = None,
    api_base: str = "",
    api_key_env: str = "",
    max_tokens: int = 1024,
    temperature: float = 0.1,
    timeout: int = 45,
) -> ProviderResponse:
    """Dispatch to either the local CLI subscription backend or HTTP API backend."""
    if backend == "cli":
        return call_cli_provider(
            cli_cfg=cli_cfg or {},
            model=model,
            prompt=prompt,
            system_prompt=system_prompt,
            timeout=timeout,
        )
    return call_api_provider(
        kind=kind,
        api_base=api_base,
        api_key_env=api_key_env,
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        max_tokens=max_tokens,
        temperature=temperature,
        timeout=timeout,
    )
