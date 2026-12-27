# ☕ Kape De Manubag — Food Ordering & Management System

A complete restaurant/cafe management system built with Django.

## 🚀 Quick Setup

### 1. Requirements
- Python 3.10+
- pip

### 2. Install & Run

```bash
# Clone / extract the project
cd kape_de_manubag_system

# Create virtual environment
python -m venv venv

# Activate
# Windows:
venv\Scripts\activate
# Mac/Linux:
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Copy environment file
cp .env.example .env

# Run migrations
python manage.py migrate

# Seed demo menu data (categories and products; creates no accounts)
python manage.py seed_data

# Start the server
python manage.py runserver
```

### 3. Access the System

| URL | Description |
|-----|-------------|
| http://127.0.0.1:8000/ | Customer Menu |
| http://127.0.0.1:8000/accounts/login/ | Staff Login |
| http://127.0.0.1:8000/dashboard/ | Admin/Cashier Dashboard |
| http://127.0.0.1:8000/orders/pos/ | POS Terminal |
| http://127.0.0.1:8000/admin/ | Django Admin |

## 🔑 Account Provisioning

The seed script creates **no user accounts**, and the project ships no default
credentials. Create the first administrator with Django's standard command:

```bash
python manage.py createsuperuser
```

Choose a unique, strong password when prompted. Additional staff accounts
(admin, cashier, kitchen staff) can then be created from the dashboard at
`/accounts/staff/create/`, where role assignment and password validation are
enforced.

On a deployment that provisions the administrator from environment variables,
run `python manage.py create_superuser_env` with
`DJANGO_SUPERUSER_USERNAME`, `DJANGO_SUPERUSER_PASSWORD`, and the required
`DJANGO_SUPERUSER_EMAIL` set. The command validates the password and email
syntax and skips safely if the username already exists; it never resets an
existing password.

## 👥 User Roles

| Role | Access |
|------|--------|
| **Admin** | Full access: dashboard, menu, orders, inventory, reports, staff |
| **Cashier** | Orders, POS terminal, inventory view, receipts |
| **Kitchen Staff** | Kitchen board only: view orders in preparation and mark them ready. No dashboard, POS, order-management, or inventory access. |
| **Customer** | Public menu, cart, checkout |

## 📋 Features

### Customer Side
- Browse full menu by category
- Search products
- Add to cart with size selection
- Dine-in or Take-Out checkout
- Order success page with receipt

### Admin Side
- Sales dashboard with charts
- Product & category management
- Order management with status updates
- Inventory tracking & restocking
- Sales reports with Excel export
- Staff account management

### Cashier Side
- POS terminal for quick order creation
- Payment processing with change calculator
- Receipt printing
- Order status updates

### Developer note: cancellation after COD collection

Cancelling a delivery order after its COD collection has been recorded does not
reverse or refund the payment. The `CODCollection` record is permanent proof of
collection and must not be erased. Staff must reconcile the cash and any refund
separately. Cancellation must never be treated as a silent refund.

## 🏗️ Project Structure

```
kape_de_manubag_system/
├── manage.py
├── requirements.txt
├── kape_de_manubag/       # Django settings
├── apps/
│   ├── accounts/          # User management
│   ├── menu/              # Products & categories
│   ├── orders/            # Cart, orders, POS
│   ├── inventory/         # Stock management
│   ├── reports/           # Sales analytics
│   └── dashboard/         # Admin dashboard
├── templates/             # HTML templates
├── static/                # CSS, JS, images
├── media/                 # Uploaded images
└── sample_data/           # Seed data script
```

## ⚙️ Configuration (environment variables)

All settings are read from a `.env` file in the project root — copy `.env.example` to `.env` and edit.

| Variable | Development | Production |
|----------|-------------|------------|
| `DEBUG` | `True` recommended (defaults to `False`) | **Must be `False`** |
| `SECRET_KEY` | Optional (safe dev-only fallback + startup warning) | **Required** — startup fails if missing |
| `ALLOWED_HOSTS` | Optional (defaults to `localhost, 127.0.0.1, [::1]`) | **Required** — startup fails if missing or set to `*` |
| `CSRF_TRUSTED_ORIGINS` | Optional | Set to `https://yourdomain.com` (needed for CSRF on HTTPS) |
| `RESEND_API_KEY` | Optional for tests | **Required** — Resend HTTPS API key; production system checks fail without it |
| `DEFAULT_FROM_EMAIL` | Optional | **Required** — sender on a domain verified in Resend; placeholder domains are rejected |
| `RESEND_TIMEOUT_SECONDS` | `15` | Explicit Resend HTTP timeout in seconds |
| `TRUSTED_CLIENT_IP_HEADER` | Unset | Optional verified proxy header (for example `CF-Connecting-IP`); arbitrary `X-Forwarded-For`/`Forwarded` headers are ignored |

