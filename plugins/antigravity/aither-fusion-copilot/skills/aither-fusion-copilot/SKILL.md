---
name: aither-fusion-copilot
description: Run AitherOS Fusion multi-tier builds, manage Fusion policies and spend, deliver SalesCompel deals through openaw_business_pipeline, run Fusion-synthesized deep research, drive REA clean-room reconstructions, and orchestrate sovereign-first ($0) BusinessPilot + Aitherium Workforce (12 AgentPacks) workflows with Decision Card approval gates.
---

# Aither Fusion Copilot

Use the `aither-fusion-copilot` MCP server to dispatch local-first multi-tier Fusion builds, manage policies, deliver CRM deals, run Fusion-backed deep research, drive REA clean-room loops, and orchestrate **BusinessPilot + Aitherium Workforce** workflows with `$0` sovereign execution (`preset="sovereign"`) and Decision Card approval gates for external writes.

## Available Tools

| Tool | Purpose |
| --- | --- |
| `fusion_run(task, workspace_dir, preset, tenant_id, workspace_id, mode="code_edit", enable_neurons=True, enable_mcts_checkpoints=True)` | Dispatch a coding, QA, clean-room, or Workforce/BusinessPilot task to `POST /v1/fusion/run` with Platform Neurons and MCTS checkpoints enabled. |
| `fusion_policy(preset, tenant_id, workspace_id)` | Read (`GET /v1/fusion/policy`) or update (`PUT /v1/fusion/policy`) the active Fusion routing preset (`sovereign`, `balanced`, `max`, `fast`, `local-cpu`, `hybrid-deepseek`, `hybrid-neon`, `hybrid-deepseek-neon`, `cloud-byok`, `byok-starter`). |
| `fusion_usage(tenant_id, workspace_id)` | Inspect 24h and cumulative Fusion runs, spend, local token share, Ignis pass rate, and savings vs Copilot Fusion (`GET /v1/fusion/usage`). |
| `fusion_deliver_deal(deal_id, project_slug, task, workspace_dir, preset)` | Execute the unified `openaw_business_pipeline` (`zeroauthy` OIDC -> `SalesCompel` CRM -> `openaw.org` project/milestone/task -> `Fusion` delivery -> verified stage & cost writeback). |
| `fusion_deep_research(query, fusion_preset="balanced")` | Run `deep_research` v1.1.0 multi-angle web research with `use_fusion=True` (synthesized via `POST /v1/fusion/run` `mode="qa"` with clean offline fallback). |
| `fusion_clean_room(action, workspace_dir, target_path, target_class, goal, max_rounds, preset)` | Drive the fail-closed REA clean-room reconstruction loop (`binary -> REA -> SPEC.md -> reconstruction -> rea_ledger_close`) via `POST /v1/fusion/rea/clean-room` (`init \| status \| evaluate \| run`). |
| `fusion_rea_toolchain()` | Probe the 5-category / 20-repo REA reverse-engineering environment via `GET /v1/fusion/rea/toolchain`. |
| `fusion_workforce_catalog(workflow?, tier?)` | List the 12 `workforce/v1` AgentPacks (`plutus`, `prospero`, `lyra`, `atlas`, `hera`, `demiurge`, `hydra`, `prometheus`, `athena`, `iris`, `saga`, `vera`), the 5 Workforce/BusinessPilot Fusion workflows, `$0` sovereign defaults, and Free (`openaw.org`) vs Premium (`a30.sh`) tier metadata (`GET /v1/fusion/workforce`). |
| `fusion_business_pilot(action="status", workflow="business_pilot", task="", preset="sovereign", execute=False, external_write=False, decision_card_id="")` | Probe live zero-noise BusinessPilot + Workforce health (`GET /v1/fusion/workforce/status`) or plan/dispatch sovereign-first (`$0`) workflows (`POST /v1/fusion/workforce/dispatch`) with fail-closed Decision Card approval gates on external writes. |

## Workforce & BusinessPilot Workflows (Sovereign `$0` Default)

| Workflow | Agents / Service | Default Preset | Safety Gate |
| --- | --- | --- | --- |
| `workforce_research` | Lyra (`:8270`), Vera, Aither | `sovereign` ($0) | Feeds Drafts & Decision Cards |
| `workforce_campaign` | Hera, Vera, Atlas, Iris, Saga (`CampaignEngine` `/scheduler/campaigns/*`) | `sovereign` ($0) | Decision Card required for external publish |
| `workforce_pipeline` | Prospero, Atlas (`SalesCompel` CRM) | `sovereign` ($0) | Decision Card required for external email/CRM write |
| `workforce_finance` | Plutus (`:8787` `VIRTUAL_MIRROR`), Atlas, Vera | `sovereign` ($0) | Decision Card required for financial/billing writes |
| `business_pilot` | Atlas, Prospero, Plutus, Hera, Lyra (Zero-Noise Autonomous Ops) | `sovereign` ($0) | Fail-closed Decision Card gate on all external writes |

- **Free Tier (`https://www.openaw.org`)**: Sovereign local (`$0/task`, `preset="sovereign"`, non-commercial local execution).
- **Premium Tier (`https://a30.sh/workforce` / `https://aitherium.com/shop`)**: Isolated Aionyn-gated managed BusinessPilot, Workforce, SalesCompel CRM, Plutus CFO, and Copilot Fusion Pro.

## Presets

- `sovereign` — 100% local RTX 5090 + DGX Spark ($0.00/task, `allow_cloud_egress=false`, `max_task_usd=0.0`): Lyra (`aitherzeal-35b-orchestrator` + `metaskills` LoRA), Demiurge (`aitherzeal-35b-engineer-mixed` + `metaskills` LoRA), Ignis (`aitherzeal-35b-engineer-mixed` + `ignis` LoRA, `think=ON`), and Atlas/Closer (`aitherapex-284b` native `awzeal-d`, auto-promoting to `aitherapex-552b` when live, graceful fallback to `aitherzeal-35b-engineer-mixed`/`aitherzeal-35b`).
- `balanced` — Local Tier-0 ($0) + DeepSeek Flash builder/Ignis + surgical Gemini 4 Neon closer only on Ignis failure.
- `max` — Local Tier-0 + DeepSeek Flash + cross-family Ignis red-team + high-budget frontier closer.

## Environment Variables

- `AWROUTER_URL` (fallback: `AITHER_ROUTER_URL` or `AITHER_MICROSCHEDULER_URL`): awrouter base URL (defaults to `https://127.0.0.1:8150`).
- `AITHER_API_KEY`: Optional Bearer token for hosted `https://api.aitherium.com`.
- `AITHER_TENANT_ID` / `AITHER_WORKSPACE_ID`: Default tenant and workspace identifiers (`tnt_default` / `ws_default`).
