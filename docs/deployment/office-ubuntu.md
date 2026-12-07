# Office Ubuntu Docker Deployment Guide

**Status:** authoritative deployment procedure for the existing office Ubuntu
Docker server.

**Repository configuration reviewed:** 2026-12-04. The service definitions in
`compose.production.yaml` are the source of truth for the stack described here.

**Scope:** this guide covers the office Ubuntu server only. It does not cover
local development, Render, Railway, or PythonAnywhere.

- Local development: `README.md` (Quick Setup) and `compose.yaml`
- Render: `render.yaml` and `build.sh`
- PythonAnywhere: `DEPLOY_PYTHONANYWHERE.md` (historical/legacy, not applicable)
- Environment variable reference: `.env.example`

---

## 1. Verified repository configuration vs. unverified server details

Nothing in this section is a claim about the live server. Items marked
**VERIFY** must be confirmed on the server before they are relied on.

### Verified from the repository

| Fact | Source |
|---|---|
| Compose project name is `kape-de-manubag` | `compose.production.yaml:20` |
| Web image is built from the repository `Dockerfile`, tagged `kape-de-manubag:prod` | `compose.production.yaml:24-27` |
| Web container is named `kape-de-manubag-web` | `compose.production.yaml:28` |
| Database container is named `kape-de-manubag-db`, image `postgres:16-alpine` | `compose.production.yaml:86-88` |
| App is published on the host loopback address only: `127.0.0.1:7061` → container port `8000` | `compose.production.yaml:63-64` |
| Web waits for a healthy database before starting | `compose.production.yaml:66-68` |
| Startup command runs `collectstatic --noinput`, then `exec gunicorn --config gunicorn.conf.py kape_de_manubag.wsgi:application` | `compose.production.yaml:55-57` |
| Startup does **not** run migrations | `compose.production.yaml:14` |
| Gunicorn uses `gthread`, 4 threads, `WEB_CONCURRENCY` workers (compose sets `1`), timeout 120s, and binds `0.0.0.0:${PORT}` (compose sets `PORT=8000`) | `gunicorn.conf.py:20-43`; `compose.production.yaml:38-41` |
| Persistent binds: `./media` → `/app/media`, `./runtime/staticfiles` → `/app/runtime/staticfiles` | `compose.production.yaml:59-61` |
| PostgreSQL data bind: `./postgres_data` → `/var/lib/postgresql/data` | `compose.production.yaml:95-96` |
| Database publishes no host ports | `compose.production.yaml:98-99` |
| Dedicated bridge network `kape-de-manubag-prod` | `compose.production.yaml:115-122` |
| Healthcheck calls `http://127.0.0.1:8000/health/` with a 45s start period | `compose.production.yaml:70-79` |
| `/health/` is public, checks the database and collected static files, and returns 503 when degraded | `kape_de_manubag/urls.py:16`; `kape_de_manubag/health.py:20-90` |
| Production settings require `SECRET_KEY`, `ALLOWED_HOSTS`, and a deliberate database choice when `DEBUG=False` | `kape_de_manubag/settings.py:75-96`, `:161-206` |
| Production system check `accounts.E001` requires `MFA_ENCRYPTION_KEY` | `apps/accounts/checks.py:27-36` |
| Stage 2 migrations `accounts/0008_alter_customuser_role.py`, `orders/0026_order_updated_id_index.py`, and `orders/0027_alter_orderingredientreservation_order_and_more.py` must be present in the deployed revision (§6.6) | `git status` / deployed checkout |

### Unverified server details — **VERIFY before use**

