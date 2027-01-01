---
name: awrouter
description: Control and inspect awrouter (AitherMicroScheduler :8150) — detect $0 self-hosted vs hosted metered mode, list models and Fusion presets, read/update tenant routing policies, inspect spend/usage telemetry, and run live GPU fleet diagnostics.
---

# awrouter

Use the `awrouter` MCP server (backward-compatible alias: `aither-router`) to inspect and configure awrouter (`https://127.0.0.1:8150` when self-hosted, or `https://api.aitherium.com` when hosted).

## Available Tools

| Tool | Purpose |
| --- | --- |
| `router_mode()` | Detect whether the active router is **self-hosted ($0 unmetered)** on loopback/LAN/Tailnet (`https://127.0.0.1:8150`) or **hosted metered** (`https://api.aitherium.com`), plus a live `/health` probe. |
| `router_models(available_only=False)` | Query `GET /v1/models` — dynamically auto-discovers every live `awzeal-d` model (`aitherzeal-35b` / `aitherzeal-35b-v3`, `aitherzeal-35b-engineer-mixed`, `aitherzeal-35b-8065s`, `bonsai2.5-27b`, pool `aither-awzeal-pool`) plus mounted `--lora` virtual aliases (`aitherzeal-35b:metaskills`, `aitherzeal-35b:ignis`, `aitherzeal-35b:voice`, `aitherzeal-35b:svg-omni`) and backend health metadata. |
| `router_presets()` | Query `GET /v1/fusion/presets` for `sovereign` ($0.00 local AitherZeal-35B + Bonsai 2.5 27B), `balanced`, and `max` presets and benchmark cost comparisons. |
| `router_policy_get(tenant_id, workspace_id)` | Read the active routing policy (`GET /v1/fusion/policy`). |
| `router_policy_set(preset, tenant_id, workspace_id, allow_cloud_egress)` | Update the tenant/workspace routing preset and cloud egress flag (`PUT /v1/fusion/policy`). |
| `router_usage(tenant_id, workspace_id)` | Read 24h and cumulative run/spend/local-share telemetry (`GET /v1/fusion/usage`). |
| `router_doctor()` | Run a live parallel health probe across `:8150` (awrouter), `:8126` (RTX 5090 AitherZeal-35B v3 + LoRAs), `:8098` (RTX 5090 `awzeal-plane1` media/voice: Kimodo + Chatterbox), `100.64.0.1:8124` (DGX Spark AitherZeal-35B-Engineer-Mixed), and `100.64.0.1:8131` (DGX Spark Bonsai 2.5 27B). |

## Environment Variables

- `AWROUTER_URL` (fallback: `AITHER_ROUTER_URL` or `AITHER_MICROSCHEDULER_URL`): awrouter base URL (defaults to `https://127.0.0.1:8150`).
- `AITHER_API_KEY`: Optional Bearer token when targeting hosted `https://api.aitherium.com`.
- `AITHER_TENANT_ID` / `AITHER_WORKSPACE_ID`: Default tenant and workspace identifiers (`tnt_default` / `ws_default`).

## Recommended Workflow

1. Call `router_mode()` and `router_doctor()` first to verify whether you are running in `$0` self-hosted mode and that local RTX 5090 + DGX Spark backends are healthy.
2. Call `router_presets()` and `router_policy_get()` before changing presets.
3. Use `router_policy_set(preset="sovereign", allow_cloud_egress=False)` to lock execution 100% local ($0/task), or `preset="balanced"` for local-first with surgical cloud escalation.
