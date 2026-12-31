---
name: serenehr
description: >-
  Run and automate SereneHR (Apache-2.0 OccupySaaS BambooHR-compatible HRIS)
  with PostgreSQL 18, ZeroAuthy OIDC SSO, and Decision-Card-gated employee
  directory, time-off balance/request approval, and cross-suite onboarding
  (SignXLine offers + Servidora W1 IT provisioning).
---
<!-- Generated from the awskills pack (skills/serenehr.md, github.com/Aitherium/awskills). Edit the pack, never this copy. -->

# serenehr — an HR system you own

[SereneHR](https://github.com/occupysaas/serenehr) is an Apache-2.0, clean-room
HRIS for companies of ~20–200 people from the [OccupySaaS](https://occupysaas.com)
community, built to work with programs written for BambooHR's REST API
(`/api/v1/employees/*`, `/api/v1/time_off/*`, `/api/v1/whos-out`) while adding
native role-access, approval-rule, and directory endpoints under
`/api/serenehr/1/*`.

**You are running their product.** Nothing here reimplements SereneHR, vendors
its binaries, or claims BambooHR affiliation.

## Run it with Compose or Podman

SereneHR requires **PostgreSQL 18 or later** and runs with a read-only root
filesystem, `cap_drop: [ALL]`, and `no-new-privileges:true`:

```bash
git clone https://github.com/occupysaas/serenehr
cd serenehr
docker compose up -d --build
docker compose run --rm serenehr add-user \
  -email admin@example.com -name "Admin" -admin
```

Verify the server answers before wiring integrations:

```bash
curl -fsS http://127.0.0.1:8080/healthz || echo FAILED
```

## Wire ZeroAuthy OIDC SSO & Company Settings

Set `SERENEHR_URL` to the public HTTPS origin whenever OIDC or SMTP is enabled.
The OIDC callback path is `/api/serenehr/1/oidc/callback`:

| Variable | Purpose |
|---|---|
| `SERENEHR_DATABASE_URL` | PostgreSQL 18+ DSN (`postgres://serenehr@db/serenehr`) |
| `SERENEHR_URL` | Public HTTPS origin without trailing path (e.g. `https://serenehr.example.com`) |
| `SERENEHR_TIME_ZONE` | IANA time zone (e.g. `America/New_York`; never `Local`) |
| `SERENEHR_CURRENCY` | 3-letter ISO currency code (e.g. `USD`) |
| `SERENEHR_PROXIES` | Trusted reverse-proxy CIDRs (e.g. `10.89.2.0/24`) |
| `SERENEHR_OIDC_ISSUER` | ZeroAuthy tenant issuer URL (trailing slash) |
| `SERENEHR_OIDC_CLIENT_ID` | Registered OIDC client ID |
| `SERENEHR_OIDC_CLIENT_SECRET` | OIDC client secret (store in `0600` env file) |
| `SERENEHR_OIDC_NAME` | Sign-in button label (e.g. `ZeroAuthy SSO`) |

## Agent tools (`awpack/packs/serenehr`)

Install the first-party toolpack for Decision-Card-gated HR automation:

```bash
adk pack validate --first-party ./awpack/packs/serenehr
adk pack enable serenehr
```

- `serenehr_directory` — `/api/v1/employees/directory` and `/api/serenehr/1/directory`
- `serenehr_employee_get` — `/api/v1/employees/{id}` with field selection
- `serenehr_time_off_query` — balances (`/api/v1/employees/{employeeId}/time_off/calculator`), requests (`/api/v1/time_off/requests`), and who's-out (`/api/v1/whos-out`)
- `serenehr_time_off_decision` — Decision-Card-gated time-off request creation (`PUT /api/v1/employees/{employeeId}/time_off/request`) and status decision (`PUT /api/v1/time_off/requests/{requestId}/status`)
- `serenehr_employee_onboard` — Decision-Card-gated employee creation (`POST /api/v1/employees`) linked to SignXLine offer packets and Servidora W1 IT provisioning
- `serenehr_quadlet_render` — renders secret-free Podman Quadlet + ZeroAuthy OIDC + tunnel-routes snippets

## Traps

- **PostgreSQL 18+ is required.** Older PostgreSQL major versions will fail startup.
- **Never set `SERENEHR_TIME_ZONE=Local`.** PostgreSQL requires an explicit IANA zone.
- **Never put real employee data in logs or issues.** Keep all tokens and secrets in `0600` env files.
- **Never skip Decision Cards on HR writes.** Time-off approvals and employee onboarding must fail closed without explicit confirmation.
