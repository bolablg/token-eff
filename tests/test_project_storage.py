"""Git behavior when project runtime storage is created explicitly or lazily."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tokeneff.coord import Coordinator
from tokeneff.metrics import record_summarize_metric
from tokeneff.project_storage import ensure_project_storage
from tokeneff.scaffold import init_project, setup_global


class ProjectStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "project with spaces"
        self.root.mkdir()
        env = patch.dict(os.environ, {"TOKENEFF_HOME": str(self.root.parent / "global")})
        env.start()
        self.addCleanup(env.stop)

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", "-C", str(cwd or self.root), *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def assert_runtime_ignored(self):
        runtime_file = self.root / ".tokeneff" / "future-runtime-file"
        runtime_file.touch()
        self.assertEqual(self.git("check-ignore", str(runtime_file)), str(runtime_file))
        self.assertNotIn(".tokeneff", self.git("status", "--porcelain", "--untracked-files=all"))

    def test_init_creates_repository_and_ignores_entire_runtime(self):
        init_project(self.root, clients=[])
        self.assertTrue((self.root / ".git").is_dir())
        self.assert_runtime_ignored()
        self.assertIn("tokeneff.md", self.git("status", "--porcelain"))

    def test_existing_repository_preserves_rules_and_is_idempotent(self):
        self.git("init", "--quiet")
        ignore = self.root / ".gitignore"
        original = b"# user rules\r\n*.log"  # Preserve bytes and missing final newline.
        ignore.write_bytes(original)
        ensure_project_storage(self.root)
        expected = original + b"\n/.tokeneff/\n"
        self.assertEqual(ignore.read_bytes(), expected)
        ignore.write_bytes(expected + b"*.tmp\n")
        ensure_project_storage(self.root)
        self.assertEqual(ignore.read_bytes(), expected + b"*.tmp\n")
        self.assert_runtime_ignored()

    def test_nested_project_reuses_parent_repository(self):
        self.git("init", "--quiet", cwd=self.root.parent)
        ensure_project_storage(self.root)
        self.assertFalse((self.root / ".git").exists())
        self.assertEqual(Path(self.git("rev-parse", "--show-toplevel")), self.root.parent)
        self.assert_runtime_ignored()

    def test_worktree_git_file_is_reused(self):
        self.git("init", "--quiet", cwd=self.root.parent)
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "--allow-empty", "-m", "initial", cwd=self.root.parent)
        worktree = self.root / "worktree"
        self.git("worktree", "add", "--detach", str(worktree), cwd=self.root.parent)
        marker = (worktree / ".git").read_bytes()
        ensure_project_storage(worktree)
        self.assertEqual((worktree / ".git").read_bytes(), marker)
        self.assertEqual(Path(self.git("rev-parse", "--show-toplevel", cwd=worktree)), worktree)

    def test_existing_equivalent_rule_and_negations(self):
        ignore = self.root / ".gitignore"
        ignore.write_text(".tokeneff/\n# comment\n")
        ensure_project_storage(self.root)
        self.assertEqual(ignore.read_text(), ".tokeneff/\n# comment\n")
        ignore.write_text(".tokeneff/\n!.tokeneff/\n")
        ensure_project_storage(self.root)
        self.assert_runtime_ignored()

    def test_failed_git_initialization_warns_but_storage_remains_available(self):
        for error in (FileNotFoundError("git missing"), subprocess.CalledProcessError(1, "git init")):
            with self.subTest(error=error), patch("tokeneff.project_storage.subprocess.run", side_effect=error):
                with self.assertWarnsRegex(RuntimeWarning, "could not initialize Git"):
                    runtime = ensure_project_storage(self.root)
            self.assertTrue(runtime.is_dir())
            self.assertEqual((self.root / ".gitignore").read_text(), "/.tokeneff/\n")

    def test_lazy_coordination_storage_prepares_git(self):
        Coordinator(self.root)
        self.assert_runtime_ignored()

    def test_lazy_metrics_storage_prepares_git(self):
        record_summarize_metric(
            project_root=self.root, task="read_logs", provider="codex", backend="cli",
            model="test", used_llm=False, raw_chars=100, compressed_chars=50,
            returned_chars=50, mirror_global=False,
        )
        self.assertTrue((self.root / ".tokeneff" / "coordination.db").is_file())
        self.assert_runtime_ignored()

    def test_global_setup_does_not_initialize_git(self):
        setup_global(install_clients=[], home_dir=self.root)
        self.assertFalse((self.root / ".git").exists())
        self.assertFalse((self.root / ".gitignore").exists())


if __name__ == "__main__":
    unittest.main()
