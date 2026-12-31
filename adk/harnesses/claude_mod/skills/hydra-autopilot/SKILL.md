---
name: hydra-autopilot
description: >-
  Autonomous AI Ops Layer (HydraOpsOrchestrator) across all 10 Occupy Hydra
  heads. Consolidates operations into a single 60-second Morning Brief with
  graduated T0/T1/T2 trust tiers, hard T2 safety floors, Earned Autonomy
  tracking, 5 journaled cross-app playbooks, and SHA-256 tamper-evident receipts.
---
<!-- Generated from the awskills pack (skills/hydra-autopilot.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# hydra-autopilot — Autonomous AI Ops Layer for Occupy Hydra

Instead of babysitting 10 separate SaaS dashboards, `hydra-autopilot` routes
verified events from all 10 Occupy Hydra heads (`salescompel`, `signxline`,
`serenehr`, `servidora`, `sophidora`, `gidora`, `whisperwell`, `greetwell`,
`zeroauthy`, `microsec`) into **one 60-second Morning Brief & Decision Card
surface**.

## Graduated Trust Tiers

| Tier | Mode | Behavior |
|------|------|----------|
| `T0` | Silent Auto | Executes immediately and emits a SHA-256 `.anb`-compatible receipt for the overnight Morning Brief digest. |
| `T1` | Batched Morning Brief | Queues a `relay_decision_cards`-validated card eligible for 1-click Morning Brief batch approval. |
| `T2` | Real-Time Decision Card | Fails closed until individually approved by a lead/owner. **Never batch-approved.** |

### Mandatory Safety Floors
- `terminate_kill_switch` and `cve_to_patch` are **hard-locked at `T2`** — they
  never downgrade below `T2` and never auto-promote.
- Any event with `world_model_surprise >= 0.7` automatically escalates from
  `T0`/`T1` to `T2`.
- **Earned Autonomy** surfaces a 1-click promotion prompt once `>= 30` runs reach
  `>= 95%` untouched human approvals (never auto-promoting silently, and never
  promoting hard `T2` playbooks).

## 5 Journaled Cross-App Playbooks

1. `hire_to_onboard`: `SignXLine` signed offer -> `SereneHR` employee -> `ZeroAuthy` SSO/groups -> `Servidora` laptop/access W1 flow -> `Whisperwell` channels -> `Sophidora` onboarding handbook.
2. `terminate_kill_switch` (**hard `T2`**): `SereneHR` termination -> revokes `ZeroAuthy` + `Whisperwell` + `Servidora` + `Gidora` + `SalesCompel` sessions/tokens -> opens `Servidora` IT asset-return ticket -> `MicroSec` immutable audit seal.
3. `deal_to_delivery`: `SalesCompel` Closed-Won -> `openAW` Workspace -> `Servidora` onboarding -> `Gidora` delivery project -> `Sophidora` client space -> `Whisperwell` room.
4. `ticket_to_kb`: `Servidora` resolved incident -> sovereign `$0` local AI drafts `Sophidora` KB article -> `T1` Morning Brief publish approval.
5. `cve_to_patch` (**hard `T2`**): `MicroSec :8240` alert -> `Servidora` P1 + `awseal` receipt -> `Gidora` bug -> `Whisperwell` `#security-ops` -> `T2`-gated `awpatch` prod apply.

## Agent Tools (`awpack/packs/hydra-autopilot`)

- `hydra_morning_brief(workspace_id, state_path)`
- `hydra_dispatch_event(head, event_type, payload_json, workspace_id, idempotency_key, signature, timestamp, webhook_secret, world_model_surprise, state_path)`
- `hydra_trust_policy(workspace_id, action, playbook, tier, approved, decision_card_id, state_path)`
- `hydra_execute_playbook(playbook, payload_json, workspace_id, idempotency_key, world_model_surprise, approved, decision_card_id, approved_by, edited, state_path)`
- `hydra_rollback_receipt(receipt_id, workspace_id, reason, approved, decision_card_id, state_path)`
- `hydra_earned_autonomy_report(workspace_id, playbook, state_path)`
