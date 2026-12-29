# Office Ubuntu Docker Deployment Guide

**Status:** authoritative deployment procedure for the existing office Ubuntu
Docker server.

**Repository configuration reviewed:** 2026-12-07 against release commit
`71340ac` (`Implement Stage 2 polling and production hardening`). The service
definitions in `compose.production.yaml` are the source of truth for the stack
described here.

**Scope:** this guide covers the office Ubuntu server only. It does not cover
local development, Render, Railway, or PythonAnywhere.

- Local development: `README.md` (Quick Setup) and `compose.yaml`
- Render: `render.yaml` and `build.sh`
- PythonAnywhere: `DEPLOY_PYTHONANYWHERE.md` (historical/legacy, not applicable)
- Environment variable reference: `.env.example`

`<PUBLIC_ORIGIN>` in this guide is a placeholder for the operator-confirmed
public origin (scheme, host and port, such as `https://<host>:<port>`). It is
never assumed: confirm it on the server, record it in the deployment log, and
use the confirmed value in every smoke test.

---

## 1. Verified repository configuration vs. unverified server details

Nothing in this section is a claim about the live server. Items marked
**VERIFY** must be confirmed on the server before they are relied on.

### Verified from the repository

| Fact | Source |
|---|---|
| Compose project name is `kape-de-manubag` | `compose.production.yaml` (`name:`) |
| Web image is built from the repository `Dockerfile`, tagged `kape-de-manubag:prod` | `compose.production.yaml` (`services.web.build`, `services.web.image`) |
| Web container is named `kape-de-manubag-web` | `compose.production.yaml` (`services.web.container_name`) |
| Database container is named `kape-de-manubag-db`, image `postgres:16-alpine` | `compose.production.yaml` (`services.db`) |
| App is published on the host loopback address only: `127.0.0.1:7061` → container port `8000` | `compose.production.yaml` (`services.web.ports`) |
| Web waits for a healthy database before starting | `compose.production.yaml` (`services.web.depends_on.db`) |
| Startup command runs `collectstatic --noinput`, then `exec gunicorn --config gunicorn.conf.py kape_de_manubag.wsgi:application` | `compose.production.yaml` (`services.web.command`) |
| Startup does **not** run migrations | `compose.production.yaml` header comment and `services.web.command` |
| Gunicorn uses `gthread`, 4 threads, `WEB_CONCURRENCY` workers (compose sets `1`), timeout 120s, and binds `0.0.0.0:${PORT}` (compose sets `PORT=8000`) | `gunicorn.conf.py`; `compose.production.yaml` (`services.web.environment`) |
| Persistent binds: `./media` → `/app/media`, `./runtime/staticfiles` → `/app/runtime/staticfiles` | `compose.production.yaml` (`services.web.volumes`) |
| PostgreSQL data bind: `./postgres_data` → `/var/lib/postgresql/data` | `compose.production.yaml` (`services.db.volumes`) |
| Database publishes no host ports | `compose.production.yaml` (`services.db` has no `ports:`) |
| Dedicated bridge network `kape-de-manubag-prod` | `compose.production.yaml` (`networks.appnet`) |
| Healthcheck calls `http://127.0.0.1:8000/health/` with a 45s start period | `compose.production.yaml` (`services.web.healthcheck`) |
| `/health/` is public, checks the database and a non-empty `STATIC_ROOT`, and returns 503 when degraded | `kape_de_manubag/urls.py`; `kape_de_manubag/health.py` |
| `/health/` does **not** prove that the WhiteNoise manifest is complete; only a page render does | `kape_de_manubag/health.py`; `settings.py` `STORAGES` |
| Production settings require `SECRET_KEY`, `ALLOWED_HOSTS`, and a deliberate database choice when `DEBUG=False` | `kape_de_manubag/settings.py` (Security and Database sections) |
| Production rejects any `Host` header not listed in `ALLOWED_HOSTS`, including `127.0.0.1` | `kape_de_manubag/settings.py`; Django host validation |
| Production system check `accounts.E001` requires a valid `MFA_ENCRYPTION_KEY` | `apps/accounts/checks.py` |
| Compose refuses to start web when `MFA_ENCRYPTION_KEY`, `RESEND_API_KEY`, `DEFAULT_FROM_EMAIL`, or the database variables are missing | `compose.production.yaml` (`services.web.environment`, `services.db.environment`) |
| Cloudinary media requires all three variables or none; partial configuration fails production settings | `kape_de_manubag/settings.py` (media storage section) |
| `RENDER=true` without Cloudinary fails production settings; the office server must leave it unset/false | `kape_de_manubag/settings.py` |
| Stage 2 migrations `accounts/0008_alter_customuser_role.py`, `orders/0026_order_updated_id_index.py`, and `orders/0027_alter_orderingredientreservation_order_and_more.py` are committed in release commit `71340ac` and must be present in the deployed revision (§6.6) | release commit `71340ac` |

