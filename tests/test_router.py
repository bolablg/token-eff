"""Tests for provider-entry-point routing, CLI-first backends, and fallback chains."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

from tokeneff.config import DEFAULT_CONFIG, ResolvedConfig
from tokeneff.providers import ProviderResponse, ProviderUnavailableError, call_cli_provider
from tokeneff.router import call_with_fallback, resolve_candidates, resolve_tier


def _make_cfg(cross_provider: bool = False) -> ResolvedConfig:
    data = copy.deepcopy(DEFAULT_CONFIG)
    data["cross_provider_fallback"] = cross_provider
    return ResolvedConfig(
        data=data,
        source_scope="default",
        project_root=None,
        project_config_path=None,
        global_config_path=Path("/tmp/nonexistent.json"),
    )


class RouterTests(unittest.TestCase):
    def test_provider_entry_point_stays_within_provider_by_default(self) -> None:
        cfg = _make_cfg(cross_provider=False)
        self.assertEqual(resolve_tier(cfg.data, "read_logs"), "small")
        self.assertEqual(resolve_tier(cfg.data, "architecture_plan"), "reasoning")

        gemini_cands = resolve_candidates(cfg.data, "read_logs", provider_override="gemini")
        self.assertTrue(all(c.provider == "gemini" for c in gemini_cands))
        self.assertEqual(
            [(c.backend, c.model) for c in gemini_cands],
            [
                ("cli", "gemini-3.5-flash-lite"),
                ("cli", "gemini-3.8-flash"),
                ("cli", "flash-lite"),
                ("api", "gemini-3.5-flash-lite"),
                ("api", "gemini-3.8-flash"),
                ("api", "flash-lite"),
            ],
        )

        claude_cands = resolve_candidates(cfg.data, "read_tests", client_override="claude-code")
        self.assertTrue(all(c.provider == "claude" for c in claude_cands))
        codex_cands = resolve_candidates(cfg.data, "read_tests", client_override="codex")
        self.assertTrue(all(c.provider == "codex" for c in codex_cands))

    def test_cli_first_falls_back_within_cli_then_to_api(self) -> None:
        cfg = _make_cfg()
        seen = []

        def fake_caller(**kwargs):
            seen.append((kwargs["backend"], kwargs["model"]))
            if kwargs["backend"] == "cli":
                raise ProviderUnavailableError("CLI rate limited")
            return ProviderResponse(text="ok summary", usage={}, backend="api")

        res = call_with_fallback(
            cfg, "read_tests", "test log", client_override="claude", caller=fake_caller
        )
        self.assertEqual(res.provider, "claude")
        self.assertEqual(res.backend, "api")
        self.assertEqual(res.model, "claude-haiku-5-5")
        self.assertEqual(
            seen,
            [
                ("cli", "claude-haiku-5-5"),
                ("cli", "haiku"),
                ("api", "claude-haiku-5-5"),
            ],
        )

    def test_all_models_failing_raises(self) -> None:
        cfg = _make_cfg(cross_provider=False)

        def always_fail(**kwargs):
            raise ProviderUnavailableError("down")

        with self.assertRaises(ProviderUnavailableError):
            call_with_fallback(cfg, "small", "hello", provider_override="codex", caller=always_fail)

    def test_call_cli_provider_sets_child_env_and_stdin(self) -> None:
        resp = call_cli_provider(
            cli_cfg={
                "command": sys.executable,
                "args": [
                    "-c",
                    "import os, sys; print(os.environ.get('TOKENEFF_CHILD') + ':' + sys.stdin.read().strip())",
                ],
                "input_mode": "stdin",
            },
            model="test-model",
            prompt="hello-cli",
        )
        self.assertEqual(resp.backend, "cli")
        self.assertEqual(resp.text, "1:hello-cli")


if __name__ == "__main__":
    unittest.main()