When `DEBUG=False` (production), the app refuses to start with a clear error message if `SECRET_KEY` or `ALLOWED_HOSTS` is missing, so an insecure configuration can never silently go live. Generate a secret key with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(50))"
```

## 🌐 Deployment

Deployment differs by target. Use the section that matches where you are
deploying; do not mix commands from different targets.

### Local development
- Bare-metal setup: the Quick Setup section above, or `setup.sh` / `setup.bat`.
- Docker: `compose.yaml` (`docker compose up --build` → http://localhost:8000).
- The Docker image's default command is Django `runserver`; see `Dockerfile`.

### Office Ubuntu Docker (production)
The authoritative procedure is
**[docs/deployment/office-ubuntu.md](docs/deployment/office-ubuntu.md)**.
The stack is defined by `compose.production.yaml` (web + PostgreSQL, Gunicorn,
loopback port 7061). Do not use `build.sh` or the Render instructions on this
server.

### Render
Use `render.yaml`. It builds with `./build.sh`, which runs `collectstatic` and
`migrate` at build time, and starts Gunicorn with
`gunicorn --config gunicorn.conf.py kape_de_manubag.wsgi:application --workers
2 --threads 2 --timeout 60`. Render therefore **does** load `gunicorn.conf.py`:
the file supplies the `gthread` worker class, the `0.0.0.0:$PORT` bind (Render
injects `PORT`), and the hardened access-log format that omits request paths,
query strings, and tracking tokens. The explicit `--workers` / `--threads` /
`--timeout` flags take precedence over the file's defaults, so the Render
service keeps 2 workers, 2 threads, and a 60 s timeout. Keep the `--config`
flag in place: without it the hardened access-log format would not apply.

Mandatory email OTP authentication is enabled for every role (customers,
cashiers, admins, owners, superusers, kitchen staff), customer registration,
and `/admin/login/`. Password login creates a six-digit email OTP challenge and
no authenticated session is established until the code is verified. Set
`RESEND_API_KEY` and `DEFAULT_FROM_EMAIL` in the Render Dashboard for the
shared Resend HTTPS transport; `DEFAULT_FROM_EMAIL` must use a sender domain
verified in Resend (never rely on format alone). Missing or invalid settings
fail production checks (`accounts.E003`–`accounts.E005`). `RESEND_TIMEOUT_SECONDS`
defaults to 15. Email OTPs are never delivered over SMTP or logged to console.

Existing authenticated sessions from before this release have no email OTP
proof and are rejected by `EmailOTPProofMiddleware`; users sign in again with
email OTP. Session rows are not bulk-deleted and `SECRET_KEY` is not rotated.
Existing TOTP devices, encrypted secrets, recovery codes, and migrations remain
intact for management screens, but TOTP is no longer required for login and
`MFA_REQUIRE_ADMIN_ENROLLMENT` does not block an email-OTP session. To roll back
to the previous image after this additive migration, tag the image before
deploying (§ Rollback); old rows and TOTP data remain available, but accounts
created without an email address will still need a valid email before OTP login.
Retained OTP challenge rows can be cleaned after 30 days with
`python manage.py cleanup_email_otp`.

Set `MFA_ENCRYPTION_KEY` in the Render Dashboard (service → Environment) as a
persistent secret, and never commit its value. It must be a valid Fernet key,
not an ordinary random string; generate one with
`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
`render.yaml` declares the variable with `sync: false` so Render takes the
value from the Dashboard. If it is missing or malformed, the deploy fails at
startup (`accounts.E001` / `accounts.E002`) — do not work around this by
enabling `MFA_ALLOW_SECRET_KEY_FALLBACK`.

Media uploads on Render require Cloudinary: the platform filesystem is
ephemeral. `render.yaml` declares `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`,
and `CLOUDINARY_API_SECRET` with `sync: false` (no values are stored in the
repository). Supply all three through the Render Dashboard (service →
Environment) before the first deploy; a partial configuration, or a missing
configuration while `RENDER` is set, fails startup with
`ImproperlyConfigured` instead of silently losing uploaded files.

These Render settings are validated locally (YAML parse and
`gunicorn --check-config`); an actual Render deploy and the platform's own
request logging still have to be verified in the Render Dashboard.

Customer-registration IP throttling is disabled by default because Render's
`REMOTE_ADDR` is the shared proxy address. To use an IP bucket, set
`TRUSTED_CLIENT_IP_HEADER=CF-Connecting-IP` only after verifying that the
header is overwritten by the proxy for your deployment. `X-Forwarded-For`,
`Forwarded` and other arbitrary header names are rejected. For a direct
non-Render deployment, `REGISTRATION_IP_FALLBACK=remote_addr` explicitly
opts into using the direct peer address; it is rejected on Render.

Expired registration-throttle rows can be removed manually (or from a future
scheduled job) with:

```bash
python manage.py cleanup_registration_attempts
```

The command deletes rows older than the active throttle window in bounded
batches. Active counters are kept.

### PythonAnywhere
Historical only; it is **not** the office deployment procedure. See
[DEPLOY_PYTHONANYWHERE.md](DEPLOY_PYTHONANYWHERE.md).

### Railway
No Railway configuration is maintained in this repository. The previous
Railway mention was unsupported; use Render or the office Docker procedure.

### Environment variables
See [.env.example](.env.example) for the full variable reference. Production
requires `DEBUG=False`, `SECRET_KEY`, `ALLOWED_HOSTS`,
`CSRF_TRUSTED_ORIGINS`, `MFA_ENCRYPTION_KEY`, `RESEND_API_KEY`,
`DEFAULT_FROM_EMAIL`, and the PostgreSQL `POSTGRES_DB` / `POSTGRES_USER` /
`POSTGRES_PASSWORD` values described in the office guide. `RESEND_TIMEOUT_SECONDS`
defaults to 15. `DJANGO_SUPERUSER_EMAIL` is required when bootstrap creates a
new superuser.

## 📱 Menu from Menu Images

Products are seeded from the actual menu photos:
- **Coffee**: Salted Caramel, Mocha, White Mocha, Spanish Latte (₱69–89)
- **Milk Tea**: Dark Chocolate, Cookies & Cream, Wintermelon, Okinawa (₱59–99)
- **Non-Coffee**: Matcha Latte, Strawberry Milk, Fruit Sodas (₱29–99)
- **Combo Meals**: 7 combos (₱60–99) with free ice tea for dine-in
- **Pastil Meals**: Chicken, Pork, Tuna Pastil (₱35–105)
- **Burgers**: Pork & Chicken burgers (₱30–60)
- **Appetizers**: Siomai, Squid Roll, Tempura, Fries (₱25–30)