### Unverified server details — **VERIFY before use**

| Detail | Where it appears | What to verify |
|---|---|---|
| Project directory; the deployment context records `/home/publicusr/shanne/Kape-De-Manubag` | deployment context, not in repo | Confirm the actual clone path, ownership, and available disk space; do not assume the recorded path |
| Caddy proxy and TLS | `compose.production.yaml` header comment (not in repo) | Caddyfile location, proxy target `127.0.0.1:7061`, TLS certificate, firewall |
| Public origin; the deployment context currently records `https://103.68.157.45:7060/` | deployment context, not in repo | Confirm the actual origin, DNS/host, certificate, proxy hop, `ALLOWED_HOSTS`, and `CSRF_TRUSTED_ORIGINS`; do not treat the recorded value as verified |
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
- **Container environment.** `env_file: .env` (`compose.production.yaml`,
`services.web.env_file`) injects the file's variables into the web container,
where Django reads them. `env_file` does not by itself supply values for
Compose `${...}` interpolation.

The explicit `environment:` values (`compose.production.yaml`,
`services.web.environment`) are applied on top of `env_file` and win over the
same names.

Use `.env.example` as the variable reference. It contains commented
placeholders only, never real credentials. Never commit `.env` and never print
its values in logs or tickets.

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
| `ALLOWED_HOSTS` | Startup fails if missing or set to `*`. It must list the real public hostname/IP **and** `127.0.0.1` (see below). |
| `CSRF_TRUSTED_ORIGINS` | Required for HTTPS staff logins/forms through the public origin. Each entry must match the confirmed `<PUBLIC_ORIGIN>` exactly, including scheme and any non-standard port. |
| `MFA_ENCRYPTION_KEY` | Missing values fail Compose interpolation before any web container starts. Malformed values fail production system checks (`accounts.E002`), which blocks `manage.py check`, `migrate`, and therefore the preflight/migration commands. Gunicorn itself does not run system checks. Existing TOTP secrets stay readable, though TOTP is no longer required for login. |
| `RESEND_API_KEY` | Mandatory shared Resend HTTPS transport for email OTP, password reset, email change, and notifications. Missing values fail production checks (`accounts.E003`) and Compose refuses to start. |
| `DEFAULT_FROM_EMAIL` | Required sender address on a domain verified in Resend. Missing/invalid/placeholder senders fail production checks (`accounts.E004`/`E005`) and Compose refuses to start. Do not assume domain verification from syntax alone. |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Used by Compose to build `DATABASE_URL`; `docker compose up` fails if any is missing. They must match the existing database. |

`RESEND_TIMEOUT_SECONDS` is optional and defaults to `15`. Optional IP buckets
for email OTP use `TRUSTED_CLIENT_IP_HEADER` only after verifying that the
proxy overwrites that header; arbitrary `X-Forwarded-For`/`Forwarded` headers
are not trusted and account-level limits still apply without a trusted IP.
Other optional variables: `GUNICORN_TIMEOUT`, Cloudinary, Gemini, and SMS
variables documented in `.env.example`.

**Mandatory email OTP cutover:** every role signs in with a six-digit email
OTP sent through Resend before an authenticated session is created. Existing
sessions without an email OTP proof are rejected on the next request and must
sign in again; do not bulk-delete session rows and do not rotate `SECRET_KEY`.
TOTP devices, encrypted secrets, recovery codes, and migration history are
retained for management screens, but TOTP is no longer required for login and
`MFA_REQUIRE_ADMIN_ENROLLMENT` does not block an email-OTP authenticated
session.

**`ALLOWED_HOSTS` must include `127.0.0.1`.** The Compose healthcheck calls
`http://127.0.0.1:8000/health/`, and the guide's local checks call
`http://127.0.0.1:7061/health/`. Both send a `Host: 127.0.0.1` header. Django
rejects hosts that are not listed with HTTP 400 (`DisallowedHost`), so a value
that contains only the public hostname/IP marks the container unhealthy even
when the application itself is fine. Never use `*` to work around this.

