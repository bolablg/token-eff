"""End-to-end integration tests running tokeneff CLI and MCP subprocesses."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = str(REPO_ROOT / "src")


def _run_cli(args: list[str], *, cwd: Path, env: dict[str, str], stdin_text: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "tokeneff", *args],
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=20,
    )


class IntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = os.environ.copy()
        self.env["PYTHONPATH"] = SRC_DIR
        self.env["TOKENEFF_HOME"] = str(self.root / "global_tokeneff")
        self.env.pop("TOKENEFF_PROVIDER", None)
        self.env.pop("TOKENEFF_CHILD", None)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_full_cli_lifecycle_and_coordination(self) -> None:
        proj = self.root / "demo_proj"
        proj.mkdir()

        # 1. Init project
        r_init = _run_cli(["init", str(proj)], cwd=proj, env=self.env)
        self.assertEqual(r_init.returncode, 0, r_init.stderr)
        self.assertTrue((proj / "tokeneff.md").is_file())
        self.assertTrue((proj / "AGENTS.md").is_file())
        self.assertTrue((proj / "CLAUDE.md").is_file())

        # 2. Doctor & Route
        r_doc = _run_cli(["doctor", "--cwd", str(proj)], cwd=proj, env=self.env)
        self.assertEqual(r_doc.returncode, 0, r_doc.stderr)
        self.assertIn("scope: project", r_doc.stdout)

        r_route = _run_cli(["route", "read_logs", "--client", "codex", "--json"], cwd=proj, env=self.env)
        self.assertEqual(r_route.returncode, 0, r_route.stderr)
        route_data = json.loads(r_route.stdout)
        self.assertEqual(route_data["provider"], "codex")
        self.assertEqual(route_data["tier"], "small")

        # 3. Summarize via stdin & check stats
        r_sum = _run_cli(
            ["summarize", "--stdin", "--provider", "gemini", "--cwd", str(proj)],
            cwd=proj,
            env=self.env,
            stdin_text="short line ok\n",
        )
        self.assertEqual(r_sum.returncode, 0, r_sum.stderr)

        # 4. Cross-conversation CLI coordination
        r_reg = _run_cli(
            ["coord", "register", "--agent", "a1", "--mission", "Refactor API", "--cwd", str(proj)],
            cwd=proj,
            env=self.env,
        )
        self.assertEqual(r_reg.returncode, 0, r_reg.stderr)

        r_acq1 = _run_cli(
            ["coord", "acquire", "--agent", "a1", "--file", "app.py", "--mode", "exclusive", "--cwd", str(proj)],
            cwd=proj,
            env=self.env,
        )
        self.assertEqual(r_acq1.returncode, 0, r_acq1.stderr)

        # Second agent blocked on same file
        r_acq2 = _run_cli(
            ["coord", "acquire", "--agent", "a2", "--file", "app.py", "--cwd", str(proj)],
            cwd=proj,
            env=self.env,
        )
        self.assertEqual(r_acq2.returncode, 1)

        # Complete first agent -> second succeeds
        r_comp = _run_cli(["coord", "complete", "--agent", "a1", "--cwd", str(proj)], cwd=proj, env=self.env)
        self.assertEqual(r_comp.returncode, 0, r_comp.stderr)

        r_acq2_retry = _run_cli(
            ["coord", "acquire", "--agent", "a2", "--file", "app.py", "--cwd", str(proj)],
            cwd=proj,
            env=self.env,
        )
        self.assertEqual(r_acq2_retry.returncode, 0, r_acq2_retry.stderr)

        # 5. Stats JSON reflects both summarize and prevented conflict
        r_stats = _run_cli(["stats", "--json", "--cwd", str(proj)], cwd=proj, env=self.env)
        self.assertEqual(r_stats.returncode, 0, r_stats.stderr)
        st = json.loads(r_stats.stdout)
        self.assertEqual(st["token_efficiency"]["total_runs"], 1)
        self.assertEqual(st["coordination"]["conflicts_prevented"], 1)

    def test_mcp_stdio_subprocess_roundtrip(self) -> None:
        proj = self.root / "mcp_proj"
        proj.mkdir()
        msgs = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "tokeneff_route_resolve",
                            "arguments": {"task_or_tier": "read_tests", "provider": "claude", "cwd": str(proj)},
                        },
                    }
                ),
            ]
        ) + "\n"
        res = _run_cli(["mcp"], cwd=proj, env=self.env, stdin_text=msgs)
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = [json.loads(line) for line in res.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["id"], 1)
        self.assertEqual(lines[1]["id"], 2)
        payload = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertEqual(payload["provider"], "claude")
        self.assertEqual(payload["resolved_tier"], "small")


if __name__ == "__main__":
    unittest.main()
