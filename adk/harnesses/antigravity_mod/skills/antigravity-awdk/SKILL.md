---
name: antigravity-awdk
description: Two-way Google Antigravity + awdk/awsh/awnode/AitherOS operating guide. Use when running adk antigravity setup/doctor, spawning or steering Antigravity sessions from awsh, delegating to local models, or configuring Google Managed Agents.
---

# Google Antigravity + awdk / awsh / awnode

This skill ships with the `awdk` Antigravity plugin and covers both directions of the integration.

## 1. Antigravity → awdk / awsh / awnode

- **Setup & audit**:
  ```bash
  adk antigravity setup [--repo /path/to/repo]
  adk antigravity doctor
  ```
- **MCP surfaces**:
  - `awdk-awsh` (`python3 -m adk.harnesses.mcp_stdio`) — drive peer harnesses (`awdk`, `codex`, `opencode`, `gemini`, `aither`, `antigravity`).
  - `awdk-local` (`python3 -S -m adk.awdelegate --mcp`) — delegate research/summarization to local models / local router so frontier context stays lean.
  - `aitherium` (`https://mcp.aitherium.com/mcp`) — Streamable HTTP connector to AitherOS cloud/fleet services.
- **Lifecycle hooks**: `adk.harnesses.antigravity_hooks` bridges Antigravity `SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `PostInvocation`, and `Stop` into `hookd` (`:8369/pdp` + `/run`), `awsettings-guard`, `awm`, `awrelay`, `awvoice`, and `~/.aither/steer/<conversationId>/`.
- **Settings & skills sync**:
  - `awsettings --domain antigravity pull|push` syncs portable Antigravity settings while keeping machine-local hostnames and credentials at home.
  - `awsettings antigravity show|check|set|apply` toggles runtime (`awnix` WSL with pinned `JETSKI_LS_PORT=47981` ↔ `windows`) and model provider (`gemini` ↔ `local` `awrouter` on `:8286`), persisted in `~/.aither/awsettings/antigravity-mode.json`.
  - From any agent with the `antigravity` pack enabled, call `antigravity_mode_get()` / `antigravity_mode_set(runtime=..., provider=...)` instead of editing `wsl_state.json` or env vars by hand.
  - `awskills` installer targets Antigravity directly via `--target antigravity`.

## 2. awdk / awsh / awdesk / awconnect → Antigravity

- **Harness registry**: `antigravity` is registered in `adk.harnesses.registry` (`adk shell new --harness antigravity`).
- **Live session discovery**: every active Antigravity conversation is recorded in `~/.aither/antigravity_sessions/` and surfaced in `GET /sessions/unified`, making it visible in **`awsh`**, **`awdesk`**, **`awconnect`**, and **`awfocus`**.
- **Steering**: drop a message via `awfocus ask <conversation_id> "<text>"` or the `antigravity_steer` toolpack tool; the `PreInvocation` / `Stop` hook drains `~/.aither/steer/<conversation_id>/` into the conversation.
- **Google Managed Agents**: configure BYOK with `adk agent managed byok --provider google` (backed by `GoogleManagedBackend` supporting both `google-antigravity` Python SDK and Gemini API).

## 3. WSL2 ↔ Windows Bridge & Hook Verification Traps

- **WSL2 NAT daemon discovery**: Inside WSL2, `127.0.0.1:8362` does not reach Windows `awsh`. Resolve the Windows host default gateway from `/proc/net/route` (`http://<gw>:8362`) and fall back to `/mnt/c/Users/<user>/.aither/harness_token` when `/root/.aither/harness_token` is absent.
- **Antigravity hook JSON contract (camelCase)**: Hook stdin passes `conversationId` and `toolCall: { id, name, args }` — always read `tc.get("args")` before `arguments`/`input`. On `GET :8362/decisions`, `session_id` lives at `card["source"]["session_id"]` (not top-level).
- **Decision-card lifecycle**: Register `ask_question` on both `PreToolUse` (raises high-urgency `blocked` card with clickable options from `toolCall.args.questions`) and `PostToolUse` (auto-cancels open `blocked` cards for that session once answered in Antigravity), plus `Notification` for permission/input prompts.
- **Windows `awsh` live-code check**: `AitherOS-Harness-Daemon` (`~/.aither/bin/harness-daemon.cmd`) must set `PYTHONPATH=<repo-root>\awdk;<repo-root>\AitherOS\packages\awreport` — if omitted or stale, Windows Python either falls back to an older installed `adk-*` snapshot or fails to boot with `ModuleNotFoundError: awreport`. After restarting `awsh`, verify both `http://127.0.0.1:8362/health` and `~/.aither/logs/harness-daemon.out.log`.
- **Prove hooks live with `-S`**: Always test hook changes with the exact invocation Antigravity runs (`/usr/bin/python3.11 -S .../antigravity_hooks.py <Event>`) and confirm a real card is created on `:8362/decisions` and cleanly auto-canceled on `PostToolUse`.