After the image is built, verify the list without printing secret values:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python -c "from django.conf import settings; print('127.0.0.1 in ALLOWED_HOSTS:', '127.0.0.1' in settings.ALLOWED_HOSTS)"
```

Expected: `127.0.0.1 in ALLOWED_HOSTS: True`.

**Cloudinary media storage is all-or-none.** Set all three of
`CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, and `CLOUDINARY_API_SECRET`, or
set none of them. With `DEBUG=False`, a partial configuration raises
`ImproperlyConfigured` during settings import, so the container cannot start.
The office Docker deployment can run with none configured (local media on the
persistent `./media` bind mount); Cloudinary is not required there.

**`RENDER` must be unset or false on the office server.** `RENDER=true` is a
Render-only marker and makes production settings require Cloudinary. On the
office server, `RENDER=true` without all three Cloudinary variables raises
`ImproperlyConfigured` and prevents startup.

Verify both without printing values:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python -c "import os; print('RENDER set:', bool(os.environ.get('RENDER'))); print('cloudinary vars set:', sum(bool(os.environ.get(k)) for k in ('CLOUDINARY_CLOUD_NAME','CLOUDINARY_API_KEY','CLOUDINARY_API_SECRET')))"
```

Expected on the office server: `RENDER set: False`, and `cloudinary vars set:`
either `0` (local media) or `3` (fully configured). A value of `1` or `2` is a
stop-and-fix condition.

`MFA_ENCRYPTION_KEY` must be a valid Fernet key (32 url-safe base64-encoded
bytes), not an arbitrary random string; generate one with
`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.

**Database password encoding.** `POSTGRES_PASSWORD` is used twice: as the
actual PostgreSQL password for the `db` service, and verbatim inside
`DATABASE_URL`. Compose interpolates it into the URL without encoding, so the
password must consist of URL-safe characters (letters, digits, `- _ . ~`).
This configuration therefore does **not** support percent-encoding only one of
the two uses: percent-encoding the URL copy would change the actual database
password, because the same value is also passed to PostgreSQL verbatim.
Supporting arbitrary passwords would require two variables — a raw
`POSTGRES_PASSWORD` for the database and a separate URL-encoded value for
`DATABASE_URL` — which is recorded here as a future improvement, not part of
the current setup (`compose.production.yaml`, `services.web.environment`).
The commented placeholders in `.env.example` follow this rule.

**Database selection:** do not set `ALLOW_SQLITE_IN_PRODUCTION` on the office
server. Production must use the PostgreSQL service; setting a SQLite opt-in
alongside `DATABASE_URL` makes settings refuse to start
(`kape_de_manubag/settings.py`, Database section).

---

## 4. First-time setup (new server or rebuilt host)

All steps require a verified project path. Replace `<PROJECT_DIR>` only after
confirming it.

1. **VERIFY host prerequisites**
   ```bash
   docker --version
   docker compose version
   cd <PROJECT_DIR>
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
   migrations must be committed and present in it. They are committed in
   release commit `71340ac`; a checkout without them cannot apply those
   migrations (see §5 Step 0 and §6.6).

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
   `config --quiet` validates interpolation without printing secrets. It fails
   when a required variable such as `MFA_ENCRYPTION_KEY`, `RESEND_API_KEY`, or
   `DEFAULT_FROM_EMAIL` is missing. It does not prove the values are correct;
   the one-off `manage.py check` in step 5 validates the MFA key format.

5. **Build the image without starting anything**
   ```bash
   docker compose -f compose.production.yaml build web
   ```
   Then run the configuration preflight in a one-off container (it reads
   settings, performs system checks, and writes nothing):
   ```bash
   docker compose -f compose.production.yaml run --rm --no-deps -T web \
     python manage.py check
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
   credentials in this document. `DJANGO_SUPERUSER_EMAIL` is required for a new
   superuser and must be a valid email address; an existing username is skipped
   idempotently without silently repairing the account.

