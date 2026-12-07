# Kape De Manubag — Documentation Index

This directory contains historical implementation records plus (in
`docs/deployment/`) the current operational deployment documentation.

## Current operational documentation

| Document | Purpose |
|---|---|
| [deployment/office-ubuntu.md](deployment/office-ubuntu.md) | **Authoritative** office Ubuntu Docker deployment procedure: architecture, environment contract, routine deployment, migration safety, maintenance mode, backups, health checks, rollback, troubleshooting, prohibited commands |
| [../README.md](../README.md) | Project overview, local development setup, deployment index, environment configuration |
| [../.env.example](../.env.example) | Environment variable reference (no secret values) |
| [../compose.production.yaml](../compose.production.yaml) | Production stack: web + PostgreSQL, Gunicorn, ports, volumes, healthcheck |
| [../compose.yaml](../compose.yaml) | Local development Docker stack |
| [../Dockerfile](../Dockerfile) | Shared image definition; default CMD is development-only |
| [../gunicorn.conf.py](../gunicorn.conf.py) | Production Gunicorn configuration (gthread) |
| [../render.yaml](../render.yaml) | Render service configuration |
| [../build.sh](../build.sh) | Render build script (not for the office server) |
| [../DEPLOY_PYTHONANYWHERE.md](../DEPLOY_PYTHONANYWHERE.md) | **Historical/legacy** PythonAnywhere guide — not the office procedure |

Deployment entry points by target:

- **Local development:** `README.md` Quick Setup, `setup.sh` / `setup.bat`, or
  `compose.yaml`.
- **Render:** `render.yaml` plus `build.sh`; see the deployment section in
  `README.md`.
- **Office Ubuntu Docker:** `docs/deployment/office-ubuntu.md` only.
- **PythonAnywhere:** historical reference only; do not use for the office
  server.

## Historical phase reports

The remaining files in this directory are records of past implementation,
verification, conversion, and audit work. They describe the state of the
project at the time they were written. They are **not** current deployment
procedures, and commands or data claims in them may be obsolete (several refer
to SQLite development databases, sample fixtures, or pre-Docker deployments).

### Readiness, verification, and cutover

- `phase1-verification-report.md`
- `phase1.1-pre-cutover-hardening.md`
- `phase1.2-postgresql-concurrency-verification.md`
- `phase1.3-pre-cutover-readiness-review.md`
- `phase1.4-client-data-validation-matrix.md`
- `phase1-cutover-service.md`
- `phase2.2-post-initialization-functional-verification.md`
- `phase2.3-verification-gap-closure-plan.md`
- `phase2a-product-cutover-readiness.md`
- `v1-verification-report.md`
- `v2-verification-record.md`

### Inventory architecture and conversion records

- `Kape De Manubag — Ingredient-Based Inventory Revised Architecture (Rev3).md`
- `legacy-inventory-dependency-audit.md`
- `phase2b-legacy-inventory-retirement-plan.md`
- `phase4-mode-correct-inventory-ui.md`
- `phase6a-controlled-conversion-preflight.md`
- `phase6b-b1-burger-conversion.md`
- `phase6c-b2-rice-meals-conversion.md`
- `phase6d-b3-combos-pasta-conversion.md`
- `phase6e-b4-snacks-sides-conversion.md`
- `phase6f-b5-coffee-milk-tea-conversion.md`
- `phase6g-b6-specialty-drinks-conversion.md`
- `phase7a-legacy-inventory-retirement-audit.md`

### Plans, investigations, and decision records

- `phase-5b2-final-plan.md`
- `phase-5b2-implementation-plan.md`
- `phase-5b2-planning-corrections.md`
- `phase-5b2-idempotency-guard-final.md`
- `phase-5b3-implementation-plan.md`
- `phase-5b3-investigation-report.md`
- `phase-5b-investigation-and-implementation-plan.md`
- `phase-6a-owner-decision-record.md`
- `phase-6a-implementation-plan.md`
- `Phase 7.3 - Ingredient Movement Dashboard Decision Record.md`
- `Phase 7.4 - Reports Decision Record.md`
- `Phase 7.4 - Reports Implementation Plan.md`

### Audits and data cleanup

- `deactivated-records-deletion-impact-audit.md`
- `deactivated-records-cleanup-execution-report.md`
- `phase5-sample-inventory-configuration.md`

## Guidance

- Use only the current operational documents for deployment, migration, and
  recovery work.
- Treat phase reports as historical context. Do not copy commands from them
  into production, and do not assume the data state they describe still exists.
- If a phase report conflicts with `docs/deployment/office-ubuntu.md` or
  `compose.production.yaml`, the current operational documentation wins.
