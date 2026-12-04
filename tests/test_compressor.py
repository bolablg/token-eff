"""Tests for log/test pre-compression and small-model summarization."""

from __future__ import annotations

import copy
import unittest
from pathlib import Path

from tokeneff.compressor import deterministic_compress, run_and_summarize, summarize_text
from tokeneff.config import DEFAULT_CONFIG, ResolvedConfig
from tokeneff.providers import ProviderResponse, ProviderUnavailableError


def _cfg() -> ResolvedConfig:
    return ResolvedConfig(
        data=copy.deepcopy(DEFAULT_CONFIG),
        source_scope="default",
        project_root=None,
        project_config_path=None,
        global_config_path=Path("/tmp/nonexistent.json"),
    )


class CompressorTests(unittest.TestCase):
    def test_deterministic_compress_strips_ansi_and_dedups(self) -> None:
        raw = "\x1b[32mPASS\x1b[0m\n" + ("downloading...\n" * 10) + "ERROR: boom at app.py:42\n"
        out = deterministic_compress(raw)
        self.assertNotIn("\x1b", out)
        self.assertIn("[repeated 9 more times]", out)
        self.assertIn("ERROR: boom at app.py:42", out)

    def test_skips_llm_when_below_threshold(self) -> None:
        called = False

        def fake_caller(**kwargs):
            nonlocal called
            called = True
            return ProviderResponse(text="should not run", usage={})

        res = summarize_text(_cfg(), "short ok log", caller=fake_caller)
        self.assertFalse(called)
        self.assertFalse(res.used_llm)
        self.assertEqual(res.summary, "short ok log")

    def test_uses_small_model_when_large(self) -> None:
        long_log = "\n".join(f"line {i}: info ok" for i in range(120)) + "\nAssertionError: x != y\n"

        def fake_caller(**kwargs):
            self.assertEqual(kwargs["model"], "gemini-3.5-flash-lite")
            return ProviderResponse(text="- Failed: AssertionError: x != y", usage={})

        res = summarize_text(_cfg(), long_log, task="read_tests", caller=fake_caller)
        self.assertTrue(res.used_llm)
        self.assertEqual(res.model, "gemini-3.5-flash-lite")
        self.assertIn("AssertionError", res.summary)

    def test_offline_fallback_returns_excerpt(self) -> None:
        long_log = "\n".join(f"line {i}: info" for i in range(150)) + "\nFATAL: db down\n"

        def fail_caller(**kwargs):
            raise ProviderUnavailableError("no api key")

        res = summarize_text(_cfg(), long_log, caller=fail_caller)
        self.assertFalse(res.used_llm)
        self.assertIn("FATAL: db down", res.summary)
        self.assertIn("no api key", res.fallback_note)

    def test_run_and_summarize_preserves_exit_code(self) -> None:
        code, res = run_and_summarize(_cfg(), "python3 -c \"import sys; print('err'); sys.exit(3)\"")
        self.assertEqual(code, 3)
        self.assertIn("exit_code=3", res.summary)


if __name__ == "__main__":
    unittest.main()