| Detail | Where it appears | What to verify |
|---|---|---|
| Project directory `/home/publicusr/shanne/Kape-De-Manubag` | `compose.production.yaml:3` | Actual clone/copy path, ownership, available disk space |
| Caddy proxy and TLS | `compose.production.yaml:17-18` | Caddyfile location, proxy target `127.0.0.1:7061`, TLS certificate, firewall |
| Public URL `https://103.68.157.45:7060/` | deployment context, not in repo | DNS/host, certificate, proxy hop, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS` |
| Docker / Compose versions | not in repo | `docker --version`, `docker compose version`; top-level `name:` and `depends_on.condition` require a current Compose v2 |
| Contents of the server `.env` | not in repo | Presence (never print values) of every variable in §3 |
| Directory permissions for `media/`, `runtime/staticfiles/`, `postgres_data/` | not in repo | Ownership/writability by the container (the image runs as root by default) |
| Production migration state | not in repo | `django_migrations` contents; never assume it matches local development |
| Backup destination, retention, and restore drills | not in repo | Off-host storage, encryption, retention owner |

If a step in this guide depends on one of these details, the guide says
**VERIFY** rather than supplying a value.

---

## 2. Architecture

```
Internet
  │  (TLS terminated by a host-level proxy — VERIFY)
  ▼
Caddy on the Ubuntu host              [not part of this repository]
  │  proxy to 127.0.0.1:7061          [VERIFY]
  ▼
docker compose -f compose.production.yaml
  ├── kape-de-manubag-web
  │     image: kape-de-manubag:prod
  │     collectstatic → Gunicorn (gthread) on 0.0.0.0:8000
  │     mounts: ./media, ./runtime/staticfiles
  │     healthcheck: /health/
  └── kape-de-manubag-db
        image: postgres:16-alpine
        no host ports
        mount: ./postgres_data
        network: kape-de-manubag-prod
```

There is **one** web container. Recreating it is a brief outage; there is no
rolling deployment. The database is a separate service and should normally
remain running while the web container is recreated.

---

## 3. Environment contract

Compose uses the project `.env` in two different ways, and they are not
interchangeable:

- **Project-level interpolation.** Compose reads `.env` from the project
directory (the directory containing `compose.production.yaml`) to substitute
`${VARIABLE}` references such as `DATABASE_URL`. Variables already set in the
invoking shell environment take precedence over values from this file.
- **Container environment.** `env_file: .env` (`compose.production.yaml:47`)
injects the file's variables into the web container, where Django reads them.
`env_file` does not by itself supply values for Compose `${...}`
interpolation.

The explicit `environment:` values (`:49-65`) are applied on top of `env_file`
and win over the same names.

Use `.env.example` as the variable reference. Never commit `.env` and never
print its values in logs or tickets.

### Set by Compose (do not override casually)

| Variable | Value in Compose | Effect |
|---|---|---|
| `DEBUG` | `"False"` | Forces production mode and production system checks |
| `PORT` | `"8000"` | Gunicorn bind port; changing it also requires changing the healthcheck and port mapping |
| `STATIC_ROOT` | `/app/runtime/staticfiles` | `collectstatic` output, bind-mounted |
| `LOG_TO_STDOUT` | `"1"` | Logs go to the container log stream |
| `WEB_CONCURRENCY` | `"1"` | One Gunicorn worker; each worker has 4 gthread threads |
| `PYTHONUNBUFFERED`, `PYTHONDONTWRITEBYTECODE` | `"1"` | Runtime hygiene |
| `DATABASE_URL` | Constructed from `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` and host `db` | The `:?` syntax fails `docker compose up` if any of the three is missing |

### Required in the server `.env` (presence only; VERIFY, never print values)

| Variable | Why |
|---|---|
| `SECRET_KEY` | Startup fails when `DEBUG=False` and it is missing |
| `ALLOWED_HOSTS` | Startup fails if missing or set to `*` |
| `CSRF_TRUSTED_ORIGINS` | Required for HTTPS staff logins/forms through the public origin |
| `MFA_ENCRYPTION_KEY` | Production system check `accounts.E001` fails startup/migrate if missing or malformed |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Used to build `DATABASE_URL`; must match the existing database |

Optional/occasionally relevant: `GUNICORN_TIMEOUT`, mail, Cloudinary, Resend,
Gemini, and SMS variables documented in `.env.example`.

`MFA_ENCRYPTION_KEY` must be a valid Fernet key (32 url-safe base64-encoded
bytes), not an arbitrary random string; generate one with
`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.

