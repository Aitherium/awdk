---
name: awcopilot-to-awdesk
description: >-
  Guide users along the 3-rung browser-first graduation ladder: awcopilot in Chrome/Edge/Brave -> pair local awdk/awsh + awfind/Aither Search -> native awdesk (unified AitherBrowser + awbrowse dual-profile isolation) -> awnix.
---
<!-- Generated from the awskills pack (skills/awcopilot-to-awdesk.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# awcopilot-to-awdesk — browser-first graduation

1. **Rung 1 — Browser First (`awcopilot` at `https://app.aitherium.com`):** Zero install. Agent chat, **Aither Search** (internet + AitherNet via `awindex` / `awresearch`), Decision Cards, and remote control of linked machines.
2. **Rung 2 — Pair This Machine (`awdk` + `awsh` + `awfind`):**
   ```bash
   pip install awdk && adk login && adk harness up --profile standard --no-tui
   ```
   The same browser tab gains local files, `awsh` terminals (`:8362`), **`awfind`** local search, local `awzeal` GPU, and `NodeLink` remote access from mobile.
3. **Rung 3 — Native Shell (`awdesk` → `awnix`):** Wraps the exact same `awcopilot` UI with **one Chromium engine, two isolated profiles** (`AitherBrowser` for human logged-in tabs + `awbrowse` headless sandbox with zero access to personal cookies), OS-level floating Decision Cards, global `⌘K`/voice hotkeys, and supervised daemons.

Full guide: https://developer.aitherium.com/developers/awcopilot-to-awdesk

MIT-licensed, like everything in `awskills`.
