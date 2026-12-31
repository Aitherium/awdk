---
name: sophidora
description: >-
  Run and operate Sophidora — an open-source, Apache-2.0 clean-room Confluence
  replacement from OccupySaaS in Go and PostgreSQL 18 — with read-only container
  hardening, ZeroAuthy OIDC SSO, Confluence XML space import, and
  Decision-Card-gated awpack wiki tools across /wiki/api/v2/*,
  /api/sophidora/1/*, and /rest/api/content. Use when standing up a sovereign
  team wiki, migrating Confluence spaces, or publishing incident runbooks.
---
<!-- Generated from the awskills pack (skills/sophidora.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# sophidora — a team wiki you own

[Sophidora](https://github.com/occupysaas/sophidora) is an Apache-2.0, clean-room
team wiki from the [OccupySaaS](https://occupysaas.com) community, built to work
with clients written for Confluence's REST APIs (`/wiki/api/v2/spaces`,
`/wiki/api/v2/pages`, and native `/api/sophidora/1/search`).

**You are running their product.** Nothing here reimplements Sophidora, vendors
its binaries, or claims Atlassian affiliation.

## Run it with Compose or Podman

Sophidora requires Go, Node.js 26 (for building `web/`), and **PostgreSQL 18 or
later**. Its container runs with a read-only root filesystem, `cap_drop: [ALL]`,
and `no-new-privileges:true`:

```bash
git clone https://github.com/occupysaas/sophidora
cd sophidora
docker compose up -d --build
docker compose run --rm sophidora add-user \
  -email admin@example.com -name "Admin" -admin
```

Verify the server is actually serving:

```bash
curl -fsS http://127.0.0.1:8080/healthz || echo FAILED
```

## Check and import a Confluence XML export

Dry-run first (makes no changes), then import spaces and page history:

```bash
docker compose run --rm --no-deps -v ./export.zip:/export.zip:ro \
  sophidora check-export -file /export.zip
docker compose run --rm -v ./export.zip:/export.zip:ro \
  sophidora import -file /export.zip -owner admin@example.com
```

## Wire ZeroAuthy OIDC SSO

Set `SOPHIDORA_URL` to the public HTTPS origin whenever OIDC or SMTP is enabled.
The OIDC callback path is `/api/sophidora/1/oidc/callback`:

| Variable | Purpose |
|---|---|
| `SOPHIDORA_DATABASE_URL` | PostgreSQL 18 DSN (`postgres://sophidora@db/sophidora`) |
| `SOPHIDORA_URL` | Public HTTPS origin (e.g. `https://sophidora.example.com`) |
| `SOPHIDORA_PROXIES` | Trusted reverse-proxy CIDRs |
| `SOPHIDORA_OIDC_ISSUER` | ZeroAuthy tenant issuer URL (trailing slash) |
| `SOPHIDORA_OIDC_CLIENT_ID` | OIDC client ID |
| `SOPHIDORA_OIDC_CLIENT_SECRET` | OIDC client secret (keep in `0600` env file) |
| `SOPHIDORA_OIDC_NAME` | Sign-in button label (e.g. `ZeroAuthy SSO`) |

## Agent tools (`awpack/packs/sophidora`)

Install the first-party toolpack for Decision-Card-gated knowledge workflows:

```bash
adk pack validate --first-party ./awpack/packs/sophidora
adk pack enable sophidora
```

- `sophidora_list_spaces` — `GET /wiki/api/v2/spaces`
- `sophidora_search_articles` — `GET /api/sophidora/1/search` with automatic 404 fallback to `GET /wiki/api/v2/pages` + title token scoring (plus `/rest/api/content` compat)
- `sophidora_get_article` — `GET /wiki/api/v2/pages/{id}`
- `sophidora_article_upsert` — fail-closed Decision-Card-gated `POST /wiki/api/v2/pages` / `PUT /wiki/api/v2/pages/{id}`
- `sophidora_quadlet_render` — renders secret-free Podman Quadlet + ZeroAuthy OIDC + tunnel-routes snippets

## Traps

- **PostgreSQL 18+ is required.** Older PostgreSQL major versions will fail startup.
- **Search may return 404 on early builds.** Clients should fall back gracefully
  from `/api/sophidora/1/search` to `/wiki/api/v2/pages` title matching.
- **Anchor page URLs to your configured base URL.** Never trust an arbitrary
  external host in `_links.webui`.
- **Never skip Decision Cards on article writes.** Publishing or editing wiki
  pages must require explicit approval.