**Database password encoding.** `POSTGRES_PASSWORD` is used twice: as the
actual PostgreSQL password for the `db` service, and verbatim inside
`DATABASE_URL`. Compose interpolates it into the URL without encoding, so the
password must consist of URL-safe characters (letters, digits, `- _ . ~`).
This configuration therefore does **not** support percent-encoding only one of
the two uses. Supporting arbitrary passwords would require two variables — a
raw `POSTGRES_PASSWORD` for the database and a separate URL-encoded value for
`DATABASE_URL` — which is recorded here as a future improvement, not part of
the current setup (`compose.production.yaml:61-64`).

**Database selection:** do not set `ALLOW_SQLITE_IN_PRODUCTION` on the office
server. Production must use the PostgreSQL service; setting a SQLite opt-in
alongside `DATABASE_URL` makes settings refuse to start
(`kape_de_manubag/settings.py:182-206`).

---

## 4. First-time setup (new server or rebuilt host)

All steps require a verified project path. Replace `<project-dir>` only after
confirming it.

1. **VERIFY host prerequisites**
   ```bash
   docker --version
   docker compose version
   cd <project-dir>
   pwd
   df -h .
   ```

2. **VERIFY the deployment revision is complete**
   ```bash
   git rev-parse HEAD
   git status --porcelain
   git log -1 --oneline
   test -f apps/accounts/migrations/0008_alter_customuser_role.py && echo present
   test -f apps/orders/migrations/0026_order_updated_id_index.py && echo present
   test -f apps/orders/migrations/0027_alter_orderingredientreservation_order_and_more.py && echo present
   ```
   If the deployment is produced from a Git revision, all three Stage 2
   migrations must be committed and present in it. A checkout without them
   cannot apply those migrations (see §5 Step 0 and §6.6).

3. **VERIFY directories exist and are writable**
   ```bash
   ls -ld media runtime runtime/staticfiles postgres_data
   ```
   Do not create or chown anything until the expected ownership is confirmed.

4. **VERIFY the environment file**
   ```bash
   test -f .env && echo ".env exists"
   docker compose -f compose.production.yaml config --quiet
   ```
   `config --quiet` validates interpolation without printing secrets. It does
   not prove the values are correct.

5. **Build the image without starting anything**
   ```bash
   docker compose -f compose.production.yaml build web
   ```

6. **Start the database and wait for health**
   ```bash
   docker compose -f compose.production.yaml up -d db
   docker inspect --format '{{.State.Health.Status}}' kape-de-manubag-db
   ```

7. **Apply migrations with the new image (first-time setup has no old app
   serving traffic)**
   ```bash
   docker compose -f compose.production.yaml run --rm --no-deps -T web \
     python manage.py migrate --noinput
   ```

8. **Create the first administrator** (only if the database has none)
   ```bash
   docker compose -f compose.production.yaml run --rm --no-deps -T web \
     python manage.py createsuperuser
   ```
   Alternatively use the documented `create_superuser_env` flow; do not invent
   credentials in this document.

9. **Start web and verify health**
   ```bash
   docker compose -f compose.production.yaml up -d --no-deps web
   docker compose -f compose.production.yaml ps
   curl -fsS http://127.0.0.1:7061/health/     # VERIFY port on this host
   ```
   Then verify the public origin and a staff login through the proxy
   (**VERIFY** proxy/TLS details).

---

## 5. Routine deployment

Run from the verified project directory. Do not run `build.sh` on this server;
that script is Render-specific and would install packages and migrate on the
host outside Docker.

### Step 0 — Preflight: fetch and check out the approved commit

Deploy an exact commit, not a moving branch tip. Every value in angle
brackets is **VERIFY** on the server.

