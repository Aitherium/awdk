---
name: datawell
description: >-
  Run and operate DataWell — an open-source, Apache-2.0 clean-room Databricks
  lakehouse replacement from OccupySaaS in Go, PostgreSQL 18, and S3 — with
  read-only container hardening, ZeroAuthy OIDC SSO, Unity Catalog governance,
  safe parameterized SQL, notebooks, MLflow, and fail-closed Decision-Card
  awpack agent tools. Use when standing up a sovereign lakehouse, auditing
  Unity Catalog grants, running read-only analytics SQL, or syncing OccupySaaS
  suite data.
---
<!-- Generated from the awskills pack (skills/datawell.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# datawell — a sovereign lakehouse you own

[DataWell](https://github.com/occupysaas/datawell) is an Apache-2.0, clean-room
lakehouse platform from the [OccupySaaS](https://occupysaas.com) community,
built in Go, PostgreSQL 18, and S3-compatible object storage with a
Databricks-compatible API surface covering Unity Catalog, SQL Statements,
workspace notebooks, jobs/runs, and MLflow experiment tracking.

**You are running their product.** Nothing here reimplements DataWell, vendors
its binaries, or claims Databricks affiliation.

## Run it with Compose or Podman

DataWell requires Go, Node.js (for building `web/`), **PostgreSQL 18 or later**,
and an S3-compatible bucket (e.g. MinIO / AitherStrata). The container runs
with a read-only root filesystem, `cap_drop: [ALL]`, and
`no-new-privileges:true`:

```bash
git clone https://github.com/occupysaas/datawell
cd datawell
docker compose up -d --build
docker compose run --rm datawell add-user \
  -email admin@example.com -name "Admin" -admin
```

Verify the server answers before configuring integrations:

```bash
curl -fsS http://127.0.0.1:8080/healthz || echo FAILED
```

## Wire ZeroAuthy OIDC SSO & S3 Storage

Set `DATAWELL_URL` to the public HTTPS origin whenever OIDC or SMTP is enabled:

| Variable | Purpose |
|---|---|
| `DATAWELL_DATABASE_URL` | PostgreSQL 18 DSN (`postgres://datawell@db/datawell`) |
| `DATAWELL_URL` | Public HTTPS origin (e.g. `https://datawell.example.com`) |
| `DATAWELL_S3_ENDPOINT` | S3 / MinIO endpoint URL |
| `DATAWELL_S3_BUCKET` | Lakehouse table & artifact bucket |
| `DATAWELL_OIDC_ISSUER` | ZeroAuthy tenant issuer URL (trailing slash) |
| `DATAWELL_OIDC_CLIENT_ID` | OIDC client ID |
| `DATAWELL_OIDC_CLIENT_SECRET` | OIDC client secret (keep in `0600` env file) |

## Agent tools (`awpack/packs/datawell`)

Install the first-party toolpack for fail-closed lakehouse automation:

```bash
adk pack validate --first-party ./awpack/packs/datawell
adk pack enable datawell
```

- `datawell_catalog_browse` — browse Unity Catalog catalogs, schemas, and tables
- `datawell_sql_query` — safe parameterized read-only SQL runner (rejects DML/DDL/DCL, comments, and stacked queries)
- `datawell_notebooks_list_export` — list workspace notebooks and export source with traversal guards
- `datawell_jobs_manage` — list jobs/runs and trigger jobs behind fail-closed `DATAWELL_API_TOKEN` auth + Decision Card
- `datawell_unity_permissions_audit` — audit Unity Catalog grants for broad principals or excessive privileges
- `datawell_mlflow_experiments` — search/summarize MLflow experiments and runs
- `datawell_suite_sync` — dry-run or Decision-Card-gated OccupySaaS Hydra suite snapshot sync

## Traps

- **PostgreSQL 18+ is required.** Older PostgreSQL major versions will fail startup.
- **Live job triggers and syncs fail closed without `DATAWELL_API_TOKEN`.** Put
  tokens and S3/OIDC secrets in a `0600` `EnvironmentFile`, never in git.
- **Never bypass read-only SQL checks.** Destructive DDL/DML belongs in audited,
  Decision-Card-approved pipelines rather than ad-hoc query tools.
