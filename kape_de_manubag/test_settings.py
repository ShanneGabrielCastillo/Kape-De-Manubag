"""
Test-only Django settings for Kape De Manubag.

Inherits every production setting from kape_de_manubag.settings and
overrides only what automated tests require.

WHY THIS FILE EXISTS
--------------------
The production settings unconditionally use
whitenoise.storage.CompressedManifestStaticFilesStorage, which reads
staticfiles/staticfiles.json at startup and raises ValueError for any
{% static %} template tag whose file is not listed in that manifest.

staticfiles/staticfiles.json is gitignored and never committed, so it does
not exist in a fresh CI checkout. Every test that renders a template
referencing {% static 'images/favicon.svg' %} (or any other static asset)
therefore fails with:

    ValueError: Missing staticfiles manifest entry for 'images/favicon.svg'

This override replaces the manifest-backed storage with the standard
StaticFilesStorage, which resolves {% static %} tags to simple URL paths
without reading any manifest. No collectstatic step is needed in CI.

WHAT IS PRESERVED
-----------------
- All authentication, authorization, and permission logic.
- All database settings (SQLite in development, PostgreSQL via DATABASE_URL).
- All application business logic, models, views, and services.
- All INSTALLED_APPS, MIDDLEWARE, TEMPLATES, and URL routing.
- All brute-force protection, rate limiting, and session settings.
- All order, inventory, finance, and reporting behavior.
- Production WhiteNoise manifest storage is untouched.

WHAT IS CHANGED (test environment only)
----------------------------------------
- STORAGES['staticfiles']['BACKEND'] uses StaticFilesStorage instead of
  CompressedManifestStaticFilesStorage.  This is correct for test runs:
  tests verify application behavior, not static-file fingerprinting.
- CLOUDINARY_STORAGE is pinned to all-empty values so the private media
  backend is deterministically the local filesystem.  Without this pin, a
  developer machine whose .env holds valid Cloudinary credentials would
  flip the model fields to the Cloudinary backend and break every
  filesystem-branch delivery test (18 failures observed in Stage 1.3).
  The Cloudinary delivery path is covered by fully mocked tests
  (PrivateMediaCloudinaryRouteTests) and never contacts the real API.
- STORAGES['default'] is forced to FileSystemStorage for the same reason:
  the production settings computed this backend from the real
  credentials before the pin is applied.
- MEDIA_ROOT points to a unique subdirectory inside the KDM project tree
  (under .test-media/) so all media writes stay inside the authorized
  project boundary.  See the MEDIA_ROOT note below.
"""

import tempfile
from pathlib import Path

from kape_de_manubag.settings import *  # noqa: F401, F403

# Production email configuration checks are real checks (calling them directly
# returns errors), but the test runner forces DEBUG=False and no real Resend
# key is configured in CI. Silence those specific IDs only during test runs so
# tests never attempt live email delivery; normal production settings do not
# silence them and fail fast on missing/placeholder Resend configuration.
SILENCED_SYSTEM_CHECKS = [
    'accounts.E003',
    'accounts.E004',
    'accounts.E005',
]

# Deterministic test-only Fernet key. The Django test runner forces DEBUG=False,
# so without a key the production check accounts.E001 would (correctly) fail
# every test run. Tests that exercise the fallback or key validation override
# MFA_ENCRYPTION_KEY and MFA_ALLOW_SECRET_KEY_FALLBACK explicitly.
MFA_ENCRYPTION_KEY = 'Q6CyEBMEW95DWjm0b9lUOOUlZvs-Ulwld8xVvXFAm9o='
MFA_ALLOW_SECRET_KEY_FALLBACK = False

# ── Cloudinary pin: tests always run on the local filesystem backend ──────
#
# The production settings module has already read the developer's .env by the
# time ``import *`` above executes.  Re-assigning CLOUDINARY_STORAGE here
# makes ``cloudinary_config_present`` False for the whole test run, so
# ``private_storage()`` and the public default storage both select the
# filesystem, regardless of what credentials exist in the environment.
# The Cloudinary branch of every private-media code path is exercised
# through mocked storages; no test ever reaches the real Cloudinary API.
CLOUDINARY_STORAGE = {
    'CLOUD_NAME': '',
    'API_KEY': '',
    'API_SECRET': '',
}

# Override the storage backends.
# - staticfiles: StaticFilesStorage resolves {% static %} to simple URL
#   paths without requiring a pre-built manifest file.
# - default: pinned to the filesystem so public uploads in tests never
#   depend on (or touch) Cloudinary.
STORAGES = {
    **STORAGES,  # noqa: F405 — imported via * above
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
    },
}

# Keep every test run's media writes out of the project's media/ directory
# AND inside the authorized project boundary.
#
# Requirements:
# - Must not use the production media/ directory.
# - Must not use the OS default temp directory (/tmp/), which is outside the
#   project root and therefore outside the authorized directory boundary.
# - Must be unique per test run so parallel runs never share or overwrite
#   one another's files.
# - Must not overwrite an existing directory.
# - Must not delete pre-existing files or directories.
#
# Strategy: create a unique subdirectory inside .test-media/ within the
# project root.  The name encodes this module's import time + a UUID so it
# is unique even for multiple rapid invocations.  The directory is created
# by this module-level call; individual test classes that need an isolated
# root still use override_settings(MEDIA_ROOT=...).
#
# Cleanup: the directory is NOT deleted by this module because settings.py
# is not guaranteed to run cleanup code after the test runner exits, and
# suppressing exceptions in an atexit handler can silently lose test errors.
# Instead, clean up stale runs manually with:
#
#     find .test-media -mindepth 1 -maxdepth 1 -type d -mtime +1 -exec rm -rf {} +
#
# Directories less than one day old are assumed to belong to a running or
# recently completed test session and are left alone.
_TEST_MEDIA_PARENT = BASE_DIR / '.test-media'  # noqa: F405 — BASE_DIR from *
_TEST_MEDIA_PARENT.mkdir(exist_ok=True)
MEDIA_ROOT = Path(tempfile.mkdtemp(prefix='run-', dir=_TEST_MEDIA_PARENT))
