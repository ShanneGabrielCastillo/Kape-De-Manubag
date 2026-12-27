#!/usr/bin/env bash
# Render build script — runs on every deploy.
set -o errexit

pip install --upgrade pip
pip install -r requirements.txt

# Fail the build early when production configuration checks fail (for example
# missing or placeholder Resend settings accounts.E003/E004/E005).
python manage.py check

python manage.py collectstatic --noinput
python manage.py migrate

# Create superuser from env vars if it doesn't exist yet (idempotent).
python manage.py create_superuser_env

# NOTE: The Render start command is defined in render.yaml. It loads
# gunicorn.conf.py via `--config` (worker class, PORT binding, and the hardened
# access-log format that omits request paths/query strings) and passes
# explicit --workers/--threads/--timeout flags, which take precedence over the
# values in that file. Edits to the access-log format or bind logic in
# gunicorn.conf.py therefore DO affect Render.
# This script is for Render only; do not run it on the office Ubuntu Docker
# server (see docs/deployment/office-ubuntu.md).

# Load initial data from PythonAnywhere export (one-time seed).
# This file is removed from the repo after the first successful load.
if [ -f data_export.json ]; then
  echo "==> Loading data from data_export.json..."
  python manage.py loaddata data_export.json
  echo "==> Data loaded successfully."
fi

# Load data from data.json if present (one-time seed from PythonAnywhere).
if [ -f data.json ]; then
  echo "==> Loading data from data.json..."
  python manage.py loaddata data.json
  echo "==> data.json loaded successfully."
fi
