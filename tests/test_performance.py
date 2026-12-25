"""Performance telemetry accuracy, compatibility, storage, and inspection."""

import copy
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tokeneff.cli import main
from tokeneff.compressor import run_and_summarize, summarize_text
from tokeneff.config import DEFAULT_CONFIG, ResolvedConfig
from tokeneff.mcp_server import dispatch_tool_call
from tokeneff.metrics import _SCHEMA, get_stats, get_traces, reset_stats
from tokeneff.performance import error_category, token_usage
from tokeneff.providers import ProviderResponse, ProviderUnavailableError
from tokeneff.router import call_with_fallback


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        env = patch.dict(os.environ, {"TOKENEFF_HOME": str(self.root / "global")})
        env.start()
        self.addCleanup(env.stop)
        data = copy.deepcopy(DEFAULT_CONFIG)
        data["providers"]["codex"]["tiers"]["small"] = ["first", "second"]
        data["providers"]["codex"]["backend_priority"] = ["cli"]
        self.cfg = ResolvedConfig(data=data, source_scope="default", project_root=self.project,
                                  project_config_path=None, global_config_path=None)
        self.raw = "\n".join(f"info {i}: private-input-marker" for i in range(100))
        self.db = self.project / ".tokeneff" / "coordination.db"

    def summarize(self, caller, **kwargs):
        return summarize_text(self.cfg, self.raw, provider_override="codex", caller=caller, **kwargs)

    def test_attempt_timings_and_provider_usage(self):
        def caller(**kw):
            if kw["model"] == "first":
                raise ProviderUnavailableError("secret-error-body", status_code=429)
            return ProviderResponse("private-output-marker", {"prompt_tokens": 100, "completion_tokens": 8})
        with patch("tokeneff.router.perf_counter", side_effect=[1, 1.2, 1.2, 1.5]):
            result = self.summarize(caller)
        trace = get_traces(self.project)["traces"][0]
        self.assertEqual(trace["trace_id"], result.performance["trace_id"])
        self.assertEqual([a["elapsed_ms"] for a in trace["attempts"]], [200.0, 300.0])
        self.assertEqual(trace["attempts"][0]["error_category"], "rate_limited")
        self.assertEqual(trace["attempts"][1]["input_tokens"], 100)
        self.assertEqual(trace["attempts"][1]["output_tokens"], 8)
        perf = get_stats(self.project)["performance"]
        self.assertEqual(perf["failed_attempt_ms"], 200)
        self.assertEqual(perf["usage_reported_attempts"], 1)
        for secret in ("private-input-marker", "private-output-marker", "secret-error-body"):
            self.assertNotIn(secret, json.dumps(trace))
        self.assertEqual(get_traces(global_scope=True)["traces"][0]["trace_id"], trace["trace_id"])

    def test_exhausted_chain_records_all_attempts_and_retries(self):
        def fail(**kw):
            raise ProviderUnavailableError("timed out")
        result = self.summarize(fail)
        self.assertFalse(result.used_llm)
        self.assertEqual(len(result.attempts), 2)
        stats = get_stats(self.project)
        self.assertEqual(stats["token_efficiency"]["fallback_retries"], 1)
        self.assertEqual(stats["performance"]["failed_attempts"], 2)
        self.assertEqual(stats["performance"]["deterministic_fallback_runs"], 1)
        self.assertEqual(stats["performance"]["fallback_note_chars"], len(result.fallback_note))
        self.assertEqual(get_traces(self.project)["traces"][0]["attempts"][0]["error_category"], "timeout")

    def test_below_threshold_never_calls_provider(self):
        def unexpected(**kw):
            self.fail("small input invoked a provider")
        result = summarize_text(self.cfg, "ok", caller=unexpected)
        self.assertEqual(result.performance["outcome"], "below_threshold")
        self.assertEqual(result.performance["attempts"], [])
        self.assertEqual(result.performance["model_ms"], 0)
        self.assertEqual(get_stats(self.project)["performance"]["below_threshold_runs"], 1)

    def test_cli_usage_is_unknown_and_summary_expansion_flagged(self):
        self.summarize(lambda **kw: ProviderResponse("x" * (len(self.raw) + 1), {}))
        perf = get_stats(self.project)["performance"]
        self.assertEqual(perf["usage_reported_attempts"], 0)
        self.assertEqual(perf["no_context_reduction_runs"], 1)
        self.assertIsNone(get_traces(self.project)["traces"][0]["attempts"][0]["input_tokens"])

    def test_command_execution_is_separate_from_model_latency(self):
        code, result = run_and_summarize(self.cfg, f'"{sys.executable}" -c "print(123)"')
        self.assertEqual(code, 0)
        trace = result.performance
        self.assertEqual(trace["command_exit_code"], 0)
        self.assertGreater(trace["command_ms"], 0)
        self.assertGreaterEqual(trace["elapsed_ms"], trace["command_ms"])
        self.assertEqual(trace["model_ms"], 0)

    def test_old_database_migrates_without_fabricating_timings(self):
        self.db.parent.mkdir()
        with sqlite3.connect(self.db) as conn:
            conn.executescript(_SCHEMA)
            conn.execute("INSERT INTO efficiency_events(ts, raw_chars) VALUES (?, 100)", (time.time(),))
        self.assertEqual(get_stats(self.project)["performance"]["traced_runs"], 0)
        summarize_text(self.cfg, "new")
        stats = get_stats(self.project)
        self.assertEqual(stats["token_efficiency"]["total_runs"], 2)
        self.assertEqual(stats["performance"]["traced_runs"], 1)

    def test_retention_filter_limit_and_reset(self):
        for text in ("one", "two", "three"):
            summarize_text(self.cfg, text)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE efficiency_events SET ts=? WHERE id=1", (time.time() - 40 * 86400,))
            conn.execute("UPDATE efficiency_events SET ts=? WHERE id=2", (time.time() - 2 * 86400,))
        self.assertEqual(len(get_traces(self.project)["traces"]), 2)
        self.assertEqual(len(get_traces(self.project, days=1)["traces"]), 1)
        self.assertEqual(len(get_traces(self.project, limit=1)["traces"]), 1)
        self.assertEqual(get_stats(self.project, days=1)["performance"]["traced_runs"], 1)
        self.assertEqual(reset_stats(self.project), 2)
        self.assertEqual(get_traces(self.project)["traces"], [])

    def test_metrics_disabled_leaves_no_storage(self):
        result = summarize_text(self.cfg, "ok", record_metrics=False)
        self.assertTrue(result.performance["trace_id"])
        self.assertFalse(self.db.exists())
        self.assertFalse((self.root / "global" / "metrics.db").exists())

    def test_cli_and_mcp_inspection_and_trace_id(self):
        response = dispatch_tool_call("tokeneff_summarize", {"cwd": str(self.project), "text": "ok"})
        traces = dispatch_tool_call("tokeneff_traces", {"cwd": str(self.project)})
        self.assertEqual(response["trace_id"], traces["traces"][0]["trace_id"])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["traces", "--cwd", str(self.project), "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())["traces"][0]["trace_id"], response["trace_id"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["stats", "--cwd", str(self.project)]), 0)

    def test_empty_candidates_and_routed_failure_preserve_evidence(self):
        self.cfg.data["providers"]["codex"]["tiers"]["small"] = []
        result = self.summarize(lambda **kw: None)
        self.assertEqual(result.performance["outcome"], "deterministic_fallback")
        self.assertEqual(result.performance["attempts"], [])
        with self.assertRaises(ProviderUnavailableError):
            call_with_fallback(self.cfg, "small", "hello", provider_override="codex")

    def test_usage_normalization_and_error_categories(self):
        for usage in ({"input_tokens": 5, "output_tokens": 2},
                      {"prompt_tokens": 5, "completion_tokens": 2},
                      {"promptTokenCount": 5, "candidatesTokenCount": 2}):
            self.assertEqual(token_usage(usage), {"input_tokens": 5, "output_tokens": 2})
        self.assertIsNone(token_usage({"input_tokens": True})["input_tokens"])
        for status, expected in ((403, "access_denied"), (429, "rate_limited"),
                                 (503, "transient"), (400, "invalid_request")):
            self.assertEqual(error_category(ProviderUnavailableError("x", status)), expected)
        self.assertEqual(error_category(ProviderUnavailableError("Operation not permitted")), "access_denied")


if __name__ == "__main__":
    unittest.main()
