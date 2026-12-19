---
name: hermes-aither-orchestrator
description: Turn Hermes Agent v1.0 into a thin, $0-cloud local orchestrator for Aither, awdk, AitherOS Fusion, Genesis, and Aitherium using the native `aitheros` Hermes plugin and `adk.packs.hermes.integrate`. Cuts prompt prefill from ~15k tokens (65+ raw MCP schemas) down to ~900 tokens (5 thin tools) for 2-second local orchestration.
---

# Hermes as a Thin Local Orchestrator for Aither / awdk / Fusion / Genesis

Use Hermes Agent v1.0 as a fast, zero-cloud-cost front-door dispatcher (CLI, Telegram, Discord, Slack, or mobile companion) while delegating every real engineering, swarm, research, and platform task to **Aither**, **awdk**, **AitherOS Fusion**, **Genesis**, and **AitherMCPGateway**.

## Why the Native Plugin Beats Raw MCP Wiring

Connecting 5–6 raw MCP servers directly to Hermes dumps 60+ tool schemas (~15,000 prompt tokens) into every turn — slow on local 1-bit / 4-bit models.

The native `aitheros` Hermes plugin (`~/.hermes/plugins/aitheros/`) registers **5 concise orchestration tools** and disables Hermes's bloated built-in toolsets so prefill drops to **~900 tokens** (~2s turn latency on local silicon, `$0.00` cloud spend):

| Tool | Delegates To |
|---|---|
| `aither_fusion` | AitherOS Fusion (`POST /v1/fusion/run`, default `preset="sovereign"`, `$0` local multi-tier + Ignis verifier) |
| `aither_router` | `awrouter` (`:8150`) & local `awzeal-d` (`:8126`) health, models, policy, usage |
| `aither_awsh` | Local `awsh` (`:8362`) harnesses (`awdk`, `aither`, `terminal`), `solve`, swarms, decision cards |
| `aither_gateway` | Routed `AitherMCPGateway` (`:8182/mcp`) discovery + invocation across Genesis, Aitherium, packs, `awrise`, `awdesk` |
| `aither_ask` | Specialist AitherOS spirits (`aither`, `demi`, `atlas`, `lyra`, `genesis`) on local `aitherzeal-35b` |

## 1-Command Setup

```bash
# Preview changes without writing files:
python3 -m adk.packs.hermes.integrate --orchestrator --dry-run

# Install the native `aitheros` Hermes plugin, lean config.yaml, and thin-orchestrator SOUL.md:
python3 -m adk.packs.hermes.integrate --orchestrator

# Reload the Hermes gateway daemon if already running:
hermes gateway restart 2>/dev/null || true
```

Custom local endpoint or model:

```bash
python3 -m adk.packs.hermes.integrate \
  --orchestrator \
  --base-url http://127.0.0.1:8126/v1 \
  --model aitherzeal-35b
```

To keep Hermes's built-in tools enabled alongside the `aitheros` plugin, pass `--keep-builtins`.

## Verify It Works Live

```bash
# 1. Confirm plugin is enabled and prompt prefill is lean (~5 KB system prompt):
hermes plugins list | grep -i aitheros
hermes prompt-size

# 2. Prove a real $0 local orchestration round-trip:
hermes --yolo chat -q "Call aither_router(action='health') and aither_awsh(action='health'), then summarize both in 2 lines."
```

## Troubleshooting

- **Plugin installed but tools don't show up yet:** Restart any running `hermes` gateway process (`hermes gateway restart` or stop the background gateway) — Hermes discovers plugins when the gateway process starts.
- **Keep `$0` cloud spend:** Always leave `model.provider: custom` pointed at local `awzeal-d` (`:8126`) or `awrouter` (`:8150`), and keep `aither_fusion` on `preset="sovereign"`.
