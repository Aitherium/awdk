---
name: servidora
description: >-
  Run and operate Servidora — an open-source, Apache-2.0 clean-room ServiceNow
  replacement from OccupySaaS in Go and PostgreSQL 18 — with read-only container
  hardening, ZeroAuthy OIDC SSO, Sophidora knowledge linking, and
  Decision-Card-gated awpack agent tools across /api/now/table/*,
  /api/sn_sc/servicecatalog/*, and /api/servidora/1/*. Use when standing up a
  sovereign IT service desk, migrating ServiceNow workflows, or triaging
  incidents, SLAs, flows, and problems.
---
<!-- Generated from the awskills pack (skills/servidora.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# servidora — an IT service desk you own

[Servidora](https://github.com/occupysaas/servidora) is an Apache-2.0, clean-room
IT service desk on a general table engine from the
[OccupySaaS](https://occupysaas.com) community, built to work with clients
written for ServiceNow's Table API (`/api/now/table/{table}`) while adding
native catalog, SLA, flow, report, problem, CMDB, and Sophidora wiki-linking
endpoints under `/api/servidora/1/*`.

**You are running their product.** Nothing here reimplements Servidora, vendors
its binaries, or claims ServiceNow affiliation.

## Run it with Compose or Podman

Servidora requires Go, Node.js 26 (for building `web/`), and **PostgreSQL 18 or
later**. The container runs with a read-only root filesystem, `cap_drop: [ALL]`,
and `no-new-privileges:true`:

```bash
git clone https://github.com/occupysaas/servidora
cd servidora
docker compose up -d --build
docker compose run --rm servidora add-user \
  -email admin@example.com -name "Admin" -admin
```

Verify the server answers before configuring integrations:

```bash
curl -fsS http://127.0.0.1:8080/healthz || echo FAILED
```

## Wire ZeroAuthy OIDC SSO and Sophidora

Set `SERVIDORA_URL` to the public HTTPS origin whenever OIDC or SMTP is enabled.
The OIDC callback path is `/api/servidora/1/oidc/callback`:

| Variable | Purpose |
|---|---|
| `SERVIDORA_DATABASE_URL` | PostgreSQL 18 DSN (`postgres://servidora@db/servidora`) |
| `SERVIDORA_URL` | Public HTTPS origin (e.g. `https://servidora.example.com`) |
| `SERVIDORA_PROXIES` | Trusted reverse-proxy CIDRs |
| `SERVIDORA_OIDC_ISSUER` | ZeroAuthy tenant issuer URL (trailing slash) |
| `SERVIDORA_OIDC_CLIENT_ID` | OIDC client ID |
| `SERVIDORA_OIDC_CLIENT_SECRET` | OIDC client secret (keep in `0600` env file) |
| `SERVIDORA_OIDC_NAME` | Sign-in button label (e.g. `ZeroAuthy SSO`) |

## Agent tools (`awpack/packs/servidora`)

Install the first-party toolpack for Decision-Card-gated ITSM automation:

```bash
adk pack validate --first-party ./awpack/packs/servidora
adk pack enable servidora
```

- `servidora_table_query` / `servidora_table_upsert` — `/api/now/table/{table}`
- `servidora_ops_query` — read-only stats (`/api/now/stats/*`), attachments (`/api/now/attachment`), service catalog (`/api/sn_sc/servicecatalog/*`), and `/api/servidora/1/{sla,flows,reports,problems}/*`
- `servidora_action_dispatch` — Decision-Card-gated catalog orders, imports (`/api/now/import/*`), attachment metadata, flow triggers, problem creation, SLA acknowledgements, and report runs
- `servidora_quadlet_render` — renders secret-free Podman Quadlet + ZeroAuthy OIDC + tunnel-routes snippets

## Upgrade safely

Database migrations are **forward-only**. Always take a `pg_dump -Fc` backup
before upgrading:

```bash
docker compose exec -T db pg_dump -U servidora -Fc servidora > servidora.dump
docker compose stop servidora
```

## Traps

- **PostgreSQL 18+ is required.** Older PostgreSQL major versions will fail startup.
- **Keep OIDC secrets out of git.** Put `SERVIDORA_OIDC_CLIENT_SECRET` and
  `SERVIDORA_DATABASE_URL` in a `0600` `EnvironmentFile`, never inline in unit files.
- **Never skip Decision Cards on writes.** Incident creation, catalog orders,
  imports, and flow triggers must fail closed without explicit approval.
