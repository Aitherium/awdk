---
name: whisperwell
description: >-
  Connect agents, mobile/desktop clients (whisperwell-mobile / zulip-flutter),
  and bots to Whisperwell (Zulip /api/v1/* team chat) over AitherRelayZulip,
  openaw.org Workspaces, or self-hosted Zulip/Whisperwell servers. Covers
  Decision-Card-gated sends, broadcasts, stream creation, Occupy Hydra
  linkifiers (INC-*, GID-*, KB-*, OPP-*, HR-*), ZeroAuthy OIDC, and Podman
  Quadlet rendering.
---
<!-- Generated from the awskills pack (skills/whisperwell.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# whisperwell — sovereign topic-threaded team chat

**Whisperwell** exposes the Apache-2.0 Zulip `/api/v1/*` REST & Events protocol
across three interoperable backends:

1. **`AitherRelayZulip`** (the AitherOS communication-services adapter, module `AitherRelayZulip.py`) —
   protocol adapter over `AitherRelay` forwarding only the caller's own Bearer
   token (zero privileged internal credentials) with per-user event queues and
   Occupy Hydra linkifiers (`INC-*`, `GID-*`, `KB-*`, `OPP-*`, `HR-*`, `DOC-*`).
2. **`openaw.org` Workspaces** (`cloudflare/openaw-app/src/workspace-whisperwell.js`) —
   Zulip `/api/projects/:slug/whisperwell/api/v1/*` backed by D1 Space channels,
   messages, and reactions, plus optional SSRF-guarded `live_proxy` to a
   self-hosted Whisperwell/Zulip server.
3. **Self-hosted Whisperwell / upstream Zulip** — works natively with
   `whisperwell-mobile` (`com.occupysaas.whisperwell`) and standard Zulip bots.

## Environment variables

| Variable | Purpose |
|---|---|
| `WHISPERWELL_URL` | HTTPS base URL (e.g. `https://whisperwell.example.com` or `https://www.openaw.org/api/projects/<slug>/whisperwell`) |
| `WHISPERWELL_EMAIL` | Bot or user email for HTTP Basic Auth |
| `WHISPERWELL_API_KEY` | Zulip/Whisperwell API key (keep in `0600` env file) |

## Agent tools (`awpack/packs/whisperwell`)

```bash
adk pack validate --first-party ./awpack/packs/whisperwell
adk pack enable whisperwell
```

- `whisperwell_list_streams` — list subscribed streams and optional stream topics
- `whisperwell_read_messages` — read/search messages with Zulip `narrow` filters
- `whisperwell_send_message` — Decision-Card-gated stream/topic or direct message
- `whisperwell_broadcast` — Decision-Card-gated multi-stream announcement
- `whisperwell_create_stream` — Decision-Card-gated stream creation & subscription
- `whisperwell_quadlet_render` — renders secret-free Podman Quadlet + ZeroAuthy OIDC + tunnel-routes snippets

## Security checklist

- Never pass `http://` or private/metadata hosts to `WHISPERWELL_URL` (SSRF guard fails closed).
- All outbound writes require explicit Decision Card approval (`approved=True` + `decision_card_id`).
- `AitherRelayZulip` enforces per-user auth + room RBAC on every non-discovery route and never holds `AITHER_INTERNAL_SECRET`.