```bash
cd <PROJECT_DIR>                          # VERIFY: deployment checkout path
git remote -v                             # VERIFY: approved remote name/URL
git fetch --prune <REMOTE>                # VERIFY: remote is the approved repo
git checkout --detach <APPROVED_COMMIT_SHA>   # exact 40-character commit
```

Verify the checkout before doing anything else:

```bash
git rev-parse HEAD                        # must equal <APPROVED_COMMIT_SHA>
git status --porcelain                    # must print nothing
git log -1 --oneline                      # recorded in Step 9
```

Record the approved branch name as metadata for the deployment log, but
deploy the commit SHA: `<APPROVED_BRANCH>` and `<APPROVED_COMMIT_SHA>` are
**VERIFY** values supplied by the release owner. If a branch must stay checked
out for local tooling, confirm `git rev-parse HEAD` still equals the approved
SHA before building.

Confirm the three Stage 2 migrations are in this revision (a Git-based build
cannot contain a migration that was never committed):

```bash
test -f apps/accounts/migrations/0008_alter_customuser_role.py
test -f apps/orders/migrations/0026_order_updated_id_index.py
test -f apps/orders/migrations/0027_alter_orderingredientreservation_order_and_more.py
echo "Stage 2 migrations present"
```

A dirty working tree becomes part of the image if built here, so record the
state; the four commands above should show a clean checkout of the approved
commit. Then record the running stack:

```bash
docker compose -f compose.production.yaml ps
docker image inspect kape-de-manubag:prod --format '{{.Id}}' 2>/dev/null || true
```

### Step 1 — Tag the current image for rollback

```bash
docker tag kape-de-manubag:prod kape-de-manubag:prod-prev-$(date +%Y%m%d-%H%M)
```

If the tag does not exist yet (first deployment), record that there is no
previous image to roll back to.

### Step 2 — Back up PostgreSQL and media, and verify the backups

See §7. Never skip this step because "the migration is small".

### Step 3 — Build the new image (no runtime change)

```bash
docker compose -f compose.production.yaml build web
```

Do **not** use `up -d --build` here: it recreates web before migrations are
reviewed or applied.

### Step 4 — Verify the database service

```bash
docker compose -f compose.production.yaml up -d db
docker compose -f compose.production.yaml ps db
docker inspect --format '{{.State.Health.Status}}' kape-de-manubag-db
```

### Step 5 — Review migration history and the pending plan

Current database history (authoritative, independent of the image):

```bash
docker compose -f compose.production.yaml exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -c "SELECT app, name FROM django_migrations ORDER BY id;"'
```

Pending plan and graph from the **new** image:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py showmigrations --plan
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py migrate --plan
```

Stop and reconcile if:

- a row in `django_migrations` has no matching migration in the new image;
- the plan is unexpectedly large (this can indicate a stale deployment);
- any pending migration is in the incompatible list in §6 and the old web
  container is still serving.

### Step 6 — Apply migrations

Choose one path:

**6a. Compatible pending set only** (new tables, nullable columns, indexes,
metadata changes — see §6). The old container may stay online:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py migrate --noinput
```

Use a low-traffic window and consider a session lock timeout so an `ALTER
TABLE` cannot wait indefinitely behind a long transaction.

**6b. Any incompatible migration pending, or compatibility cannot be proven**
(conservative default). Stop the old web first:

```bash
docker compose -f compose.production.yaml stop web
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py migrate --noinput
docker compose -f compose.production.yaml up -d --no-deps web
```

Downtime starts at `stop web` and ends when the new container passes its
healthcheck. The database stays up; the web port returns errors or a proxy
error during the gap (**VERIFY** the exact proxy response).

### Step 7 — Recreate web with the new image

If 6a was used:

```bash
docker compose -f compose.production.yaml up -d --no-deps web
```

Do not run `down` (it would also stop the database) and do not run `down -v`.

### Step 8 — Verify

**Local container health**

```bash
docker compose -f compose.production.yaml ps
docker compose -f compose.production.yaml logs --tail=100 web
docker inspect --format '{{.State.Health.Status}}' kape-de-manubag-web
curl -fsS http://127.0.0.1:7061/health/          # VERIFY port
```