9. **Start web and verify health**
   ```bash
   docker compose -f compose.production.yaml up -d --no-deps web
   docker compose -f compose.production.yaml ps
   curl -fsS http://127.0.0.1:7061/health/     # VERIFY port on this host
   docker compose -f compose.production.yaml run --rm --no-deps -T web \
     ls -l /app/runtime/staticfiles/staticfiles.json
   ```
   The local `curl` uses `Host: 127.0.0.1`, so it requires `127.0.0.1` in
   `ALLOWED_HOSTS` (§3). The `staticfiles.json` check confirms collectstatic
   produced the WhiteNoise manifest; `/health/` only checks that the static
   directory is non-empty. Then verify the confirmed `<PUBLIC_ORIGIN>` and a
   staff login through the proxy (**VERIFY** proxy/TLS details).

---

## 5. Routine deployment

Run from the verified project directory. Do not run `build.sh` on this server;
that script is Render-specific and would install packages and migrate on the
host outside Docker.

### Step 0 — Preflight: fetch and check out the approved commit

Deploy an exact commit, not a moving branch tip. Every value in angle
brackets is **VERIFY** on the server. The current approved release is
`71340ac97d32971da59036c7647b16bfb57036b9` (`71340ac`, `Implement Stage 2
polling and production hardening`); confirm it with the release owner before
use.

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
state; the commands above should show a clean checkout of the approved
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

### Step 2 — Back up PostgreSQL and media, verify them, and copy them off-host

Check free space first, then follow §7:

```bash
df -h .
```

Create and verify both backups (`pg_restore --list` for the database dump; a
listing test for the media archive), record their SHA-256 hashes, copy them to
the approved off-host location, and record who owns them and how long they are
retained. **Do not proceed to Step 5 until the off-host copies are confirmed.**
Never skip this step because "the migration is small".

### Step 3 — Build the new image (no runtime change)

```bash
docker compose -f compose.production.yaml build web
```

Do **not** use `up -d --build` here: it recreates web before migrations are
reviewed or applied.

Then run the configuration preflight in a one-off container:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py check
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python -c "from django.conf import settings; print('127.0.0.1 in ALLOWED_HOSTS:', '127.0.0.1' in settings.ALLOWED_HOSTS)"
```

The check must pass, and the second command must print `True` (§3). It catches
missing `SECRET_KEY`/`ALLOWED_HOSTS`, MFA key errors, database ambiguity,
Cloudinary partial configuration, and the `RENDER` guard before any runtime
change.

### Step 4 — Verify the database service

```bash
docker compose -f compose.production.yaml up -d db
docker compose -f compose.production.yaml ps db
docker inspect --format '{{.State.Health.Status}}' kape-de-manubag-db
```

### Step 5 — Review migration history, index state, and the pending plan

Current database history (authoritative, independent of the image):

```bash
docker compose -f compose.production.yaml exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
  -c "SELECT app, name FROM django_migrations ORDER BY id;"'
```

Read-only check for the rows relevant to this release:

```bash
docker compose -f compose.production.yaml exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT app, name FROM django_migrations WHERE app IN ('\''accounts'\'','\''inventory'\'','\''orders'\'') AND (name LIKE '\''0008%'\'' OR name LIKE '\''0009%'\'' OR name LIKE '\''0025%'\'' OR name LIKE '\''0026%'\'' OR name LIKE '\''0027%'\'') ORDER BY app, name;"'
```

Read-only index and table-size checks:

```bash
docker compose -f compose.production.yaml exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT indexname FROM pg_indexes WHERE tablename = '\''orders_order'\'' AND indexname = '\''idx_order_updated_id'\'';"'

docker compose -f compose.production.yaml exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT pg_size_pretty(pg_total_relation_size('\''orders_order'\''));"'
```

Record the results in the deployment log.

Pending plan and graph from the **new** image:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py showmigrations --plan
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py migrate --plan
```

**Stop and reconcile if:**

- a row in `django_migrations` has no matching migration in the new image;
- `idx_order_updated_id` exists but `orders/0026` has no matching
  `django_migrations` row — do not let Django attempt to create the index
  again; reconcile the history with the owner first;
- the plan is unexpectedly large (this can indicate a stale deployment);
- any pending migration is in the incompatible list in §6 and the old web
  container is still serving.

**Index build cost.** `orders/0026` uses a normal (non-concurrent)
`CREATE INDEX`. PostgreSQL blocks `INSERT`, `UPDATE`, and `DELETE` on
`orders_order` for the duration of the build, so checkouts cannot write while
it runs. On a small office table this is brief; on a large table it can be a
visible outage. The table-size query above is the estimate to record. If the
table is large or its size is not yet known, use the stop-first path (6b) so no
old-schema writers are active during the build.

### Step 6 — Apply migrations

