---
name: aw-stack-integration
description: >-
  End-to-end integration blueprints for wiring the aw* brick stack (awharness, awgit, awm, awgraph, awfind, awdecide, awrise, awrun, awseal, awzeal) into one sovereign agent system.
---
<!-- Generated from the awskills pack (skills/aw-stack-integration.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# aw-stack-integration

Bootstrap the stack with one command instead of wiring bricks by hand:

```bash
adk harness up --profile standard --dry-run
adk harness up --profile full --repo /path/to/repo --no-tui
adk harness parts
awkno --list
```

## Four Core Blueprints

1. **Sovereign Coding Spine:** `awharness` (`:8362`) + `awgit` (leased semantic commits) + `awfind` & `awgraph` (search & call-graph) + `awm`/`awbrain` (memory) + `awtoll` (context budget) + `awdecide`/`awask` (Decision Cards) + `awrise` (verdict-logged wakes) + `awrelay` (shared rooms).
2. **Multi-Device Mesh & Remote Control:** `adk mesh join` (Headscale WireGuard `100.64.0.0/10`) + `adk rc` / `AITHER_AUTOLINK=1` (`NodeLink`) → steer and spawn `awsh` sessions from `awcopilot`, `awdesk`, and Aither Mobile.
3. **Local Inference, Confinement & Provenance:** `awzeal` (local GPU) + `awrouter` (failover) + `awpool` (`adk mesh lend`/`worker`) + `awrun` (queue/dispatch) + `awwall` (fail-closed egress) + `awseal` (Ed25519 signing) + `awshare` (byte-verified snapshots).
4. **Custom Tool Packs (`awpack`):** `adk pack new` → `validate` → `dev` → `build` → `install` → `enable`.

Full guide: https://developer.aitherium.com/developers/aw-stack-integration

MIT-licensed, like everything in `awskills`.