Check `/health/` returns HTTP 200 with `"status": "ok"`.

**Public HTTPS smoke test.** Use the office-provided public origin recorded in
§1 (`https://103.68.157.45:7060/`). Host, port and TLS are **VERIFY** items:
confirm them with the operator before treating a result as meaningful.

```bash
curl -fsS https://103.68.157.45:7060/health/     # VERIFY host/port/TLS
curl -sS -o /dev/null -w '%{http_code}\n' https://103.68.157.45:7060/
```

A healthy public check returns 200 with `"status": "ok"` over HTTPS (not a
proxy error, TLS warning, or login redirect for `/health/`). A failure here
means the public path/proxy differs from §1 — stop and confirm it rather than
changing this guide from the local result.

**Polling-feed smoke test.** Stage 2 replaced SSE with polling. These requests
match the real routes; staff JSON endpoints require an authenticated
cashier/admin session, so the authenticated check is done from the browser
rather than by handling credentials on the command line.

1. Unauthenticated marked poll must be JSON `401`, not an HTML login page:

   ```bash
   curl -sS -o /tmp/kdm-poll.json -w '%{http_code}\n' \
     -H 'X-KDM-Poll: 1' http://127.0.0.1:7061/orders/api/live/baseline/
   head -c 300 /tmp/kdm-poll.json
   ```

   Expected: `401` and a body containing `"error": "auth_required"`. The
   response carries `Cache-Control: no-store` (visible with `curl -si`).
   Unmarked requests to the same URL must still redirect (`302`) to login in a
   browser.

2. Authenticated baseline and feed, from a signed-in staff browser tab on the
   order list (`/orders/`), in the developer console:

   ```js
   const h = {'X-KDM-Poll': '1'};
   const base = await (await fetch('/orders/api/live/baseline/?page_max_order_id=0', {headers: h})).json();
   console.log(base);   // watermark, baseline_ts, baseline_max_order_id, sections.orders
   const feed = await (await fetch('/orders/api/live/?watermark=' + encodeURIComponent(base.watermark), {headers: h})).json();
   console.log(feed);   // orders[], has_more, next_cursor, watermark, batch
   ```

   Expected: `200` JSON. A `401`/`403` here means the session/role is wrong;
   neither response may be an HTML page. The same pattern checks the kitchen
   board snapshot (`/kitchen/api/orders/`, kitchen staff) and the dashboard
   summary (`/dashboard/summary/`, cashier/admin).

Then verify: staff login, POS checkout, dashboard, kitchen view, one order
tracker page, and static assets in a browser. Confirm `migrate --plan` is
empty afterwards:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py migrate --plan
```

### Step 9 — Record the deployment

Record revision, image ID, backup filenames/hashes, migrations applied, start
and end time, operator, and health/smoke results. Retain the previous image
tag until the next successful deployment.

---

## 6. Migration safety

Production migration state is **unknown** until verified from
`django_migrations`. Never infer it from local development. Local SQLite
migrations, including `accounts/0008`, `orders/0026`, and `orders/0027`, say
nothing about the office PostgreSQL database.

### 6.1 Why some migrations are not backward-compatible

With Django 4.2 on PostgreSQL, adding a `NOT NULL` column creates it with a
default and then **drops the database default**. The currently running old
image does not know the new column, so its `INSERT` omits it and PostgreSQL
rejects the row. Reads and ordinary updates keep working; inserts fail.

Examples in this repository (only relevant if still unapplied):

| Migration | Old-code path affected |
|---|---|
| `orders/0012_orderitem_category_snapshot.py` | `OrderItem` inserts (checkout) |
| `orders/0021_order_gcash_fields.py` | `Order` inserts (checkout) |
| `orders/0023_phase4a_orderitem_inventory_mode.py` | `OrderItem` inserts (checkout) |
| `inventory/0002_inventorylog_source_reason.py` | `InventoryLog` inserts (legacy order flow) |
| `inventory/0003_inventorylog_product_snapshot.py` | `InventoryLog` inserts |
| `menu/0008_phase4a_product_inventory_tracking_mode.py` | `Product` inserts (admin) |
| `menu/0002`, `0003`, `0006` | `Category` / `Product` inserts (admin) |
| `accounts/0004_customuser_profile_image_filename.py` | `CustomUser` inserts (staff creation) |
| `finance/0002_dailyfinance_is_auto_generated.py` | `DailyFinance` inserts |

### 6.2 The dependency cascade matters

A seemingly additive migration can force incompatible ancestors. For example:

```
orders/0025 → inventory/0008 → menu/0008
             → inventory/0007 → inventory/0006 → inventory/0005
             → orders/0022 → orders/0021
