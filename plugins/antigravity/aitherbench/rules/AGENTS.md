# AitherBench — Benchmarking Rules & Evidence Gates

Whenever benchmarking agents, models, runtimes, or local silicon, enforce these non-negotiable rules:

1. **Single-Agent `batch=1` TPS & TTFT Mandatory:**
   - Every silicon or runtime benchmark MUST report single-stream `batch=1` decode tokens/sec and Time-To-First-Token (TTFT in ms).
   - Never substitute multi-client batched throughput (`batch > 1`) for single-agent interactive speed.

2. **Exact GGUF Byte Check:**
   - Every local GGUF comparison MUST verify exact file size in bytes (`stat -c '%s %n'`) and hash (`sha256sum`) of the actually loaded weights. Do not rely solely on repo names or quantization tags.

3. **Verbatim Runtime Evidence Gate:**
   - For SWE-Atlas-QnA and containerized agent benchmarks, keep `/app` clean (`git status` unmodified) while executing target servers/CLIs from `/tmp`.
   - Include verbatim command transcripts, startup logs, and protocol responses as evidence; never fabricate or hand-wave runtime behavior.

4. **Billing Transparency (Free Self-Hosted/BYOK vs Hosted Metered):**
   - Explicitly declare whether a run is **free self-hosted / BYOK** (`$0.00` platform spend) or **hosted metered** (tracking per-trial `cost_usd` and total job spend).
   - When regrading SWE-Atlas-QnA or security/systems trials, use `deepseek/deepseek-v4-pro` with `judge_votes=3` via `bench_regrade` (`coding_agent_index.cli regrade`) to avoid OpenAI `cyber_policy` refusals.
