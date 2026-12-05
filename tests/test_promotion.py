import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/promote.sh"
SHA = "a" * 40
MOCK_GH = """#!/usr/bin/env bash
echo "$*" >> "$GH_LOG"
case "$*" in
  *"/git/ref/heads/dev-test"*) echo "$TIP" ;;
  *"POST "*"repos/owner/repo/merges"*) echo "$MERGE_RESULT"; exit "$MERGE_STATUS" ;;
  *"/compare/staging..."*) echo "$AHEAD" ;;
  *) exit 2 ;;
esac
"""


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "promotion runs on a runner with bash and jq")
class PromotionTests(unittest.TestCase):
    def run_promotion(self, **overrides):
        with tempfile.TemporaryDirectory() as directory:
            gh = Path(directory) / "gh"
            gh.write_text(MOCK_GH)
            gh.chmod(0o755)
            log = Path(directory) / "calls"
            log.touch()
            env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"],
                       GH_TOKEN="test", REPO="owner/repo", TARGET="staging", SOURCE="dev-test",
                       SOURCE_SHA=SHA, COMMIT_MSG="Promote", GH_LOG=str(log), TIP=SHA,
                       MERGE_STATUS="0", MERGE_RESULT="b" * 40, AHEAD="1")
            env.update(overrides)
            result = subprocess.run(["bash", str(SCRIPT)], env=env, text=True, capture_output=True)
            return result, log.read_text().splitlines()

    def test_merges_tested_sha_and_accepts_already_merged(self):
        for response in ("b" * 40, ""):
            with self.subTest(response=response):
                result, calls = self.run_promotion(MERGE_RESULT=response)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 2)
                self.assertIn(f"-f head={SHA}", calls[-1])

    def test_superseded_run_does_not_write(self):
        result, calls = self.run_promotion(TIP="c" * 40)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("POST", calls[0])

    def test_failed_write_checks_target_without_retry(self):
        for ahead, status in (("0", 0), ("1", 1)):
            with self.subTest(ahead=ahead):
                result, calls = self.run_promotion(MERGE_STATUS="1", AHEAD=ahead)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(sum("POST" in call for call in calls), 1)
                self.assertIn(f"/compare/staging...{SHA}", calls[-1])

    def test_missing_secret_fails_before_api_access(self):
        result, calls = self.run_promotion(GH_TOKEN="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PROMOTE_TOKEN", result.stderr)
        self.assertEqual(calls, [])