Choose one path:

**6a. Compatible pending set only** (new tables, nullable columns, indexes,
metadata changes — see §6). The old container may stay online:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py migrate --noinput
```

Use a low-traffic window and consider a session lock timeout so an `ALTER
TABLE` cannot wait indefinitely behind a long transaction. Because `0026`
builds a non-concurrent index, prefer 6b whenever `orders_order` is large or
its size has not been measured.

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

Check `/health/` returns HTTP 200 with `"status": "ok"`. The local request
sends `Host: 127.0.0.1`, so it also fails with HTTP 400 if `127.0.0.1` is
missing from `ALLOWED_HOSTS` (§3).

Confirm the WhiteNoise manifest exists (this is stronger than `/health/`, which
only checks that `STATIC_ROOT` is non-empty):

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  ls -l /app/runtime/staticfiles/staticfiles.json
```

If the file is missing or stale, a page that renders `{% static %}` can fail
with a missing-manifest-entry error even while `/health/` reports 200.

**Public HTTPS smoke test.** Use the confirmed `<PUBLIC_ORIGIN>` from §1. Host,
port and TLS are **VERIFY** items: confirm them with the operator before
treating a result as meaningful. Do not guess the URL or copy an unverified
value from this document into the deployment log.

```bash
curl -fsS <PUBLIC_ORIGIN>/health/                # VERIFY host/port/TLS
curl -sS -o /dev/null -w '%{http_code}\n' <PUBLIC_ORIGIN>/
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
tracker page, and static assets in a browser (these page renders are what
prove the static manifest is complete). Confirm `migrate --plan` is empty and
the polling index exists afterwards:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py migrate --plan

docker compose -f compose.production.yaml exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT indexname FROM pg_indexes WHERE tablename = '\''orders_order'\'' AND indexname = '\''idx_order_updated_id'\'';"'
```

### Step 9 — Record the deployment

Record revision, image ID, the confirmed `<PUBLIC_ORIGIN>`, backup
filenames/hashes and their off-host location, migrations applied,
`orders_order` size, migration/index check results, start and end time,
operator, and health/smoke results. Retain the previous image tag until the
next successful deployment.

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

Three Stage 2 migrations are committed in release commit `71340ac`
(`Implement Stage 2 polling and production hardening`) and must be present in
the deployed revision:

| Migration | Effect |
|---|---|
| `apps/accounts/migrations/0008_alter_customuser_role.py` | `role` choices metadata only (`(no-op)` SQL) |
| `apps/orders/migrations/0026_order_updated_id_index.py` | `CREATE INDEX idx_order_updated_id ON orders_order (updated_at, id)` — supports the polling feed and baseline aggregate |
| `apps/orders/migrations/0027_alter_orderingredientreservation_order_and_more.py` | reservation help_text/related_name metadata only (`(no-op)` SQL) |

These migrations are committed in `71340ac`; they are not untracked local
files. A server that deploys an earlier Git revision will not have them,
regardless of its local development state: the polling index would be missing
(correct results, slower baseline/feed queries) and the reservation metadata
would stay at its previous state. Step 0 checks the files exist in the
checkout; verify they also exist in the built image before relying on them:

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

Check free space before writing anything (a truncated dump is not a backup):

```bash
df -h .
```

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

A dump that cannot be listed is not a backup. Record the filename and SHA-256
hash, then copy the verified dump to the approved off-host location. Confirm
the copy is readable there before proceeding. The backup owner and retention
period must be recorded; a backup that exists only on the same disk as
`postgres_data` does not protect against disk failure or a botched migration.
Ideally perform a test restore into a scratch database on a non-production
host at least once.

### 7.2 Media

```bash
tar -czf "backups/kdm-media-$(date +%Y%m%d-%H%M).tar.gz" media
tar -tzf backups/kdm-media-*.tar.gz | head
sha256sum backups/kdm-media-*.tar.gz
```

The archive must list successfully and its SHA-256 hash must be recorded. Copy
it to the approved off-host location and confirm the copy is readable before
migration. Media contains uploaded payment proofs and personal data. Store
backups with restricted permissions, off the project directory, and preferably
on encrypted off-host storage. Record the owner and retention period. Never
commit them.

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
verification. The stack pins `postgres:16-alpine`. Restore commands are
owner-approved runbook steps; do not improvise them during an incident, and
never restore without a fresh backup of the current database.

---

## 8. Health checks