orders/0024 → latest accounts migration (0007)
inventory/0009 → orders/0025
```

If production is behind on `orders/0025`, applying it will also apply
`orders/0021` and `menu/0008`. Always review the full plan, not just the newest
filename.

### 6.3 When migrating while the old app stays online is acceptable

All of the following must hold:

- the pending plan contains only new tables, nullable columns, indexes, or
  metadata changes;
- no pending migration adds a `NOT NULL` column to an existing table that the
  running old image inserts into;
- the plan has been reviewed against the running image's actual model surface,
  not assumed;
- a verified backup exists;
- the window is low-traffic, and lock timeouts are considered.

Otherwise use the conservative procedure in §6.4. When in doubt, use the
conservative procedure.

### 6.4 Conservative procedure (default when uncertain)

1. Announce the maintenance window.
2. Back up and verify.
3. Build the new image.
4. Review the plan.
5. `stop web` — this removes all old-schema writers.
6. Run migrations with the **new** image in a one-off container.
7. Start the new web container and verify health.
8. If migration fails, it rolls back transactionally; start the old container
   again with `docker compose -f compose.production.yaml start web` (this
   reuses the stopped container's old image, provided it was not recreated).
9. If migration succeeds but the new container fails, do not assume the old
   image is safe: the schema has moved forward. Fix forward, or restore the
   verified backup with explicit approval (§7).

### 6.5 Irreversible or destructive migrations

| Migration | Consequence |
|---|---|
| `orders/0005_migrate_queued_to_preparing.py` | Rewrites `queued` → `preparing`; reverse is a no-op |
| `orders/0006_convert_card_payments_to_cash.py` | Rewrites `card` → `cash`; reverse is a no-op |
| `orders/0017_order_tracking_token.py` | Reverse clears tokens and breaks shared tracker links |
| `menu/0007_populate_category_type.py` | Reverse resets every category to `other` |

Additional preconditions:

- `orders/0009_orderitem_unique_order_product_size.py` fails if duplicate
  `(order, product, size)` lines exist.
- `menu/0004_product_stock_non_negative.py` fails if any product stock is
  negative.

Do not run `migrate --fake` or `migrate --run-syncdb` on production.

### 6.6 Required: Stage 2 migrations

Three Stage 2 migrations must be committed in the release and present in the
deployed revision:

| Migration | Effect |
|---|---|
| `apps/accounts/migrations/0008_alter_customuser_role.py` | `role` choices metadata only (`(no-op)` SQL) |
| `apps/orders/migrations/0026_order_updated_id_index.py` | `CREATE INDEX idx_order_updated_id ON orders_order (updated_at, id)` — supports the polling feed and baseline aggregate |
| `apps/orders/migrations/0027_alter_orderingredientreservation_order_and_more.py` | reservation help_text/related_name metadata only (`(no-op)` SQL) |

These are untracked until the release is committed. A server that deploys
from a Git revision without them will not have the migrations, regardless of
its local development state: the polling index would be missing (correct
results, slower baseline/feed queries) and the reservation metadata would
stay at its previous state. Step 0 checks the files exist in the checkout;
verify they also exist in the built image before relying on them:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  ls apps/accounts/migrations/0008_* apps/orders/migrations/0026_* \
     apps/orders/migrations/0027_*
```

