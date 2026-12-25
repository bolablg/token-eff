"""Avoid small-input offloads and redundant probes of unavailable backends."""

import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tokeneff.compressor import summarize_text
from tokeneff.config import DEFAULT_CONFIG, ResolvedConfig
from tokeneff.md_config import parse_tokeneff_md, render_tokeneff_md
from tokeneff.providers import ProviderResponse, ProviderUnavailableError, call_cli_provider, resolve_api_key
from tokeneff.router import _BACKEND_FAILURES, call_with_fallback


class OptimizationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = ResolvedConfig(data=copy.deepcopy(DEFAULT_CONFIG), source_scope="default",
                                  project_root=None, project_config_path=None, global_config_path=None)
        provider = self.cfg.data["providers"]["codex"]
        provider["tiers"]["small"] = ["first", "second", "third"]
        provider["backend_priority"] = ["cli", "api"]
        _BACKEND_FAILURES.clear()
        self.addCleanup(_BACKEND_FAILURES.clear)

    def route(self, **kwargs):
        return call_with_fallback(self.cfg, "small", "log", provider_override="codex", **kwargs)

    def test_small_and_medium_inputs_are_local_including_boundary(self):
        for size in (800, 1753, 2400):
            with self.subTest(size=size), patch("tokeneff.compressor.call_with_fallback") as provider:
                result = summarize_text(self.cfg, "x" * size, record_metrics=False)
            provider.assert_not_called()
            self.assertEqual(result.performance["outcome"], "below_threshold")
            self.assertEqual(result.performance["model_ms"], 0)

    def test_above_threshold_force_llm_and_explicit_override(self):
        def caller(**kw):
            return ProviderResponse("summary", {})
        for size, force in ((2401, False), (100, True)):
            result = summarize_text(self.cfg, "x" * size, caller=caller,
                                    provider_override="codex", force_llm=force, record_metrics=False)
            self.assertTrue(result.used_llm)
        self.cfg.data["compression"]["min_chars_for_llm"] = 500
        self.assertTrue(summarize_text(self.cfg, "x" * 600, caller=caller,
                                      provider_override="codex", record_metrics=False).used_llm)

    def test_backend_failure_skips_other_models_but_uses_next_backend(self):
        seen = []
        def caller(**kw):
            seen.append((kw["backend"], kw["model"]))
            if kw["backend"] == "cli":
                raise ProviderUnavailableError("missing CLI", backend_unavailable=True)
            return ProviderResponse("ok", {}, backend="api")
        result = self.route(caller=caller)
        self.assertEqual(seen, [("cli", "first"), ("api", "first")])
        self.assertEqual(len(result.attempts), 2)
        self.assertEqual([s["model"] for s in result.skipped_candidates], ["second", "third"])

    def test_model_specific_failure_does_not_disable_backend(self):
        for status in (400, 403, 404, 429):
            seen = []
            def caller(**kw):
                seen.append(kw["model"])
                if kw["model"] == "first":
                    raise ProviderUnavailableError("model unavailable", status)
                return ProviderResponse("ok", {})
            result = self.route(caller=caller)
            self.assertEqual(seen, ["first", "second"])
            self.assertEqual(result.skipped_candidates, [])

    def test_exhaustion_retains_actual_attempts_and_skipped_trace(self):
        def fail(**kw):
            raise ProviderUnavailableError("missing dependency", backend_unavailable=True)
        result = summarize_text(self.cfg, "x" * 3000, caller=fail,
                                provider_override="codex", record_metrics=False)
        self.assertEqual(len(result.performance["attempts"]), 2)
        self.assertEqual(len(result.performance["skipped_candidates"]), 4)
        self.assertIn("skipped 4", result.fallback_note)

    def test_cooldown_expires_and_recovers_without_sleeping(self):
        self.cfg.data["providers"]["codex"]["backend_priority"] = ["cli"]
        failure = ProviderUnavailableError("missing CLI", backend_unavailable=True)
        with patch("tokeneff.router.monotonic", return_value=100), patch("tokeneff.router.call_provider", side_effect=failure) as provider:
            for _ in range(2):
                with self.assertRaises(ProviderUnavailableError) as caught:
                    self.route()
            self.assertEqual(provider.call_count, 1)
            self.assertEqual(len(caught.exception.attempts), 0)
            self.assertEqual(len(caught.exception.skipped_candidates), 3)
        with patch("tokeneff.router.monotonic", return_value=131), patch("tokeneff.router.call_provider", return_value=ProviderResponse("recovered", {})) as provider:
            self.assertEqual(self.route().text, "recovered")
            self.assertEqual(provider.call_count, 1)

    def test_credentials_changes_invalidate_cooldown(self):
        self.cfg.data["providers"]["codex"]["backend_priority"] = ["api"]
        api = self.cfg.data["providers"]["codex"]["api"]
        api["api_key_env"] = "TOKENEFF_TEST_KEY"
        def caller(**kw):
            if not os.environ.get("TOKENEFF_TEST_KEY"):
                raise ProviderUnavailableError("missing key", backend_unavailable=True)
            return ProviderResponse("ok", {})
        with patch.dict(os.environ, {"TOKENEFF_TEST_KEY": ""}), patch("tokeneff.router.call_provider", side_effect=caller) as provider:
            with self.assertRaises(ProviderUnavailableError):
                self.route()
            os.environ["TOKENEFF_TEST_KEY"] = "test-only-placeholder"
            self.assertEqual(self.route().text, "ok")
            self.assertEqual(provider.call_count, 2)

    def test_cooldown_can_be_disabled(self):
        self.cfg.data["compression"]["backend_cooldown_seconds"] = 0
        with patch("tokeneff.router.call_provider", side_effect=ProviderUnavailableError("offline", backend_unavailable=True)) as provider:
            for _ in range(2):
                with self.assertRaises(ProviderUnavailableError):
                    self.route()
            self.assertEqual(provider.call_count, 4)  # One CLI + API probe per call.
        self.assertEqual(_BACKEND_FAILURES, {})

    def test_adapter_missing_dependencies_are_backend_scoped(self):
        with patch("tokeneff.providers.shutil.which", return_value=None):
            with self.assertRaises(ProviderUnavailableError) as caught:
                call_cli_provider(cli_cfg={"command": "absent-cli"}, model="x", prompt="x")
            self.assertTrue(caught.exception.backend_unavailable)
        with patch.dict(os.environ, {"TOKENEFF_TEST_KEY": ""}):
            with self.assertRaises(ProviderUnavailableError) as caught:
                resolve_api_key("TOKENEFF_TEST_KEY", "openai")
            self.assertTrue(caught.exception.backend_unavailable)

    def test_markdown_roundtrip_includes_cooldown_and_threshold(self):
        rendered = render_tokeneff_md(self.cfg.data)
        # Parser accepts text and produces the compression settings consumed by load_config.
        parsed = parse_tokeneff_md(rendered)
        self.assertEqual(parsed["compression"]["min_chars_for_llm"], 2400)
        self.assertEqual(parsed["compression"]["backend_cooldown_seconds"], 30)

    def test_mcp_force_llm_overrides_local_fast_path(self):
        from tokeneff.mcp_server import dispatch_tool_call
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"TOKENEFF_HOME": str(Path(directory) / "global")}):
            result = dispatch_tool_call("tokeneff_summarize", {
                "cwd": directory, "text": "short", "provider": "codex", "force_llm": True,
            }, caller=lambda **kw: ProviderResponse("ok", {}))
        self.assertTrue(result["used_llm"])


if __name__ == "__main__":
    unittest.main()
