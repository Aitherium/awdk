---
name: aitherbench
description: >-
  Benchmark coding agents and local silicon the Aitherium way: inspect live
  Harbor / SWE-Atlas-QnA / Terminal-Bench 4.1 jobs via MCP, run same-silicon
  batch=1 TPS + TTFT head-to-head comparisons with exact GGUF byte verification,
  enforce the Verbatim Runtime Evidence Gate, and regrade with 3-vote
  DeepSeek-V4-Pro to avoid OpenAI cyber_policy refusals.
---

# AitherBench — Agent & Silicon Benchmarking

Use the `aitherbench` MCP tools to inspect live benchmarks, verify local silicon claims, and regrade agent trials without methodological leaks or judge refusals.

## MCP Tools

1. **`bench_jobs(base_url="")`**
   - Lists live jobs from `http://127.0.0.1:4196/api/bench/jobs` (automatic fallback to `https://live.agentvs.ai/api/bench/jobs`).
   - Returns pass counts, pass percentages, running/done status, exceptions, and exact USD spend.
2. **`bench_job_detail(job_name, base_url="")`**
   - Pulls per-trial scores, partial rubrics/tests (`rubrics_passed`/`rubrics_total`, `rubric_agg`), per-trial `cost_usd`, tool calls, writes, turns, `answer_bytes`, and full `desk_chain` escalation traces.
3. **`bench_head_to_head(endpoint_a, model_a, endpoint_b, model_b, suite="quick", mode="self_hosted", gguf_path_a="", gguf_path_b="", execute=False)`**
   - Generates structured same-silicon comparison commands (`aitherbench_ab.py` 14-dimension hard-oracle + `batch=1` streaming probe + GGUF byte check).
   - Set `execute=True` to run an immediate live `batch=1` streaming TTFT & decode TPS probe against both endpoints.
4. **`bench_regrade(job_name, judge_model="deepseek/deepseek-v4-pro", judge_votes=3, force=False, root="", execute=False)`**
   - Builds (or executes when `execute=True`) `coding_agent_index.cli regrade` using a 3-vote non-refusal judge (`deepseek/deepseek-v4-pro`) to prevent OpenAI `cyber_policy` refusals on security/infra tasks.

## The Four AitherBench Laws

### 1. Mandatory Single-Agent `batch=1` TPS & TTFT
- Coding agents are latency-bound on sequential tool loops. **Always measure `batch=1` decode TPS and TTFT (ms)** on the exact same silicon before comparing models or runtimes.
- Never present batched aggregate throughput (`batch=8`/`batch=16`) as interactive agent speed.

### 2. Exact GGUF Byte-Size & Quantization Verification
- Never trust a model's filename or quantization label alone (`Q4_K_M`, `IQ2_XS`, `PTQ1_0`).
- Always record `stat -c '%s %n' <model.gguf>` (exact bytes) and `sha256sum` for every local GGUF arm in a head-to-head report.

### 3. Verbatim Runtime Evidence Gate (SWE-Atlas-QnA & Agent Evals)
- Keep `/app` `git status` clean while running target services, binaries, or reproduction scripts in `/tmp`.
- Capture **verbatim** startup logs, HTTP/SMTP transcripts, CLI stdout/stderr, and exit codes in your answer. Never paraphrase or fabricate runtime output.
- Strip any leaked interior `<<FINAL_ANSWER>>` or DSML tags and verify `answer_bytes > 40`.

### 4. Free Self-Hosted (Local/BYOK) vs Hosted Metered Mode
- Always label every benchmark run with its billing mode:
  - **`self_hosted` (`$0.00` metered platform cost):** local GPU (`awzeal`, `llama.cpp`, `vLLM`) or direct BYOK endpoint.
  - **`hosted_metered`:** metered cloud API or hosted multi-vote judge (`cost_usd` tracked per trial and compared against solo frontier baselines).
- For SWE-Atlas-QnA regrading, default to `deepseek/deepseek-v4-pro` with `judge_votes=3` to avoid OpenAI `cyber_policy` refusals.