`(no-op)` describes the locally generated SQL only. Always review the
production plan from the new image (§5 Step 5) rather than assuming it.

---

## 7. Backups and restore

### 7.1 PostgreSQL

Create a backup directory on the host (path requires **VERIFY**):

```bash
mkdir -p backups
docker compose -f compose.production.yaml exec -T db \
  sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' \
  > "backups/kdm-db-$(date +%Y%m%d-%H%M).dump"
```

Verify the archive:

```bash
sha256sum backups/kdm-db-*.dump
docker run --rm -v "$PWD/backups:/backups:ro" postgres:16-alpine \
  pg_restore --list "/backups/<file>.dump" | head
```

A dump that cannot be listed is not a backup. Ideally perform a test restore
into a scratch database on a non-production host at least once.

### 7.2 Media

```bash
tar -czf "backups/kdm-media-$(date +%Y%m%d-%H%M).tar.gz" media
tar -tzf backups/kdm-media-*.tar.gz | head
sha256sum backups/kdm-media-*.tar.gz
```

Media contains uploaded payment proofs and personal data. Store backups with
restricted permissions, off the project directory, and preferably off-host.
Never commit them.

### 7.3 Restore

Restoring the database is destructive and requires explicit owner approval.
It is not a routine rollback step. At minimum:

1. stop web;
2. take a fresh backup of the current (possibly broken) database;
3. verify the restore candidate;
4. restore with `pg_restore` into the intended database;
5. start the matching image and verify `/health/` and application data;
6. record what was restored and why.

Do not restore a dump from a different PostgreSQL major version without
verification. The stack pins `postgres:16-alpine`.

---

## 8. Health checks

`/health/` is public and unauthenticated (`kape_de_manubag/urls.py:16`). It
performs a `SELECT 1` and checks that collected static files exist. It returns:

- HTTP 200 with `"status": "ok"` when both checks pass;
- HTTP 503 with `"status": "degraded"` when either fails.

It never returns secrets or stack traces (`kape_de_manubag/health.py:1-90`).

Checks:

```bash
docker compose -f compose.production.yaml ps
docker inspect --format '{{.State.Health.Status}}' kape-de-manubag-web
curl -fsS http://127.0.0.1:7061/health/     # VERIFY port
```

The Compose healthcheck probes the same endpoint inside the container
(`compose.production.yaml:70-79`). A `degraded` response usually means the
database is unreachable or `collectstatic` did not populate
`/app/runtime/staticfiles`. Check `docker compose ... logs web`.

The public origin check (`https://<public-host>:7060/health/`) depends on the
Caddy/TLS setup, which is **not in this repository** and requires verification.

---

## 9. Maintenance mode

There is no built-in maintenance-mode switch in the application. The supported
operational method is to stop the web container and leave the database running:

```bash
docker compose -f compose.production.yaml stop web
# perform maintenance / migration
docker compose -f compose.production.yaml up -d --no-deps web
```

During the stop, the public site is unavailable. The exact response (connection
refused, 502, or a custom page) depends on the host proxy configuration, which
is **not in this repository** and must be verified. Do not modify Caddy as part
of an application deployment without separate approval and a tested change.

To end maintenance, confirm the container is healthy and `/health/` returns
200, then run the normal smoke checks.

---

## 10. Rollback

### 10.1 Application image

Before building, tag the running image (§5 Step 1). To roll back the
application only:

```bash
docker tag kape-de-manubag:prod-prev-<timestamp> kape-de-manubag:prod
docker compose -f compose.production.yaml up -d --no-deps web
```

This is safe only if the database schema is still compatible with the older
image. After incompatible migrations, an image rollback alone is not a
rollback.

### 10.2 Schema

Individual migrations may be reversible, but the data migrations in §6.5 are
not meaningfully reversible, and a partially rolled-back schema can be worse
than the current state. Prefer fix-forward. Restoring the verified database
dump is the last resort and requires explicit approval (§7.3).

