---
name: aither-fusion-copilot
description: Run AitherOS Fusion multi-tier builds (local AitherZeal-35B + DGX Spark Qwen4 Architect + Ignis verifier + optional closer), manage Fusion policies and spend, deliver SalesCompel deals through openaw_business_pipeline, and run Fusion-synthesized deep research.
---

# Aither Fusion Copilot

Use the `aither-fusion-copilot` MCP server to dispatch local-first multi-tier Fusion builds, manage policies, deliver CRM deals, and execute Fusion-backed deep research.

## Available Tools

| Tool | Purpose |
| --- | --- |
| `fusion_run(task, workspace_dir, preset, tenant_id, workspace_id, enable_neurons=True, enable_mcts_checkpoints=True)` | Dispatch a build or QA task to `POST /v1/fusion/run` with Platform Neurons and MCTS checkpoints enabled. |
| `fusion_policy(preset, tenant_id, workspace_id)` | Read (`GET /v1/fusion/policy`) or update (`PUT /v1/fusion/policy`) the active Fusion routing preset (`sovereign`, `balanced`, `max`). |
| `fusion_usage(tenant_id, workspace_id)` | Inspect 24h and cumulative Fusion runs, spend, local token share, Ignis pass rate, and savings vs Copilot Fusion (`GET /v1/fusion/usage`). |
| `fusion_deliver_deal(deal_id, project_slug, task, workspace_dir, preset)` | Execute the unified `openaw_business_pipeline` (`zeroauthy` OIDC -> `SalesCompel` CRM -> `openaw.org` project/milestone/task -> `Fusion` delivery -> verified stage & cost writeback). |
| `fusion_deep_research(query, fusion_preset="balanced")` | Run `deep_research` v1.1.0 multi-angle web research with `use_fusion=True` (synthesized via `POST /v1/fusion/run` `mode="qa"` with clean offline fallback). |

## Presets

- `sovereign` — 100% local RTX 5090 + DGX Spark ($0.00/task, `allow_cloud_egress=false`, `max_task_usd=0.0`): Lyra (`aitherzeal-35b-orchestrator` + `metaskills` LoRA), Demiurge (`aitherzeal-35b-engineer-mixed` + `metaskills` LoRA), Ignis (`aitherzeal-35b-engineer-mixed` + `ignis` LoRA, `think=ON`), and Atlas/Closer (`aitherapex-284b` native `awzeal-d`, auto-promoting to `aitherapex-552b` when live, graceful fallback to `aitherzeal-35b-engineer-mixed`/`aitherzeal-35b`).
- `balanced` — Local Tier-0 ($0) + DeepSeek Flash builder/Ignis + surgical Gemini 4 Neon closer only on Ignis failure.
- `max` — Local Tier-0 + DeepSeek Flash + cross-family Ignis red-team + high-budget frontier closer.

## Environment Variables

- `AWROUTER_URL` (fallback: `AITHER_ROUTER_URL` or `AITHER_MICROSCHEDULER_URL`): awrouter base URL (defaults to `https://127.0.0.1:8150`).
- `AITHER_API_KEY`: Optional Bearer token for hosted `https://api.aitherium.com`.
- `AITHER_TENANT_ID` / `AITHER_WORKSPACE_ID`: Default tenant and workspace identifiers (`tnt_default` / `ws_default`).