`/health/` is public and unauthenticated (`kape_de_manubag/urls.py`). It
performs a `SELECT 1` and checks that collected static files exist. It returns:

- HTTP 200 with `"status": "ok"` when both checks pass;
- HTTP 503 with `"status": "degraded"` when either fails.

It never returns secrets or stack traces (`kape_de_manubag/health.py`).

**Limitation:** the static check only proves that `STATIC_ROOT` is non-empty.
It does not prove that `staticfiles.json` exists or that every `{% static %}`
reference is present in the WhiteNoise manifest. A page render is the real
manifest check (see below and §5 Step 8).

Checks:

```bash
docker compose -f compose.production.yaml ps
docker inspect --format '{{.State.Health.Status}}' kape-de-manubag-web
curl -fsS http://127.0.0.1:7061/health/     # VERIFY port
```

The Compose healthcheck probes the same endpoint inside the container
(`compose.production.yaml`, `services.web.healthcheck`). A `degraded` response
usually means the database is unreachable or `collectstatic` did not populate
`/app/runtime/staticfiles`. Check `docker compose ... logs web`.

Confirm the manifest that `/health/` does not validate:

```bash
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  ls -l /app/runtime/staticfiles/staticfiles.json
```

The public origin check (`<PUBLIC_ORIGIN>/health/`) depends on the Caddy/TLS
setup, which is **not in this repository** and requires verification. Confirm
the origin rather than assuming any value recorded in this guide.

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
image. The three Stage 2 migrations in isolation (`accounts/0008`,
`orders/0026`, `orders/0027`) are compatible with an older image: they add an
index and change model metadata only, and the older code ignores the extra
index. That does **not** generalize to the dependency cascade. If applying
`orders/0025` or an older incompatible migration also ran in the same
deployment, an image rollback alone is not a rollback. Review the full plan
and the migrations actually applied before relying on this path.

### 10.2 Schema

Individual migrations may be reversible, but the data migrations in §6.5 are
not meaningfully reversible, and a partially rolled-back schema can be worse
than the current state. Prefer fix-forward. Restoring the verified database
dump is the last resort and requires explicit approval (§7.3).

The three Stage 2 migrations can be reversed at the schema level, but only as
an explicitly approved rollback procedure — never as a routine deployment
step. Confirm they were applied, confirm no newer dependent migration is
recorded, and take and verify a fresh backup first:

```bash
# APPROVED ROLLBACK ONLY — not a routine deployment command.
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py migrate orders 0025 --noinput
docker compose -f compose.production.yaml run --rm --no-deps -T web \
  python manage.py migrate accounts 0007 --noinput
```

`migrate orders 0025` reverses `0027` and `0026` (dropping the polling index)
and leaves the nullable `inventory/0009` change in place, which is safe.
Do not run these commands to "clean up" after a successful deployment, and do
not use them when the problem is a data migration from §6.5.

### 10.3 Media

Restore the media archive only if uploads were lost. Restoring it can
resurrect files deleted after the snapshot was taken.

### 10.4 Email OTP migration cutover and rollback

Migration `accounts/0013_email_otp` is additive: it adds `auth_version`, the
retained `EmailOTPChallenge` and `EmailOTPThrottle` tables, and indexes. Existing
TOTP tables, secrets, recovery codes, and migrations are not changed. Keep the
previous image tagged before deploying (§10.1). After the new image starts,
old sessions without an email OTP proof are forced to sign in again through
email OTP; session rows are not deleted in bulk and `SECRET_KEY` stays
unchanged. Verify Resend delivery and login for a customer, staff member, and
Django Admin before announcing cutover.

If an application rollback is required, restore the previous image as in
§10.1. The additive `auth_version` column and OTP tables are ignored by the
older image, and TOTP data remains available for it. Do not reverse `0013` or
restore the database unless an explicitly approved rollback requires it. Keep
TOTP records and screens retained; do not delete them as part of this change.
OTP challenge rows older than the 30-day retention period can be removed with
`python manage.py cleanup_email_otp` after verifying the cutoff.

---

## 11. Troubleshooting