### 10.3 Media

Restore the media archive only if uploads were lost. Restoring it can
resurrect files deleted after the snapshot was taken.

---

## 11. Troubleshooting

| Symptom | Likely cause | Action |
|---|---|---|
| Web container restarts immediately | `SECRET_KEY`, `ALLOWED_HOSTS`, `MFA_ENCRYPTION_KEY`, or `DATABASE_URL` misconfigured | Check `docker compose ... logs web`; fix `.env`; never print values |
| `collectstatic` errors / container exits | `runtime/staticfiles` missing or not writable | Verify host directory permissions (**VERIFY** ownership); do not delete the directory |
| `/health/` returns 503 with `database: unavailable` | DB not running, not healthy, or credentials mismatched | Check `ps db`, db health, `POSTGRES_*` consistency |
| `/health/` returns 503 with `static: unavailable` | `collectstatic` did not run or wrote elsewhere | Check `STATIC_ROOT` and startup logs |
| 502 from the public proxy | Web container down, restarting, or wrong proxy target | Check container health and the proxy target (**VERIFY**) |
| Port bind failure on 7061 | Another process/container uses the port | Inspect `ss -ltnp` and `docker compose ps`; do not change ports without approval |
| Disk full / DB won't start | `postgres_data` or backups filled the disk | Check `df -h`; do not delete database files; escalate |
| Migration fails on a constraint | Existing data violates a new constraint (duplicates or negative stock) | Restore service, clean data through approved means, then retry |

---

## 12. Prohibited commands and practices

Do not:

- run `build.sh` on the office server (Render-only; installs on the host and
  migrates outside Docker);
- run `docker compose ... exec web python manage.py migrate` before web has been
  recreated from the new image — `exec` uses the existing container's image;
- use `docker compose up -d --build` as the deployment procedure;
- run `docker compose down -v`, `docker volume prune`, `docker system prune
  --volumes`, or delete `postgres_data`;
- run `migrate --fake`, `migrate --run-syncdb`, or hand-edit migration tables;
- run two migrations/deployments concurrently;
- restore the database without a fresh backup and explicit owner approval;
- commit `.env`, bake secrets into the image, or print secret values;
- assume production migration state matches local development;
- claim a server path, port, proxy, permission, or environment value is verified
  without checking it on the server.

---

## 13. Pre-deployment checklist

- [ ] Approved remote fetched; exact approved commit checked out (`git rev-parse HEAD` matches).
- [ ] Branch/commit recorded for the deployment log; working tree clean.
- [ ] Stage 2 migrations `accounts/0008`, `orders/0026`, `orders/0027` present in the checkout and built image.
- [ ] Working-tree state recorded (untracked/modified files are part of a local build).
- [ ] Previous image tagged for rollback.
- [ ] PostgreSQL dump created, hashed, and listed with `pg_restore`.
- [ ] Media archive created, listed, and stored securely.
- [ ] `docker compose ... config --quiet` succeeds.
- [ ] Database container healthy.
- [ ] `django_migrations` exported; pending plan reviewed.
- [ ] Pending migrations classified as compatible or incompatible.
- [ ] Compatibility path chosen: online migration (§6a) or stop-first (§6b).
- [ ] Migration warnings for irreversible/data migrations acknowledged.
- [ ] Post-deploy `/health/` returns 200 locally; smoke checks pass.
- [ ] Public HTTPS `/health/` returns 200 on the operator-confirmed public origin.
- [ ] Polling smoke: unauthenticated marked poll gives JSON 401; authenticated baseline/feed return JSON.
- [ ] `migrate --plan` empty after deploy.
- [ ] Deployment recorded.

---

## 14. Document maintenance

Update this guide when `compose.production.yaml` service definitions, the
Dockerfile, Gunicorn configuration, or the deployment procedure change. Mark
server-specific facts with **VERIFY** until an operator confirms them on the
host, and record the verification date here.
