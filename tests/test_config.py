"""Tests for hierarchical, provider-keyed configuration precedence and discovery."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from tokeneff.config import (
    build_config_for_providers,
    load_config,
    normalize_tier,
    resolve_provider_name,
)
from tokeneff.md_config import render_tokeneff_md


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_home = os.environ.get("TOKENEFF_HOME")
        self.old_prov = os.environ.get("TOKENEFF_PROVIDER")
        self.global_home = self.root / "global_tokeneff"
        os.environ["TOKENEFF_HOME"] = str(self.global_home)
        os.environ.pop("TOKENEFF_PROVIDER", None)

    def tearDown(self) -> None:
        if self.old_home is None:
            os.environ.pop("TOKENEFF_HOME", None)
        else:
            os.environ["TOKENEFF_HOME"] = self.old_home
        if self.old_prov is None:
            os.environ.pop("TOKENEFF_PROVIDER", None)
        else:
            os.environ["TOKENEFF_PROVIDER"] = self.old_prov
        self.tmp.cleanup()

    def test_defaults_when_nothing_exists(self) -> None:
        proj = self.root / "proj"
        proj.mkdir()
        cfg = load_config(proj)
        self.assertEqual(cfg.source_scope, "default")
        self.assertIn("gemini", cfg.data["providers"])
        self.assertIn("codex", cfg.data["providers"])
        self.assertIn("claude", cfg.data["providers"])

    def test_global_tokeneff_md_applies_when_project_has_no_config(self) -> None:
        self.global_home.mkdir(parents=True)
        (self.global_home / "tokeneff.md").write_text(
            "## Settings\n- default_provider: anthropic\n",
            encoding="utf-8",
        )
        proj = self.root / "proj"
        (proj / "src").mkdir(parents=True)
        cfg = load_config(proj / "src")
        self.assertEqual(cfg.source_scope, "global")
        self.assertEqual(cfg.data["default_provider"], "anthropic")

    def test_project_root_tokeneff_md_bypasses_global(self) -> None:
        self.global_home.mkdir(parents=True)
        (self.global_home / "tokeneff.md").write_text(
            "## Settings\n- default_provider: anthropic\n- lock_ttl_seconds: 999\n",
            encoding="utf-8",
        )
        proj = self.root / "proj"
        (proj / "sub").mkdir(parents=True)
        (proj / "tokeneff.md").write_text(
            render_tokeneff_md(build_config_for_providers(["gemini"])),
            encoding="utf-8",
        )
        cfg = load_config(proj / "sub")
        self.assertEqual(cfg.source_scope, "project")
        self.assertEqual(cfg.project_config_path, (proj / "tokeneff.md").resolve())
        self.assertEqual(list(cfg.data["providers"].keys()), ["gemini"])
        self.assertEqual(cfg.data["coordination"]["lock_ttl_seconds"], 1800)

    def test_project_merge_mode_inherits_global(self) -> None:
        self.global_home.mkdir(parents=True)
        (self.global_home / "tokeneff.md").write_text(
            "## Settings\n- default_provider: anthropic\n- lock_ttl_seconds: 999\n",
            encoding="utf-8",
        )
        proj = self.root / "proj"
        proj.mkdir(parents=True)
        (proj / "tokeneff.md").write_text(
            "## Settings\n- override_mode: merge\n- default_provider: openai\n",
            encoding="utf-8",
        )
        cfg = load_config(proj)
        self.assertEqual(cfg.source_scope, "project+global")
        self.assertEqual(cfg.data["default_provider"], "openai")
        self.assertEqual(cfg.data["coordination"]["lock_ttl_seconds"], 999)

    def test_legacy_json_still_supported(self) -> None:
        proj = self.root / "legacy_proj"
        (proj / ".tokeneff").mkdir(parents=True)
        (proj / ".tokeneff" / "config.json").write_text(
            json.dumps({"default_provider": "openai"}),
            encoding="utf-8",
        )
        cfg = load_config(proj)
        self.assertEqual(cfg.source_scope, "project")
        self.assertEqual(cfg.data["default_provider"], "openai")

    def test_simultaneous_client_to_provider_resolution(self) -> None:
        cfg = load_config(self.root).data
        self.assertEqual(resolve_provider_name(cfg, client="antigravity"), "gemini")
        self.assertEqual(resolve_provider_name(cfg, client="claude-code"), "claude")
        self.assertEqual(resolve_provider_name(cfg, client="codex"), "codex")
        self.assertEqual(resolve_provider_name(cfg, provider="codex", client="claude"), "codex")

    def test_tier_aliases(self) -> None:
        self.assertEqual(normalize_tier("basic"), "small")
        self.assertEqual(normalize_tier("expensive"), "reasoning")
        self.assertEqual(normalize_tier("coding"), "coding")


if __name__ == "__main__":
    unittest.main()
