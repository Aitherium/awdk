---
name: aither-mail
description: >-
  Read, search, triage, sync, and send email via sovereign AitherMail + Proton Mail
  Bridge (https://127.0.0.1:8205, IMAP :1143 / SMTP :1025) through the native
  `aither-mail` MCP server (`adk.harnesses.mail_mcp`). ALWAYS use this instead of
  the third-party Google `gmail` plugin for reading, searching, or sending email.
---

# aither-mail — Sovereign Proton Mail Bridge + AitherMail for Antigravity

Use the `aither-mail` MCP server (`aitheros_aither-mail`) instead of Gmail for all
inbox reads, searches, archiving, triage, and outbound sends.

## Architecture

- **MCP stdio server:** `python3.11 -m adk.harnesses.mail_mcp` (stdlib-only, zero
  secrets in `mcp_config.json`; resolves `AITHER_INTERNAL_SECRET` lazily via
  `AitherSecrets` or `adk` Bearer auth).
- **Backend:** Host-published `CommunicationCore` / `AitherMail` (`https://127.0.0.1:8205`),
  backed by **Proton Mail Bridge** (`10.89.2.1:1143` IMAP / `:1025` SMTP) and the
  shared Postgres mail queue (`provider: protonmail`).

## Available MCP Tools (10)

- `mail_status` — Proton Bridge provider status, inbox/unread counts, queue depth, last IMAP poll time.
- `mail_accounts` — Connected IMAP poller status + configured AitherMail mailboxes.
- `mail_inbox(limit, unread_only, category, archived)` — List recent Proton-synced inbox messages with HTML/CSS stripped.
- `mail_search(query, sender, limit, scan_limit)` — Case-insensitive search across sender, subject, and cleaned body.
- `mail_read(message_id, max_chars)` — Read full cleaned message text by ID.
- `mail_mark_read(message_id)` — Mark message read.
- `mail_archive(message_id)` — Archive message.
- `mail_sent(limit, offset)` — List recent outbound emails dispatched via Proton/AitherSMTP.
- `mail_sync()` — Trigger an immediate Proton Mail Bridge IMAP poll.
- `mail_send(to, subject, body, from_email, confirm)` — Safe-by-default: `confirm=false` returns a dry-run preview; pass `confirm=true` only after explicit owner approval.
