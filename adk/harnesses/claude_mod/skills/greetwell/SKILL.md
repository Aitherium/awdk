---
name: greetwell
description: >-
  Run and operate Greetwell — an open-source, Apache-2.0 clean-room Intercom
  replacement from OccupySaaS in Go and PostgreSQL 18 — with read-only
  container hardening, ZeroAuthy OIDC SSO, Servidora/Gidora escalation,
  Sophidora Help Center sync, and Decision-Card-gated awpack agent tools. Use
  when standing up a sovereign customer support inbox, embedding a website chat
  widget, triaging support conversations, or managing help-center articles and
  tags/segments.
---
<!-- Generated from the awskills pack (skills/greetwell.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# greetwell — a customer support desk you own

[Greetwell](https://github.com/occupysaas/greetwell) is an Apache-2.0,
clean-room customer support platform from the
[OccupySaaS](https://occupysaas.com) community, built in Go and PostgreSQL 18
with an Intercom-compatible API surface covering shared inbox conversations,
website chat widget configuration, tickets, Help Center articles, and
tags/segments.

**You are running their product.** Nothing here reimplements Greetwell, vendors
its binaries, or claims Intercom affiliation.

## Run it with Compose or Podman

Greetwell requires Go, Node.js (for building `web/`), and **PostgreSQL 18 or
later**. The container runs with a read-only root filesystem, `cap_drop: [ALL]`,
and `no-new-privileges:true`:

```bash
git clone https://github.com/occupysaas/greetwell
cd greetwell
docker compose up -d --build
docker compose run --rm greetwell add-user \
  -email admin@example.com -name "Admin" -admin
```

Verify the server answers before configuring integrations:

```bash
curl -fsS http://127.0.0.1:8080/healthz || echo FAILED
```

## Wire ZeroAuthy OIDC SSO

Set `GREETWELL_URL` to the public HTTPS origin whenever OIDC or SMTP is
enabled:

| Variable | Purpose |
|---|---|
| `GREETWELL_DATABASE_URL` | PostgreSQL 18 DSN (`postgres://greetwell@db/greetwell`) |
| `GREETWELL_URL` | Public HTTPS origin (e.g. `https://support.example.com`) |
| `GREETWELL_PROXIES` | Trusted reverse-proxy CIDRs |
| `GREETWELL_OIDC_ISSUER` | ZeroAuthy tenant issuer URL (trailing slash) |
| `GREETWELL_OIDC_CLIENT_ID` | OIDC client ID |
| `GREETWELL_OIDC_CLIENT_SECRET` | OIDC client secret (keep in `0600` env file) |
| `GREETWELL_OIDC_NAME` | Sign-in button label (e.g. `ZeroAuthy SSO`) |

## Agent tools (`awpack/packs/greetwell`)

Install the first-party toolpack for Decision-Card-gated support automation:

```bash
adk pack validate --first-party ./awpack/packs/greetwell
adk pack enable greetwell
```

- `greetwell_list_conversations` / `greetwell_get_conversation` — list and inspect inbox conversations
- `greetwell_reply_conversation` — Decision-Card-gated customer reply or internal note
- `greetwell_escalate_ticket` — Decision-Card-gated ticket escalation to Servidora ITSM or Gidora Issues
- `greetwell_help_center_search` — Help Center article search with Sophidora KB sync metadata
- `greetwell_widget_config` — inspect or Decision-Card-update website widget origins & branding
- `greetwell_manage_tags_segments` — list segments/tags and Decision-Card-gate tag creation & attachment

## Traps

- **PostgreSQL 18+ is required.** Older PostgreSQL major versions will fail startup.
- **Keep API tokens and OIDC secrets out of git.** Put `GREETWELL_API_TOKEN`,
  `GREETWELL_OIDC_CLIENT_SECRET`, and `GREETWELL_DATABASE_URL` in a `0600`
  `EnvironmentFile`, never inline in unit files.
- **Never skip Decision Cards on customer replies or escalations.** All writes
  fail closed without explicit operator approval.
