"""Tests for human-friendly tokeneff.md Markdown config parsing and rendering."""

from __future__ import annotations

import unittest

from tokeneff.config import DEFAULT_CONFIG
from tokeneff.md_config import parse_tokeneff_md, render_tokeneff_md


class MdConfigTests(unittest.TestCase):
    def test_round_trip_render_and_parse_default_config(self) -> None:
        md = render_tokeneff_md(DEFAULT_CONFIG)
        parsed = parse_tokeneff_md(md)

        self.assertEqual(parsed["override_mode"], "bypass")
        self.assertEqual(parsed["default_provider"], "gemini")
        self.assertFalse(parsed["cross_provider_fallback"])
        self.assertEqual(parsed["coordination"]["lock_ttl_seconds"], 1800)
        self.assertEqual(parsed["task_routing"]["read_logs"], "small")

        self.assertEqual(
            parsed["providers"]["gemini"]["tiers"]["small"],
            ["gemini-3.5-flash-lite", "gemini-3.8-flash", "flash-lite"],
        )
        self.assertEqual(
            parsed["providers"]["claude"]["cli"]["command"],
            "claude",
        )
        self.assertEqual(
            parsed["providers"]["claude"]["cli"]["args"],
            ["-p", "--model", "{model}", "--no-session-persistence"],
        )
        self.assertEqual(
            parsed["providers"]["codex"]["clients"],
            ["codex", "codex-cli", "openai", "cursor"],
        )

    def test_forgiving_markdown_syntax_with_backticks_and_custom_provider(self) -> None:
        custom_md = """# tokeneff Configuration

## Settings
* override_mode: `merge`
* semantic_conflict_check: `true`

## Providers

### deepseek
- enabled: true
- kind: openai_compat
- clients: `deepseek-cli`, `opencode`
- backend_priority: api
- api_base: https://api.deepseek.com/v1
- api_key_env: DEEPSEEK_API_KEY
- small: `deepseek-chat`
- reasoning: `deepseek-reasoner`, `deepseek-chat`
"""
        parsed = parse_tokeneff_md(custom_md)
        self.assertEqual(parsed["override_mode"], "merge")
        self.assertTrue(parsed["coordination"]["semantic_conflict_check"])
        ds = parsed["providers"]["deepseek"]
        self.assertEqual(ds["clients"], ["deepseek-cli", "opencode"])
        self.assertEqual(ds["backend_priority"], ["api"])
        self.assertEqual(ds["tiers"]["small"], ["deepseek-chat"])
        self.assertEqual(ds["tiers"]["reasoning"], ["deepseek-reasoner", "deepseek-chat"])


if __name__ == "__main__":
    unittest.main()