| Symptom | Likely cause | Action |
|---|---|---|
| `docker compose ...` fails during interpolation with `MFA_ENCRYPTION_KEY is required` or another required variable | Required variable missing from `.env` or the invoking shell | Set the missing variable in `.env`; rerun `docker compose ... config --quiet`; never print values |
| Web container restarts immediately | `SECRET_KEY`, `ALLOWED_HOSTS`, Cloudinary partial configuration, `RENDER=true`, or `DATABASE_URL` misconfigured | Check `docker compose ... logs web`; fix `.env`; never print values |
| `manage.py check` or `migrate` fails with `accounts.E001`/`E002` | `MFA_ENCRYPTION_KEY` missing (direct image run) or not a valid Fernet key | Set a valid key in `.env`; Compose rejects a missing key before startup; do not use the SECRET_KEY fallback in production |
| `manage.py check` or `migrate` fails with `accounts.E003`/`E004`/`E005` | Resend API key missing, `DEFAULT_FROM_EMAIL` invalid, or placeholder sender domain in production | Set a real Resend key and a sender on a domain verified in Resend; never use example.com or console delivery |
| `curl http://127.0.0.1:7061/health/` returns 400; container unhealthy | `127.0.0.1` missing from `ALLOWED_HOSTS` (the healthcheck sends that Host) | Add `127.0.0.1` to `ALLOWED_HOSTS`; never use `*` |
| `/health/` returns 200 but a page fails with a missing staticfiles manifest entry | `staticfiles.json` is missing or incomplete even though `STATIC_ROOT` is non-empty | Check the manifest check in §8, `collectstatic` logs, and rerun the page smoke tests |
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
  without checking it on the server;
- set `RENDER=true` on the office server (it is a Render-only marker and
  requires Cloudinary);
- set only some of the three Cloudinary variables;
- guess the public origin or `CSRF_TRUSTED_ORIGINS`, or record an unverified
  URL as fact;
- run the reverse-migration commands in §10.2 as routine deployment steps.

---

## 13. Pre-deployment checklist

- [ ] Approved remote fetched; exact approved commit checked out (`git rev-parse HEAD` matches).
- [ ] Branch/commit recorded for the deployment log; working tree clean.
- [ ] Stage 2 migrations `accounts/0008`, `orders/0026`, `orders/0027` present in the checkout and built image (committed in `71340ac`).
- [ ] Working-tree state recorded (untracked/modified files are part of a local build).
- [ ] `manage.py check` passes in a one-off container from the new image.
- [ ] `127.0.0.1 in ALLOWED_HOSTS` prints `True`; the public host is also listed.
- [ ] Cloudinary is all three variables or none; `RENDER` is unset/false.
- [ ] Previous image tagged for rollback.
- [ ] `df -h .` checked before backups; sufficient free space confirmed.
- [ ] PostgreSQL dump created, hashed, and listed with `pg_restore`.
- [ ] Media archive created, listed, and verified.
- [ ] Verified database and media backups copied off-host; owner and retention recorded.
- [ ] `docker compose ... config --quiet` succeeds (including the required `MFA_ENCRYPTION_KEY`).
- [ ] Database container healthy.
- [ ] `django_migrations` exported; relevant Stage 2 rows checked; pending plan reviewed.
- [ ] Index state reconciled: no `idx_order_updated_id` without a matching `orders/0026` history row; if `0026` is pending, the index is absent.
- [ ] `orders_order` size recorded; online vs stop-first path chosen accordingly.
- [ ] Pending migrations classified as compatible or incompatible.
- [ ] Compatibility path chosen: online migration (§6a) or stop-first (§6b).
- [ ] Migration warnings for irreversible/data migrations acknowledged.
- [ ] Post-deploy `/health/` returns 200 locally; smoke checks pass.
- [ ] `staticfiles.json` exists and staff pages/POS render without static errors.
- [ ] Public HTTPS `/health/` returns 200 on the confirmed `<PUBLIC_ORIGIN>`.
- [ ] `CSRF_TRUSTED_ORIGINS` matches the confirmed origin exactly, including scheme and port.
- [ ] Polling smoke: unauthenticated marked poll gives JSON 401; authenticated baseline/feed return JSON.
- [ ] `migrate --plan` empty after deploy.
- [ ] `idx_order_updated_id` exists after deploy.
- [ ] Deployment recorded, including the confirmed public origin and off-host backup location.

---

## 14. Document maintenance

Update this guide when `compose.production.yaml` service definitions, the
Dockerfile, Gunicorn configuration, or the deployment procedure change. Mark
server-specific facts with **VERIFY** until an operator confirms them on the
host, and record the verification date here.

Repository review: 2026-12-07 against release commit `71340ac`. Server-specific
facts were not verified during that review.
