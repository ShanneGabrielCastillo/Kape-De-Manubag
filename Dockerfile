# Dockerfile — Kape De Manubag Food Ordering & Management System
#
# One image is used by both Compose stacks. The default CMD below is intended
# for LOCAL DEVELOPMENT (Django runserver on port 8000) and is overridden by:
#   * compose.yaml             — runserver over the bind-mounted source tree
#   * compose.production.yaml  — collectstatic + Gunicorn
#
# Runtime data (db.sqlite3, media/, logs/, staticfiles/) and secrets (.env)
# are intentionally NOT baked into the image. Development bind-mounts the
# project directory; production mounts only media/ and runtime/staticfiles/
# (see compose.production.yaml). Secrets are excluded from the build context
# via .dockerignore and injected at runtime through Compose env_file.
#
# Deployment documentation: docs/deployment/office-ubuntu.md

FROM python:3.11.9-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies first so this layer is cached across code changes.
# All pinned requirements ship manylinux wheels for cp311 (psycopg uses the
# [binary] extra, Pillow wheels bundle their codecs), so no compiler
# toolchain or system libraries are required on the slim base image.
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt

# Copy application code (.env, db.sqlite3*, media/, venv*/, .git/ are
# excluded by .dockerignore and supplied at runtime via the bind mount).
COPY . .

EXPOSE 8000

# Default command: local development only. With DEBUG=True it serves /static/
# and /media/ automatically and auto-reloads on code changes. runserver never
# applies migrations. Both Compose files override this command.
#
# For a direct production-style launch of this image, bind explicitly because
# gunicorn.conf.py falls back to PORT=10000 when PORT is unset:
#   gunicorn --config gunicorn.conf.py --bind 0.0.0.0:8000 \
#     kape_de_manubag.wsgi:application
CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]
