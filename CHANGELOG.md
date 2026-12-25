# Changelog

## 0.1.3

### Added

- Automatic performance traces for CLI and MCP summarization: command execution, compression, model-chain and per-attempt latency, exit codes, configuration scope, character counts, and provider-reported token usage when available.
- `tokeneff traces` and the `tokeneff_traces` MCP tool, with project/global scope, bounded recent results, time filters, and JSON output. MCP summarization responses include a trace ID.
- Performance diagnostics in `tokeneff stats`: average/p50/p95 latency, failed-attempt time, skipped candidates, exhausted fallback chains, context expansion, fallback-note overhead, and token-usage coverage.
- Project runtime setup adds `/.tokeneff/` to the project's `.gitignore` while preserving existing rules. It initializes Git outside repositories and reuses ancestor repositories, worktrees, and submodules. This covers explicit setup and lazy coordination/metrics storage; global setup does not initialize Git.

### Changed

- The built-in small-input cutoff increases from 800 to 2,400 compressed characters, avoiding model startup latency for small inputs. Explicit project/global thresholds remain in effect. CLI `--force-llm` and MCP `force_llm: true` override the local path.
- Confirmed backend-wide failures skip remaining models on that backend. Persistent MCP processes cache these failures for 30 seconds, configurable through `backend_cooldown_seconds`; configuration, credential, or PATH changes invalidate the cache. Separate CLI invocations do not share cooldown state.
- Model-specific errors, HTTP 403/404/429, and timeouts retain model fallback behavior. Skipped candidates are recorded separately from actual attempts.

### Fixed

- Exhausted fallback chains retain every actual attempt in traces and retry counts instead of recording one generic deterministic fallback.
- Missing token usage is represented as unknown, not a measured zero. Legacy `zero_llm_runs` includes exhausted chains; use `below_threshold_runs` to identify true no-call skips.

### Upgrade and measurement notes

- Upgrade the installation used by each host with `python -m pip install --upgrade tokeneff` or `pipx upgrade tokeneff`, then reconnect MCP or reopen the host once. Existing integrations require no per-project reinitialization when they use the same upgraded executable.
- Set `min_chars_for_llm: 2400` in the active `tokeneff.md` to adopt the cutoff if an existing configuration explicitly selects 800. Project overrides remain respected.
- Existing SQLite databases migrate automatically. Traces share metrics retention, cleanup, reset, and global mirroring. Historical events retain their counts without fabricated timings.
- Traces store metadata and counts, not prompts, summaries, raw output, command strings, or provider error bodies. They include project paths, task names, and model names.
- Measurements cover TokenEff summarization, not host central-model usage, answer quality, downstream rework, or coordination hooks. Context-reduction estimates are not net token, cost, or end-to-end latency savings.
- Git initialization failures warn and leave the ignore rule and runtime storage available. Already tracked runtime files remain tracked; the update does not modify the Git index.

### Validation

- 95 unit and integration tests cover tracing, schema migration, retention/reset, CLI/MCP inspection, small-input boundaries and overrides, backend skipping and cooldown recovery, and Git/runtime setup.
- Lint and bytecode compilation checks pass. Release CI additionally tests Python 3.9–3.12 and validates the built distributions.
